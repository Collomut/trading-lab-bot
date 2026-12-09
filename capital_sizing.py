"""Fee-aware long-only Spot sizing and stop management for the V1 candidate."""

from __future__ import annotations

import math
from dataclasses import dataclass

MAX_SPREAD_BPS = 5.0
RISK_FRACTION = .005
MAX_ALLOCATION = .20
MAX_POSITIONS = 3
MAX_CORRELATION = .85
STOP_ATR = 1.75
REWARD_RISK = 2.25
TRAIL_ATR = 1.75


def acceptable_spread(bid: float, ask: float) -> bool:
    return (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask
            and (ask - bid) / ((ask + bid) / 2) * 10_000 <= MAX_SPREAD_BPS + 1e-9)


@dataclass(frozen=True, slots=True)
class Costs:
    fee_bps: float
    slippage_bps: float
    spread_bps: float

    def __post_init__(self):
        if not all(math.isfinite(value) and 0 <= value < 1000
                   for value in (self.fee_bps, self.slippage_bps, self.spread_bps)):
            raise ValueError("Invalid execution costs")

    @property
    def impact(self) -> float:
        return (self.slippage_bps + self.spread_bps / 2) / 10_000

    @property
    def buy_factor(self) -> float:
        return (1 + self.impact) * (1 + self.fee_bps / 10_000)

    @property
    def sell_factor(self) -> float:
        return (1 - self.impact) * (1 - self.fee_bps / 10_000)


@dataclass(frozen=True, slots=True)
class EntryPlan:
    amount: float
    cost: float
    stop: float
    target: float
    risk_per_unit: float


def plan_entry(*, opening: float, atr: float, equity: float, cash: float,
               exposure: float, costs: Costs, min_notional: float = 10.0) -> EntryPlan | None:
    values = (opening, atr, equity, cash, exposure, min_notional)
    if (not all(math.isfinite(value) for value in values)
            or min(opening, atr, equity, cash, min_notional) <= 0 or exposure < 0
            or costs.spread_bps > MAX_SPREAD_BPS):
        return None
    stop = opening - STOP_ATR * atr
    if stop <= 0:
        return None
    cost = opening * costs.buy_factor
    risk = cost - stop * costs.sell_factor
    target = (cost + REWARD_RISK * risk) / costs.sell_factor
    friction = cost - opening * costs.sell_factor
    if target - opening <= 4 * friction:
        return None
    allocation = min(cash, equity * MAX_ALLOCATION - exposure)
    amount = min(equity * RISK_FRACTION / risk, allocation / cost)
    if amount * stop < min_notional:
        return None
    return EntryPlan(amount, cost, stop, target, risk)


def updated_stop(plan: EntryPlan, stop: float, close: float, atr: float, costs: Costs) -> float:
    """Tighten protection from a completed close for subsequent bars."""
    if not math.isfinite(close) or not math.isfinite(atr) or not close > 0 or not atr > 0:
        return stop
    r = (close * costs.sell_factor - plan.cost) / plan.risk_per_unit
    if r >= 1.0:
        stop = max(stop, plan.cost / costs.sell_factor)
    if r >= 1.5:
        stop = max(stop, close - TRAIL_ATR * atr)
    return stop
