"""Closed-candle forward simulations with modeled fills and no exchange orders."""

from __future__ import annotations

import math

FEE_RATE = 0.001       # taker fee per side
SLIPPAGE_RATE = 0.0005
RISK_PCT = 1.0         # % of equity risked per trade
NOTIONAL_PCT = 10.0    # % of equity notional cap per position
HOUR_MS = 3_600_000
# The legacy ledger could score overlapping and stale candle decisions.
# Start the corrected evidence series separately and retain the original record.
STATE_KEY = "shadow_ledger_v2"


class ShadowLedger:
    """Persisted paper-trading ledger with next-bar-open execution semantics."""

    def __init__(self, store, initial_equity: float = 10000.0):
        self.store = store
        data = store.read_state(STATE_KEY) or {}
        try:
            initial = float(data.get("initial_equity", initial_equity))
        except (TypeError, ValueError):
            initial = initial_equity
        self.initial_equity = initial if math.isfinite(initial) and initial > 0 else initial_equity
        self.positions = data.get("positions", {})
        self.pending_entries = data.get("pending_entries", {})
        self.pending_exits = set(data.get("pending_exits", []))
        self.trades = data.get("trades", [])
        self.last_candles = data.get("last_candles", {})
        self.data_gaps = data.get("data_gaps", {})
        self.interrupted_positions = data.get("interrupted_positions", {})

    # -- persistence -----------------------------------------------------
    def _persist(self):
        self.store.write_state(STATE_KEY, {
            "initial_equity": self.initial_equity,
            "positions": self.positions,
            "pending_entries": self.pending_entries,
            "pending_exits": sorted(self.pending_exits),
            "trades": self.trades,
            "last_candles": self.last_candles,
            "data_gaps": self.data_gaps,
            "interrupted_positions": self.interrupted_positions,
        })

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _key(candidate_id: str, symbol: str) -> str:
        return f"{candidate_id}|{symbol}"

    def equity(self, candidate_id: str) -> float:
        pnl = sum(t["pnl"] for t in self.trades if t["candidate_id"] == candidate_id)
        return max(0.0, self.initial_equity + pnl)

    def has_position(self, candidate_id: str, symbol: str) -> bool:
        return self._key(candidate_id, symbol) in self.positions

    def _open(self, key: str, candidate_id: str, symbol: str, ts: int, open_price: float,
              stop_ref: float, atr: float, target_atr_multiple: float) -> None:
        equity = self.equity(candidate_id)
        fill = open_price * (1 + SLIPPAGE_RATE)
        stop = max(stop_ref, fill * 0.96)
        if equity <= 0 or not (0 < stop < fill):
            return
        risk_amount = equity * RISK_PCT / 100.0
        risk_qty = risk_amount / (fill - stop)
        notional_qty = (equity * NOTIONAL_PCT / 100.0) / fill
        qty = min(risk_qty, notional_qty)
        if qty <= 0 or not math.isfinite(qty):
            return
        self.positions[key] = {
            "candidate_id": candidate_id,
            "symbol": symbol,
            "entry_price": fill,
            "amount": qty,
            "stop": stop,
            "target": fill + target_atr_multiple * atr,
            "entry_time": ts,
        }

    def _close(self, key: str, symbol: str, price: float, ts: int, reason: str) -> None:
        pos = self.positions.pop(key)
        price *= 1 - SLIPPAGE_RATE
        entry = pos["entry_price"]
        qty = pos["amount"]
        gross = (price - entry) * qty
        entry_fee = entry * qty * FEE_RATE
        exit_fee = price * qty * FEE_RATE
        pnl = gross - entry_fee - exit_fee
        notional = entry * qty
        pnl_pct = (pnl / notional * 100.0) if notional > 0 else 0.0
        risk_distance = entry - pos["stop"]
        r_multiple = (pnl / (qty * risk_distance)) if risk_distance > 0 else None
        self.trades.append({
            "candidate_id": pos["candidate_id"],
            "symbol": symbol,
            "side": "long",
            "entry_price": entry,
            "exit_price": price,
            "amount": qty,
            "entry_time": pos["entry_time"],
            "exit_time": ts,
            "pnl": round(pnl, 6),
            "pnl_pct": round(pnl_pct, 4),
            "r_multiple": round(r_multiple, 4) if r_multiple is not None else None,
            "reason": reason,
        })

    # -- event loop ------------------------------------------------------
    def advance(self, candidate_id: str, symbol: str, candle: list, analyze, *,
                target_atr_multiple: float = 100.0) -> None:
        """Score an hourly candle, then ask the strategy for its close decision."""
        if not isinstance(candle, (list, tuple)) or len(candle) < 5:
            return
        try:
            ts = int(candle[0])
            open_price, high, low, close = (float(v) for v in candle[1:5])
        except (TypeError, ValueError, OverflowError):
            return
        if (not all(math.isfinite(v) for v in (open_price, high, low, close))
                or not 0 < low <= min(open_price, close) <= max(open_price, close) <= high):
            return
        key = self._key(candidate_id, symbol)
        previous = self.last_candles.get(key)
        if previous is not None and ts <= previous:
            return
        if previous is not None and ts != previous + HOUR_MS:
            self.data_gaps[candidate_id] = self.data_gaps.get(candidate_id, 0) + 1
            self.pending_entries.pop(key, None)
            self.pending_exits.discard(key)
            if self.positions.pop(key, None) is not None:
                self.interrupted_positions[candidate_id] = self.interrupted_positions.get(candidate_id, 0) + 1
        self.last_candles[key] = ts

        pos = self.positions.get(key)
        if pos is not None and open_price <= pos["stop"]:
            self._close(key, symbol, open_price, ts, "stop_gap")
        elif pos is not None and open_price >= pos["target"]:
            self._close(key, symbol, open_price, ts, "target_gap")
        elif pos is not None and key in self.pending_exits:
            self._close(key, symbol, open_price, ts, "signal_exit")
        self.pending_exits.discard(key)
        pending = self.pending_entries.pop(key, None)
        if pending is not None and key not in self.positions:
            self._open(key, candidate_id, symbol, ts, open_price,
                       pending["stop_ref"], pending["atr"], pending["target_atr_multiple"])

        # 3. Intrabar stop/target on the open position (stop-first).
        pos = self.positions.get(key)
        if pos is not None:
            if low <= pos["stop"]:
                fill = min(open_price, pos["stop"])
                self._close(key, symbol, fill, ts, "stop_loss")
                pos = None
            elif high >= pos["target"]:
                self._close(key, symbol, pos["target"], ts, "take_profit")
                pos = None

        try:
            signal = analyze(pos is not None)
            if pos is not None and signal.signal.value == "SELL":
                self.pending_exits.add(key)
            elif pos is None and signal.signal.value == "BUY":
                stop_ref = signal.indicators.get("swing_low_5")
                atr = signal.indicators.get("atr")
                if all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0
                       for v in (stop_ref, atr, target_atr_multiple)) and stop_ref < close:
                    self.pending_entries[key] = {
                        "stop_ref": float(stop_ref), "atr": float(atr),
                        "target_atr_multiple": float(target_atr_multiple),
                    }
        finally:
            self._persist()

    # -- reporting -------------------------------------------------------
    def summary(self, candidate_id: str | None = None) -> dict:
        trades = [t for t in self.trades if candidate_id is None or t["candidate_id"] == candidate_id]
        wins = [t for t in trades if t["pnl"] > 0]
        losses = [t for t in trades if t["pnl"] < 0]
        gross_win = sum(t["pnl"] for t in wins)
        gross_loss = -sum(t["pnl"] for t in losses)
        if gross_loss > 0:
            pf = gross_win / gross_loss
        else:
            pf = None
        r_values = [t["r_multiple"] for t in trades if t["r_multiple"] is not None]
        open_count = sum(
            1 for p in self.positions.values()
            if candidate_id is None or p["candidate_id"] == candidate_id
        )
        return {
            "candidate_id": candidate_id,
            "trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0,
            "profit_factor": round(pf, 3) if pf is not None else None,
            "total_pnl": round(sum(t["pnl"] for t in trades), 2),
            "realized_pnl": round(sum(t["pnl"] for t in trades), 2),
            "avg_r_multiple": round(sum(r_values) / len(r_values), 3) if r_values else None,
            "open_positions": open_count,
            "data_gaps": sum(self.data_gaps.values()) if candidate_id is None else self.data_gaps.get(candidate_id, 0),
            "interrupted_positions": (sum(self.interrupted_positions.values()) if candidate_id is None
                                      else self.interrupted_positions.get(candidate_id, 0)),
        }

