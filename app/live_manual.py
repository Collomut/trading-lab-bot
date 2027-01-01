"""Isolated, operator-initiated Binance Spot execution for the Live trade desk.

This service never reads bot signals or bot positions. Every order is created
from a confirmed dashboard request, is journaled before submission, and is not
retried when the exchange outcome is ambiguous.
"""

from __future__ import annotations

import math
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN

import ccxt


MAX_ORDER_EQUITY_PCT = Decimal("5")
MAX_ORDER_FREE_QUOTE_PCT = Decimal("10")
MAX_TOTAL_EXPOSURE_EQUITY_PCT = Decimal("15")
MAX_OPEN_POSITIONS = 3
MAX_DAILY_LOSS_EQUITY_PCT = Decimal("2")
STOP_LOSS_PCT = Decimal("2")
ACCOUNT_MAX_AGE_SECONDS = 30
MARKET_MAX_AGE_SECONDS = 30
UNRESOLVED_STATES = {"PENDING", "SUBMITTED", "UNKNOWN", "OPEN", "PARTIALLY_FILLED"}
TERMINAL_STATES = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}
_REQUEST_ID = re.compile(r"^[a-fA-F0-9]{32}$")


def _finite_decimal(value, *, field: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a valid positive number.")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{field} must be a valid positive number.") from None
    if not result.is_finite() or result <= 0:
        raise ValueError(f"{field} must be a valid positive number.")
    return result


def _safe_order(order: dict) -> dict:
    """Only persist/return non-secret order fields from CCXT responses."""
    if not isinstance(order, dict):
        return {}
    allowed = (
        "id", "clientOrderId", "symbol", "side", "type", "status", "amount",
        "filled", "remaining", "average", "price", "cost", "timestamp", "datetime",
    )
    result = {key: order.get(key) for key in allowed if order.get(key) is not None}
    fees = order.get("fees")
    if isinstance(fees, list):
        result["fees"] = [
            {k: fee.get(k) for k in ("cost", "currency") if fee.get(k) is not None}
            for fee in fees if isinstance(fee, dict)
        ]
    elif isinstance(order.get("fee"), dict):
        fee = order["fee"]
        result["fee"] = {k: fee.get(k) for k in ("cost", "currency") if fee.get(k) is not None}
    return result


