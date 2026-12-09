"""Spot preflight and rate-limit handling for read-only exchange requests."""

from __future__ import annotations

import math
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from http import HTTPStatus

import ccxt

from capital_sizing import EntryPlan, acceptable_spread


class ReadCooldown(ccxt.RateLimitExceeded):
    """Binance requires a wait before another read on this client."""


class ReadBackoff:
    def __init__(self, *, clock=time.monotonic, sleep=time.sleep):
        self.clock = clock
        self.sleep = sleep
        self.next_allowed = 0.0

    @staticmethod
    def _retry_after(headers) -> float:
        if not hasattr(headers, "items"):
            return 0.0
        for name, value in headers.items():
            if str(name).lower() == "retry-after":
                try:
                    seconds = float(value)
                    if math.isfinite(seconds) and seconds > 0:
                        return seconds
                except (ValueError, TypeError):
                    pass
        return 0.0

    def run(self, read, response_status, response_headers):
        """Read safely with short exponential retries and deferred longer cooldowns."""
        for attempt in range(3):
            if self.next_allowed > self.clock():
                raise ReadCooldown("Exchange read cooldown is active")
            try:
                return read()
            except ccxt.BaseError as exc:
                status = response_status(exc)
                delay = .2 * 2 ** attempt
                if status == HTTPStatus.IM_A_TEAPOT or isinstance(exc, ccxt.DDoSProtection):
                    seconds = max(self._retry_after(response_headers()), 120.0)
                    self.next_allowed = self.clock() + seconds
                    raise
                if status == HTTPStatus.TOO_MANY_REQUESTS or isinstance(exc, ccxt.RateLimitExceeded):
                    retry_after = self._retry_after(response_headers())
                    self.next_allowed = self.clock() + max(1.0, retry_after)
                    raise
                if attempt == 2 or not (
                    isinstance(exc, (ccxt.RequestTimeout, ccxt.ExchangeNotAvailable, ccxt.NetworkError))
                    or (isinstance(status, int) and 500 <= status <= 599)
                ):
                    raise
                self.sleep(delay)
        raise AssertionError("No exchange read attempt ran")


def normalize_spot_bracket(plan: EntryPlan, *, bid: float, ask: float, filters: list[dict]) -> tuple[Decimal, Decimal, Decimal]:
    """Validate proposed Spot inventory, tick sizes and notional before order construction."""
    if not acceptable_spread(bid, ask):
        raise ValueError("Spot spread exceeds the allowed 5 bps")
    lookup = {row["filterType"]: row for row in filters}
    prices = lookup["PRICE_FILTER"]
    lots = [lookup["LOT_SIZE"]]
    if "MARKET_LOT_SIZE" in lookup:
        lots.append(lookup["MARKET_LOT_SIZE"])
    step_sizes = [Decimal(row["stepSize"]) for row in lots if Decimal(row["stepSize"]) > 0]
    if not step_sizes:
        raise ValueError("Missing active Spot quantity increment")
    exponent = min(value.as_tuple().exponent for value in step_sizes)
    scale = Decimal(10) ** -exponent
    step = Decimal(math.lcm(*(int(value * scale) for value in step_sizes))) / scale
    amount = (Decimal(str(plan.amount)) / step).to_integral_value(rounding=ROUND_FLOOR) * step
    if amount <= 0:
        raise ValueError("Rounded order amount is zero")
    for row in lots:
        minimum, maximum = Decimal(row["minQty"]), Decimal(row["maxQty"])
        if amount < minimum or (maximum and amount > maximum):
            raise ValueError("Order amount is outside Binance lot bounds")

    tick = Decimal(prices["tickSize"])
    if tick <= 0:
        raise ValueError("Missing active Spot price tick")
    stop, target = ((Decimal(str(value)) / tick).to_integral_value(rounding=ROUND_CEILING) * tick
                    for value in (plan.stop, plan.target))
    mid = (Decimal(str(bid)) + Decimal(str(ask))) / 2
    if not 0 < stop < mid < target:
        raise ValueError("Rounded Spot stop/target straddle is invalid")
    min_price, max_price = Decimal(prices["minPrice"]), Decimal(prices["maxPrice"])
    if stop < min_price or (max_price and target > max_price):
        raise ValueError("Trigger price is outside Binance bounds")
    for key in ("MIN_NOTIONAL", "NOTIONAL"):
        if key not in lookup:
            continue
        row = lookup[key]
        minimum = Decimal(row["minNotional"])
        maximum = Decimal(row.get("maxNotional", "0"))
        if row.get("applyToMarket", row.get("applyMinToMarket", True)) and amount * stop < minimum:
            raise ValueError("Spot order is below market minimum notional")
        if row.get("applyMaxToMarket", True) and maximum and amount * target > maximum:
            raise ValueError("Spot order is above market maximum notional")
    return amount, stop, target