class LiveManualDesk:
    """Manual-only live Spot connector with dedicated durable order intents."""

    def __init__(self, store, symbols, *, exchange_factory=None, clock=None):
        self.store = store
        self.symbols = tuple(
            symbol.strip() for symbol in symbols
            if isinstance(symbol, str) and symbol.strip().endswith("/USDT")
        )
        self._exchange_factory = exchange_factory or ccxt.binance
        self._clock = clock or time.time
        self._exchange = None
        self._public_exchange = None
        self._lock = threading.RLock()
        self._order_lock = threading.Lock()
        self._snapshot_cache = None
        self._snapshot_cache_time = 0.0

    @property
    def credentials_configured(self):
        return bool(os.getenv("LIVE_API_KEY", "").strip() and os.getenv("LIVE_API_SECRET", "").strip())

    def _client(self):
        key = os.getenv("LIVE_API_KEY", "").strip()
        secret = os.getenv("LIVE_API_SECRET", "").strip()
        if not key or not secret:
            raise RuntimeError("Add LIVE_API_KEY and LIVE_API_SECRET to the local environment to connect Binance Spot.")
        with self._lock:
            if self._exchange is None:
                client = self._exchange_factory({
                    "apiKey": key,
                    "secret": secret,
                    "enableRateLimit": True,
                    "timeout": 10000,
                    "options": {
                        "defaultType": "spot",
                        "adjustForTimeDifference": True,
                        "recvWindow": 5000,
                    },
                })
                client.load_markets()
                self._exchange = client
            return self._exchange

    def public_client(self):
        """Return an unauthenticated public Binance Spot data client."""
        with self._lock:
            if self._public_exchange is None:
                self._public_exchange = self._exchange_factory({
                    "enableRateLimit": True,
                    "timeout": 10000,
                    "options": {"defaultType": "spot"},
                })
            return self._public_exchange

    @staticmethod
    def _safe_failure(exc: Exception, stage: str) -> str:
        # Do not echo raw CCXT responses: they can contain headers or account data.
        name = type(exc).__name__
        if isinstance(exc, ccxt.AuthenticationError):
            return f"{stage} failed: Binance rejected the API key or signature. Check the key, secret, IP rule, and permissions."
        if isinstance(exc, ccxt.PermissionDenied):
            return f"{stage} failed: Binance denied this API permission. Enable read access and Spot trading; keep withdrawals off."
        if isinstance(exc, ccxt.InsufficientFunds):
            return f"{stage} failed: Binance reports insufficient available balance. No retry was sent."
        if isinstance(exc, ccxt.InvalidOrder):
            return f"{stage} failed: Binance rejected the market, amount, or order rules. No retry was sent."
        if isinstance(exc, ccxt.RateLimitExceeded):
            return f"{stage} failed: Binance rate limit reached. Wait before retrying."
        if isinstance(exc, (ccxt.NetworkError, ccxt.RequestTimeout, ccxt.ExchangeNotAvailable, ccxt.DDoSProtection)):
            return f"{stage} result is uncertain ({name}). Check Orders before retrying; the system will not resend it."
        return f"{stage} failed ({name}). No automatic retry was sent. Check Orders before trying again."

    def _asset_value(self, exchange, asset: str, amount: Decimal, prices: dict) -> Decimal:
        if amount <= 0:
            return Decimal(0)
        if asset == "USDT":
            return amount
        symbol = f"{asset}/USDT"
        if symbol not in exchange.markets:
            return Decimal(0)
        ticker = exchange.fetch_ticker(symbol)
        price = Decimal(str(ticker.get("last")))
        timestamp = ticker.get("timestamp")
        age = self._clock() - (float(timestamp) / 1000.0 if timestamp else 0)
        if not price.is_finite() or price <= 0 or age < -5 or age > MARKET_MAX_AGE_SECONDS:
            raise RuntimeError(f"A fresh {symbol} price is unavailable; account value cannot be verified.")
        prices[symbol] = price
        return amount * price

    def snapshot(self, *, force=False) -> dict:
        now = self._clock()
        if not force and self._snapshot_cache and now - self._snapshot_cache_time < ACCOUNT_MAX_AGE_SECONDS:
            return dict(self._snapshot_cache)
        if not self.credentials_configured:
            return {
                "connected": False, "ready": False, "credentials_configured": False,
                "message": "Add the Binance API key and secret to the local environment to connect the Live desk.",
            }
        try:
            journal_ok = self.store.live_journal_ready() is True
        except Exception:
            journal_ok = False
        if not journal_ok:
            return {
                "connected": False, "ready": False, "credentials_configured": True,
                "buy_ready": False, "sell_ready": False, "checks": {"journal_ready": False},
                "message": "Live order records are unavailable. Verify storage before trading.",
            }
        try:
            exchange = self._client()
            self._reconcile_unknown_orders(exchange)
            restrictions = exchange.sapiGetAccountApiRestrictions()
            account = exchange.privateGetAccount()
            balance = exchange.fetch_balance()
            open_orders = exchange.fetch_open_orders()
            enabled_spot = bool(restrictions.get("enableSpotAndMarginTrading"))
            ip_restricted = restrictions.get("ipRestrict") is True
            authenticated_safely = ip_restricted
            transfers_disabled = not (
                restrictions.get("enableInternalTransfer")
                or restrictions.get("permitsUniversalTransfer")
            )
            safe_permissions = bool(
                restrictions.get("enableReading")
                and enabled_spot
                and not restrictions.get("enableWithdrawals")
                and not restrictions.get("enableMargin")
                and not restrictions.get("enableFutures")
                and transfers_disabled
                and authenticated_safely
                and account.get("canTrade") is True
                and "SPOT" in (account.get("permissions") or [])
            )
            prices = {}
            totals = balance.get("total") or {}
            free = balance.get("free") or {}
            equity = Decimal(0)
            account_crypto_exposure = Decimal(0)
            unpriced = []
            for asset, raw_amount in totals.items():
                try:
                    amount = Decimal(str(raw_amount or 0))
                    if not amount.is_finite() or amount <= 0:
                        continue
                    if asset != "USDT" and f"{asset}/USDT" not in exchange.markets:
                        unpriced.append(asset)
                        continue
                    asset_value = self._asset_value(exchange, asset, amount, prices)
                    equity += asset_value
                    if asset != "USDT":
                        account_crypto_exposure += asset_value
                except (InvalidOperation, TypeError, ValueError):
                    unpriced.append(asset)
            if not equity.is_finite() or equity <= 0:
                raise RuntimeError("USDT account value could not be verified.")
            position_values = {}
            for symbol in self.symbols:
                base = symbol.split("/")[0]
                amount = Decimal(str(totals.get(base) or 0))
                ticker = exchange.fetch_ticker(symbol)
                price = Decimal(str(ticker.get("last")))
                timestamp = ticker.get("timestamp")
                age = now - (float(timestamp) / 1000.0 if timestamp else 0)
                if not price.is_finite() or price <= 0 or age < -5 or age > MARKET_MAX_AGE_SECONDS:
                    raise RuntimeError(f"A fresh {symbol} price is unavailable; order checks are paused.")
                prices[symbol] = price
                value = amount * price
                market = exchange.market(symbol)
                minimum = Decimal(str((market.get("limits") or {}).get("amount", {}).get("min") or 0))
                if amount > 0 and (minimum <= 0 or amount >= minimum):
                    position_values[symbol] = {
                        "amount": float(amount), "price": float(price), "value_usdt": float(value),
                    }
            # Exposure includes every priced non-USDT asset in the account, not
            # just this desk's configured markets, so external holdings consume
            # the same account-wide risk budget.
            exposure = account_crypto_exposure
            baseline = self.store.read_live_manual_state("daily_equity")
            utc_day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
            if not isinstance(baseline, dict) or baseline.get("date") != utc_day:
                baseline = {"date": utc_day, "equity": str(equity), "updated_at": now}
                self.store.write_live_manual_state("daily_equity", baseline)
            else:
                baseline = dict(baseline)
                baseline["updated_at"] = now
                self.store.write_live_manual_state("daily_equity", baseline)
            baseline_equity = Decimal(str(baseline.get("equity", equity)))
            daily_pnl = equity - baseline_equity
            daily_limit = baseline_equity * MAX_DAILY_LOSS_EQUITY_PCT / Decimal(100)
            orders = self.store.list_live_manual_orders(200)
            unresolved = self.store.unresolved_live_manual_orders()
            known_exchange_ids = {str(o.get("exchange_order_id")) for o in orders if o.get("exchange_order_id")}
            foreign_open_orders = [o for o in open_orders if str(o.get("id")) not in known_exchange_ids]
            unprotected_symbols = []
            for symbol, position in position_values.items():
                stop_required = any(
                    row.get("symbol") == symbol and row.get("side") == "BUY"
                    and (row.get("request_json") or {}).get("use_stop_loss") is True
                    and Decimal(str(row.get("filled") or 0)) > 0
                    for row in orders
                )
                if not stop_required:
                    continue
                known_stops = {
                    str(row["exchange_order_id"]): (row.get("request_json") or {}).get("stop_price")
                    for row in orders
                    if row.get("symbol") == symbol and row.get("exchange_order_id")
                    and (row.get("request_json") or {}).get("order_kind") == "PROTECTIVE_STOP"
                    and row.get("state") == "OPEN"
                }
                # A stored acknowledgment alone cannot establish current coverage.
                coverage = {}
                for stop in open_orders:
                    key = str(stop.get("id"))
                    if (key in known_stops and stop.get("symbol") == symbol
                            and stop.get("side") == "sell" and stop.get("status") == "open"
                            and self._matches_trigger(stop, known_stops[key])):
                        coverage[key] = Decimal(str(stop.get("remaining") or 0))
                required = Decimal(str(exchange.amount_to_precision(symbol, str(position["amount"]))))
                if required <= 0 or sum(coverage.values()) < required:
                    unprotected_symbols.append(symbol)
            checks = {
                "account_read": True,
                "account_valuation_complete": not unpriced,
                "spot_permissions": safe_permissions,
                "api_transfers_disabled": transfers_disabled,
                "api_authentication_restricted": authenticated_safely,
                "prices_fresh": True,
                "unresolved_orders": not any(
                    o.get("state") in {"PENDING", "SUBMITTED", "UNKNOWN", "PARTIALLY_FILLED"}
                    or (o.get("state") == "OPEN"
                        and (o.get("request_json") or {}).get("order_kind") != "PROTECTIVE_STOP")
                    for o in unresolved
                ),
                "no_untracked_exchange_orders": not foreign_open_orders,
                "daily_loss_limit": daily_pnl > -daily_limit,
            }
            ready = all(checks.values())
            sell_ready = all(value for key, value in checks.items() if key != "daily_loss_limit")
            buy_ready = ready and not unprotected_symbols
            result = {
                "connected": True,
                "credentials_configured": True,
                "ready": ready,
                "buy_ready": buy_ready,
                "sell_ready": sell_ready,
                "account_value_usdt": float(equity),
                "free_usdt": float(Decimal(str(free.get("USDT") or 0))),
                "positions": position_values,
                "unprotected_symbols": unprotected_symbols,
                "position_count": len(position_values),
                "total_exposure_usdt": float(exposure),
                "max_order_usdt": float(min(
                    equity * MAX_ORDER_EQUITY_PCT / Decimal(100),
                    Decimal(str(free.get("USDT") or 0)) * MAX_ORDER_FREE_QUOTE_PCT / Decimal(100),
                    max(Decimal(0), equity * MAX_TOTAL_EXPOSURE_EQUITY_PCT / Decimal(100) - exposure),
                )),
                "limits": {
                    "per_order_equity_pct": float(MAX_ORDER_EQUITY_PCT),
                    "per_order_free_usdt_pct": float(MAX_ORDER_FREE_QUOTE_PCT),
                    "max_total_exposure_pct": float(MAX_TOTAL_EXPOSURE_EQUITY_PCT),
                    "max_open_positions": MAX_OPEN_POSITIONS,
                    "daily_loss_pause_pct": float(MAX_DAILY_LOSS_EQUITY_PCT),
                    "stop_loss_pct": float(STOP_LOSS_PCT),
                },
                "daily_pnl_usdt": float(daily_pnl),
                "daily_loss_limit_usdt": float(daily_limit),
                "checks": checks,
                "unresolved_count": len(unresolved),
                "external_open_order_count": len(foreign_open_orders),
                "unpriced_assets": sorted(set(unpriced)),
                "withdrawals_enabled": bool(restrictions.get("enableWithdrawals")),
                "ip_restricted": ip_restricted,
                "auth_mode": "trusted_ip" if ip_restricted else "unrestricted_hmac_blocked",
                "symbols": [s for s in self.symbols if s in exchange.markets],
                "message": (
                    "Manual Live orders are ready."
                    if ready and not unprotected_symbols else
                    f"Protective stop missing for {', '.join(unprotected_symbols)}. Buys are paused; review or sell the position."
                    if ready and unprotected_symbols else
                    self._blocked_message(checks, restrictions)
                ),
                "checked_at": int(now * 1000),
            }
            self._snapshot_cache, self._snapshot_cache_time = result, now
            return dict(result)
        except Exception as exc:
            return {
                "connected": False, "ready": False, "credentials_configured": True,
                "message": self._safe_failure(exc, "Binance account check"),
            }

    @staticmethod
    def _blocked_message(checks, restrictions):
        if not checks.get("account_valuation_complete"):
            return "Some account assets have no verified USDT price. Live orders are paused until account value can be checked."
        if not checks.get("spot_permissions"):
            if not checks.get("api_authentication_restricted"):
                return "This API key has no trusted-IP restriction. Restrict it to your lab's current public IP in Binance API Management."
            if not checks.get("api_transfers_disabled"):
                return "API transfers are enabled. Disable internal and universal transfers in Binance API restrictions."
            return "API permissions are unsafe or incomplete. Enable reading and Spot trading; disable withdrawals, margin borrowing, futures, and transfers."
        if not checks.get("unresolved_orders"):
            return "A Live order outcome is unresolved. Check Orders; do not retry it."
        if not checks.get("no_untracked_exchange_orders"):
            return "Binance has an order not recorded by this desk. Review or cancel it in Binance, then refresh account status."
        if not checks.get("daily_loss_limit"):
            return "The 2% daily loss pause is active. New buys are blocked until the next UTC day. Sells remain available."
        return "An account, balance, or market-data check failed. No new order can be sent."

    @staticmethod
    def _normalize_order(order: dict) -> dict:
        status = str((order or {}).get("status") or "").lower()
        filled = Decimal(str((order or {}).get("filled") or 0))
        amount = Decimal(str((order or {}).get("amount") or 0))
        if status == "closed" and filled > 0:
            state = "FILLED"
        elif status == "canceled":
            state = "CANCELED"
        elif status == "expired":
            state = "EXPIRED"
        elif status == "rejected":
            state = "REJECTED"
        elif filled > 0 and amount > filled:
            state = "PARTIALLY_FILLED"
        else:
            state = "OPEN"
        return {
            "state": state, "exchange_order_id": str(order.get("id")) if order.get("id") else None,
            "filled": str(filled), "average": str(order.get("average")) if order.get("average") else None,
            "response": _safe_order(order),
        }

    def _reconcile_unknown_orders(self, exchange):
        changed = False
        for item in self.store.unresolved_live_manual_orders():
            if item.get("state") not in {"PENDING", "SUBMITTED", "UNKNOWN", "OPEN", "PARTIALLY_FILLED"}:
                continue
            request = item.get("request_json") or {}
            client_id = item["client_order_id"]
            try:
                order = exchange.fetch_order(
                    item.get("exchange_order_id") or client_id, item["symbol"],
                    {"origClientOrderId": client_id},
                )
                normalized = self._normalize_order(order)
                self.store.update_live_manual_order(
                    client_id, normalized["state"],
                    **{key: value for key, value in normalized.items() if key != "state"},
                )
                changed = True
            except ccxt.OrderNotFound:
                # A pending intent not found by client ID is not proof of rejection
                # until it is older than Binance's visibility window. Keep halted.
                continue
            except Exception:
                continue
        if changed:
            self._snapshot_cache = None

    def place_order(self, *, side, symbol, request_id, amount, use_stop_loss=False):
        if side not in {"buy", "sell"}:
            return {"success": False, "message": "Choose Buy or Sell."}
        if symbol not in self.symbols:
            return {"success": False, "message": "Choose a configured USDT Spot market."}
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            return {"success": False, "message": "Order request could not be validated. Refresh and try again."}
        if not isinstance(use_stop_loss, bool):
            return {"success": False, "message": "Choose whether to place a protective stop."}
        if side == "buy" and not use_stop_loss:
            return {"success": False, "message": "Live buys require a protective stop. No order was sent."}
        try:
            requested = _finite_decimal(amount, field="Order amount")
        except ValueError as exc:
            return {"success": False, "message": str(exc)}
        if not self._order_lock.acquire(blocking=False):
            return {"success": False, "message": "Another Live order check is in progress. Wait and refresh Orders."}
        try:
            snapshot = self.snapshot(force=True)
            non_loss_checks_ready = all(
                passed for name, passed in (snapshot.get("checks") or {}).items()
                if name != "daily_loss_limit"
            )
            if not non_loss_checks_ready or snapshot.get(side + "_ready") is not True:
                return {"success": False, "message": snapshot.get("message", "Live account checks are not ready.")}
            # A deterministic client ID makes a browser retry idempotent.
            client_id = "lm" + request_id.lower()
            existing = self.store.get_live_manual_order(client_id)
            if existing:
                return {
                    "success": existing.get("state") == "FILLED",
                    "state": existing.get("state"),
                    "message": "This request was already recorded. Check Orders; it was not sent again.",
                    "order": existing,
                }
            if any(
                o.get("state") in {"PENDING", "SUBMITTED", "UNKNOWN", "PARTIALLY_FILLED"}
                or ((o.get("request_json") or {}).get("order_kind") != "PROTECTIVE_STOP"
                    and o.get("state") == "OPEN")
                or ((o.get("request_json") or {}).get("order_kind") == "PROTECTIVE_STOP"
                    and o.get("state") not in {"OPEN", "FILLED", "CANCELED", "EXPIRED", "REJECTED"})
                for o in self.store.unresolved_live_manual_orders()
            ):
                return {"success": False, "message": "A Live order is still unresolved. Check Orders before sending another."}
            exchange = self._client()
            market = exchange.market(symbol)
            ticker = exchange.fetch_ticker(symbol)
            price = Decimal(str(ticker.get("last")))
            if not price.is_finite() or price <= 0:
                return {"success": False, "message": "A valid current price is unavailable. No order was sent."}
            balance = exchange.fetch_balance()
            free = balance.get("free") or {}
            totals = balance.get("total") or {}
            if side == "buy":
                if symbol in (snapshot.get("unprotected_symbols") or []):
                    return {"success": False, "message": f"{symbol} has no confirmed protective stop. Review or sell the open holding before another buy."}
                if snapshot["position_count"] >= MAX_OPEN_POSITIONS:
                    return {"success": False, "message": f"Position limit reached ({MAX_OPEN_POSITIONS}). No order was sent."}
                base = symbol.split("/")[0]
                if Decimal(str(totals.get(base) or 0)) > 0:
                    return {"success": False, "message": f"You already hold {base}. Reconcile or sell that holding before opening another Live position."}
                cap = Decimal(str(snapshot["max_order_usdt"]))
                if requested > cap:
                    return {"success": False, "message": f"Spend exceeds the Live limit. Maximum now: {cap:.2f} USDT."}
                quote_min = Decimal(str((market.get("limits") or {}).get("cost", {}).get("min") or 5))
                if requested < quote_min:
                    return {"success": False, "message": f"Binance minimum for this market is {quote_min} USDT."}
                order_type, order_amount, request_amount = "MARKET_BUY_QUOTE", requested, requested
            else:
                try:
                    order_amount = Decimal(str(exchange.amount_to_precision(symbol, str(requested))))
                except Exception:
                    return {"success": False, "message": "Sell amount does not match Binance quantity precision."}
                if order_amount <= 0:
                    return {"success": False, "message": "Sell amount is below Binance's minimum quantity."}
                minimum_amount = Decimal(str((market.get("limits") or {}).get("amount", {}).get("min") or 0))
                if minimum_amount and order_amount < minimum_amount:
                    return {"success": False, "message": "Sell amount is below Binance's minimum quantity."}
                notional_min = Decimal(str((market.get("limits") or {}).get("cost", {}).get("min") or 5))
                if order_amount * price < notional_min:
                    return {"success": False, "message": "Sell value is below Binance's minimum order value. This may be dust; review it in Binance."}
                base = symbol.split("/")[0]
                total = Decimal(str(totals.get(base) or 0))
                if requested > total or order_amount > requested:
                    return {"success": False, "message": "Sell exceeds the available holding. No stop was canceled."}
                cancel_result = self._cancel_protective_stops(exchange, symbol)
                if not cancel_result["success"]:
                    return {"success": False, "message": cancel_result["message"]}
                # Re-read free balance after confirmed stop cancellation.
                balance = exchange.fetch_balance()
                free = balance.get("free") or {}
                base = symbol.split("/")[0]
                free_base = Decimal(str(free.get(base) or 0))
                if requested > free_base:
                    return {"success": False, "message": f"Sell amount exceeds available {base}. Available: {free_base}."}
                order_type, request_amount = "MARKET_SELL_BASE", order_amount

            if side == "buy":
                position_value = Decimal(str(snapshot["total_exposure_usdt"]))
                ceiling = Decimal(str(snapshot["account_value_usdt"])) * MAX_TOTAL_EXPOSURE_EQUITY_PCT / Decimal(100)
                if position_value + requested > ceiling:
                    return {"success": False, "message": "Buy would exceed the 15% total exposure limit. No order was sent."}
            request = {
                "source": "manual_live", "order_kind": order_type,
                "requested_amount": str(request_amount), "use_stop_loss": use_stop_loss if side == "buy" else False,
                "estimated_price": str(price),
            }
            self.store.create_live_manual_order_intent(client_id, symbol, side, request_amount, request)
            self._snapshot_cache = None
            try:
                if side == "buy":
                    order = exchange.create_market_buy_order_with_cost(
                        symbol, float(order_amount), {"clientOrderId": client_id},
                    )
                else:
                    order = exchange.create_market_sell_order(
                        symbol, float(order_amount), {"clientOrderId": client_id},
                    )
            except Exception as exc:
                # Never issue a second order after an exception; resolve by the
                # exchange client ID on the next account check instead.
                try:
                    self.store.update_live_manual_order(client_id, "UNKNOWN")
                except Exception:
                    pass
                self.store.append_live_manual_event("order_outcome_unknown", {
                    "client_order_id": client_id, "symbol": symbol, "side": side,
                    "error_type": type(exc).__name__,
                })
                return {"success": False, "state": "UNKNOWN", "message": self._safe_failure(exc, "Order submission")}
            normalized = self._normalize_order(order)
            self.store.update_live_manual_order(
                client_id, normalized["state"],
                **{key: value for key, value in normalized.items() if key != "state"},
            )
            if side == "buy" and normalized["state"] != "FILLED" and Decimal(normalized["filled"]) > 0:
                return {"success": False, "state": normalized["state"], "order": _safe_order(order),
                        "message": "Partial buy detected. Protection is unconfirmed. Do not retry. Review the holding and Orders now."}
            if side == "buy" and normalized["state"] == "FILLED":
                stop_result = self._place_protective_stop(exchange, symbol, order, client_id)
                if not stop_result["success"]:
                    self._snapshot_cache = None
                    return {
                        "success": False, "state": "FILLED", "order": _safe_order(order),
                        "message": "Buy filled, but the protective stop was not confirmed. Do not retry the buy; review the position and Orders now.",
                        "protective_stop": stop_result,
                    }
            self._snapshot_cache = None
            status_text = normalized["state"].replace("_", " ").lower()
            return {
                "success": normalized["state"] == "FILLED", "state": normalized["state"],
                "order": _safe_order(order),
                "message": f"Live {side} {status_text} for {symbol}. Check Orders for final fills and fees.",
            }
        except Exception as exc:
            return {"success": False, "message": self._safe_failure(exc, "Live order check")}
        finally:
            self._order_lock.release()

    @staticmethod
    def _matches_trigger(order, expected):
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        trigger = (order.get("stopLossPrice") or order.get("triggerPrice")
                   or order.get("stopPrice") or info.get("stopPrice"))
        try:
            price = Decimal(str(trigger))
            return price.is_finite() and price > 0 and price == Decimal(str(expected))
        except ArithmeticError:
            return False

    def _place_protective_stop(self, exchange, symbol, buy_order, parent_id):
        filled = Decimal(str((buy_order or {}).get("filled") or 0))
        average = Decimal(str((buy_order or {}).get("average") or (buy_order or {}).get("price") or 0))
        if filled <= 0 or average <= 0:
            return {"success": False, "message": "Buy fill details are incomplete."}
        base = symbol.split("/")[0]
        try:
            balance = exchange.fetch_balance()
            available = Decimal(str((balance.get("free") or {}).get(base) or 0))
            stop_amount = Decimal(str(exchange.amount_to_precision(symbol, str(min(filled, available)))))
            stop_price = average * (Decimal(1) - STOP_LOSS_PCT / Decimal(100))
            stop_price_text = exchange.price_to_precision(symbol, str(stop_price))
            if (stop_amount <= 0 or stop_amount > min(filled, available)
                    or not 0 < Decimal(stop_price_text) < average):
                raise RuntimeError("protective stop amount or price is invalid")
            stop_id = parent_id + "s"
            self.store.create_live_manual_order_intent(stop_id, symbol, "sell", stop_amount, {
                "source": "manual_live", "order_kind": "PROTECTIVE_STOP",
                "parent_client_order_id": parent_id, "stop_price": stop_price_text,
            })
            stop = exchange.create_order(symbol, "market", "sell", float(stop_amount), None, {
                "stopLossPrice": stop_price_text, "clientOrderId": stop_id,
            })
            normalized = self._normalize_order(stop)
            if (not normalized["exchange_order_id"] or stop.get("status") != "open"
                    or stop.get("side") != "sell" or stop.get("symbol") != symbol
                    or not self._matches_trigger(stop, stop_price_text)
                    or Decimal(str(stop.get("amount") or 0)) != stop_amount):
                raise RuntimeError("Unverified protective stop acknowledgment")
            self.store.update_live_manual_order(
                stop_id, normalized["state"],
                **{key: value for key, value in normalized.items() if key != "state"},
            )
            if normalized["state"] not in {"OPEN", "SUBMITTED"}:
                raise RuntimeError("Binance did not confirm an open protective stop")
            self.store.append_live_manual_event("protective_stop_confirmed", {
                "symbol": symbol, "client_order_id": stop_id, "stop_price": stop_price_text,
            })
            return {"success": True, "state": normalized["state"], "order": _safe_order(stop)}
        except Exception as exc:
            try:
                existing = self.store.get_live_manual_order(parent_id + "s")
                if existing and existing.get("state") in {"PENDING", "SUBMITTED", "UNKNOWN"}:
                    self.store.update_live_manual_order(existing["client_order_id"], "UNKNOWN")
            except Exception:
                pass
            self.store.append_live_manual_event("protective_stop_failed", {
                "symbol": symbol, "parent_client_order_id": parent_id,
                "error_type": type(exc).__name__,
            })
            return {"success": False, "message": self._safe_failure(exc, "Protective stop")}

    def _cancel_protective_stops(self, exchange, symbol):
        for row in self.store.list_live_manual_orders(500):
            request = row.get("request_json") or {}
            if (row.get("symbol") != symbol or request.get("order_kind") != "PROTECTIVE_STOP"
                    or row.get("state") not in {"OPEN", "PARTIALLY_FILLED"}):
                continue
            try:
                cancelled = exchange.cancel_order(row.get("exchange_order_id"), symbol)
                normalized = self._normalize_order(cancelled)
                if normalized["state"] not in {"CANCELED", "FILLED", "EXPIRED"}:
                    raise RuntimeError("Binance did not confirm stop cancellation")
                self.store.update_live_manual_order(
                    row["client_order_id"], normalized["state"],
                    **{key: value for key, value in normalized.items() if key != "state"},
                )
                if normalized["state"] == "FILLED":
                    return {"success": False, "message": "The protective stop filled while closing. Refresh the account before another sell."}
            except Exception as exc:
                try:
                    order = exchange.fetch_order(
                        row.get("exchange_order_id") or row["client_order_id"], symbol,
                        {"origClientOrderId": row["client_order_id"]},
                    )
                    normalized = self._normalize_order(order)
                    self.store.update_live_manual_order(
                        row["client_order_id"], normalized["state"],
                        **{key: value for key, value in normalized.items() if key != "state"},
                    )
                    if normalized["state"] == "CANCELED":
                        continue
                except Exception:
                    try:
                        self.store.update_live_manual_order(row["client_order_id"], "UNKNOWN")
                    except Exception:
                        pass
                return {
                    "success": False,
                    "message": "Protective stop cancellation is not confirmed. No sell was sent; reconcile this order before retrying.",
                }
        return {"success": True}

    def orders(self, limit=100):
        result = []
        for row in self.store.list_live_manual_orders(limit):
            request = row.get("request_json") or {}
            result.append({
                "client_order_id": row.get("client_order_id"), "symbol": row.get("symbol"),
                "side": row.get("side"), "kind": request.get("order_kind", "MARKET"),
                "amount": row.get("amount"), "state": row.get("state"),
                "exchange_order_id": row.get("exchange_order_id"), "filled": row.get("filled"),
                "average": row.get("average"), "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"), "response": row.get("response_json"),
            })
        return result

