"""Replay V1's fixed capital-preservation candidate on chronological Binance Spot data.

Run as python -m research.backtest_capital_preservation --data-dir PATH.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import pandas as pd

from capital_guard import CapitalGuard, HOUR_MS
from capital_sizing import (
    MAX_ALLOCATION, MAX_CORRELATION, MAX_POSITIONS, Costs, EntryPlan, plan_entry, updated_stop,
)
from execution import normalize_spot_bracket
from regime_filter import COLUMNS, closed_candle_features

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT")
WINDOWS = {
    "2022_bear_chop": ("2022-01-01", "2023-01-01"),
    "2023_recovery": ("2023-01-01", "2024-01-01"),
    "2024_trend": ("2024-01-01", "2025-01-01"),
    "2025_volatility": ("2025-01-01", "2026-01-01"),
    "2026_review": ("2026-01-01", "2026-12-05"),
    "continuous_2022_2026": ("2022-01-01", "2026-12-05"),
}
STARTING_CASH = 10_000.0


@dataclass
class Position:
    plan: EntryPlan
    stop: float


def load(data_dir: Path):
    market = {}
    signals = {}
    common = None
    for symbol in SYMBOLS:
        candles = pd.read_csv(data_dir / f"{symbol}_1h.csv")
        candles.index = pd.to_datetime(candles.pop("timestamp_ms"), unit="ms", utc=True)
        candles = candles.loc["2021-10-01":"2026-12-04 23:00", list(COLUMNS)]
        if len(candles) == 0 or candles.index[0] > pd.Timestamp("2021-11-01", tz="UTC"):
            raise ValueError(f"Missing pre-2022 historical warmup for {symbol}")
        if common is not None and not common.equals(candles.index):
            raise ValueError("Replay requires the same complete time grid for all markets")
        common = candles.index
        market[symbol] = candles
        segments = candles.groupby(candles.index.to_series().diff().ne(pd.Timedelta(hours=1)).cumsum())
        completed = [closed_candle_features(segment) for _, segment in segments if len(segment) >= 800]
        available = pd.concat(completed).reindex(candles.index + pd.Timedelta(hours=1))
        available["buy"] = available["buy"].eq(True)
        signals[symbol] = available
    return market, signals


def replay(market, signals, start, end, costs, spot_filters=None):
    index = market[SYMBOLS[0]].index
    opens_ms = index.to_numpy(dtype="datetime64[ms]").astype(np.int64)
    bounds = index.searchsorted([pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC")])
    if bounds[1] <= bounds[0] or index[bounds[1] - 1] + pd.Timedelta(hours=1) != pd.Timestamp(end, tz="UTC"):
        raise ValueError("The test window lacks complete market history")
    bars = np.stack([market[symbol].to_numpy() for symbol in SYMBOLS], axis=1)
    closes = np.log(bars[:, :, 3])
    entries = np.stack([signals[symbol]["buy"].to_numpy() for symbol in SYMBOLS], axis=1)
    atrs = np.stack([signals[symbol]["atr"].to_numpy() for symbol in SYMBOLS], axis=1)
    ratios = np.stack([signals[symbol]["volume_ratio"].to_numpy() for symbol in SYMBOLS], axis=1)
    guard = CapitalGuard()
    cash = peak = STARTING_CASH
    positions = {}
    trades = []
    equity_at_day_end = [STARTING_CASH]
    worst_drawdown = 0.0
    forced_closes = 0

    def exit_at(symbol, price, when):
        nonlocal cash
        position = positions.pop(symbol)
        proceeds = position.plan.amount * price * costs.sell_factor
        net_pnl = proceeds - position.plan.amount * position.plan.cost
        cash += proceeds
        trades.append(net_pnl)
        guard.closed_trade(when, net_pnl)

    def marked(prices):
        gross = sum(pos.plan.amount * prices[symbol] for symbol, pos in positions.items())
        return cash + gross * costs.sell_factor, gross

    first, last = bounds
    first_ms = int(opens_ms[first])
    guard.observe(first_ms, cash)

    for i in range(first, last):
        when = int(opens_ms[i])
        follows_gap = i > first and when - opens_ms[i - 1] != HOUR_MS
        opened, high, low, close = bars[i, :, :4].T
        closed_here = set()
        if guard.flatten_pending or follows_gap:
            for symbol in tuple(positions):
                exit_at(symbol, opened[symbol], when)
                closed_here.add(symbol)
            guard.flatten_pending = False

        for symbol, position in list(positions.items()):
            if opened[symbol] <= position.stop:
                exit_at(symbol, opened[symbol], when)
                closed_here.add(symbol)
            elif opened[symbol] >= position.plan.target:
                exit_at(symbol, position.plan.target, when)
                closed_here.add(symbol)

        # Mark simultaneous opens before spending cash. The completed
        # candle and next opening quote may carry the same bar timestamp.
        opening_equity, _ = marked(opened)
        guard.observe(when + 1, opening_equity)
        peak = max(peak, opening_equity)
        worst_drawdown = max(worst_drawdown, 1 - opening_equity / peak)
        if guard.flatten_pending:
            for symbol in tuple(positions):
                exit_at(symbol, opened[symbol], when + 1)
                closed_here.add(symbol)
            guard.flatten_pending = False

        if i > first and not follows_gap and guard.allows_entry(when + 1):
            candidates = sorted(np.flatnonzero(entries[i - 1]), key=lambda s: (-ratios[i - 1, s], s))
            for symbol in candidates:
                if len(positions) >= MAX_POSITIONS:
                    break
                if symbol in positions or symbol in closed_here:
                    continue
                if positions:
                    returns = np.diff(closes[i - 101:i, [symbol, *positions]], axis=0)
                    correlations = np.corrcoef(returns.T)[0, 1:]
                    if not np.isfinite(correlations).all() or np.any(correlations >= MAX_CORRELATION):
                        continue
                equity, exposure = marked(opened)
                plan = plan_entry(opening=opened[symbol], atr=atrs[i - 1, symbol], equity=equity,
                                  cash=cash, exposure=exposure, costs=costs)
                if plan is None:
                    continue
                if spot_filters is not None:
                    half_spread = costs.spread_bps / 20_000
                    try:
                        amount, stop, target = normalize_spot_bracket(
                            plan, bid=opened[symbol] * (1 - half_spread),
                            ask=opened[symbol] * (1 + half_spread),
                            filters=spot_filters[SYMBOLS[symbol]],
                        )
                    except ValueError:
                        continue
                    plan = replace(plan, amount=float(amount), stop=float(stop), target=float(target),
                                   risk_per_unit=plan.cost - float(stop) * costs.sell_factor)
                cash -= plan.amount * plan.cost
                positions[symbol] = Position(plan, plan.stop)

        for symbol, position in list(positions.items()):
            if low[symbol] <= position.stop:
                exit_at(symbol, position.stop, when + HOUR_MS)
            elif high[symbol] >= position.plan.target:
                exit_at(symbol, position.plan.target, when + HOUR_MS)
            else:
                position.stop = updated_stop(position.plan, position.stop, close[symbol], atrs[i, symbol], costs)

        if i + 1 == last:
            forced_closes = len(positions)
            for symbol in tuple(positions):
                exit_at(symbol, close[symbol], when + HOUR_MS)

        equity, _ = marked(close)
        guard.observe(when + HOUR_MS, equity)
        peak = max(peak, equity)
        worst_drawdown = max(worst_drawdown, 1 - equity / peak)
        if (when + HOUR_MS) % (24 * HOUR_MS) == 0:
            equity_at_day_end.append(equity)

    returns = np.array(equity_at_day_end[1:]) / np.array(equity_at_day_end[:-1]) - 1
    vol = returns.std(ddof=1) if len(returns) > 1 else 0.0
    sharpe = float(returns.mean() * math.sqrt(365) / vol) if vol > 0 else None
    wins = [pnl for pnl in trades if pnl > 0]
    losses = -sum(pnl for pnl in trades if pnl < 0)
    pf = sum(wins) / losses if losses > 0 else None
    gate = cash > STARTING_CASH and 100 * worst_drawdown < 8 and pf is not None and pf > 1.4 and sharpe is not None and sharpe > 1.5
    return {
        "trades": len(trades), "net_usdt": round(float(cash - STARTING_CASH), 2),
        "win_rate_pct": round(100 * len(wins) / len(trades), 2) if trades else None,
        "profit_factor": round(float(pf), 3) if pf is not None else None,
        "max_drawdown_pct": round(100 * worst_drawdown, 3),
        "sharpe_annualized_utc_daily": round(sharpe, 3) if sharpe is not None else None,
        "expectancy_usdt": round(float(sum(trades) / len(trades)), 2) if trades else None,
        "period_end_liquidations": forced_closes, "peak_locked": guard.peak_locked,
        "missing_hours": int((opens_ms[last - 1] - opens_ms[first]) // HOUR_MS + 1 - (last - first)),
        "meets_handover_thresholds": bool(gate),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--spot-filters", type=Path, help="Optional saved Binance Spot exchangeInfo response")
    args = parser.parse_args()
    market, signals = load(args.data_dir)
    spot_filters = None
    if args.spot_filters:
        snapshot = json.loads(args.spot_filters.read_text(encoding="utf-8"))
        spot_filters = {row["symbol"]: row["filters"] for row in snapshot["symbols"]}
        missing = set(SYMBOLS) - spot_filters.keys()
        if missing:
            raise ValueError(f"Exchange filter snapshot is missing: {', '.join(sorted(missing))}")
    scenarios = {"base": Costs(10, 5, 5), "stress": Costs(20, 10, 5)}
    report = {
        "starting_equity_usdt": STARTING_CASH,
        "max_positions": MAX_POSITIONS,
        "max_gross_exposure_pct": 100 * MAX_ALLOCATION,
        "symbols": list(SYMBOLS),
        "method": "Fixed rules, chronological windows, next hourly open, stop first, flatten after archive gaps, 5 bps full spread assumed",
        "costs_bps": {name: {"fee_per_side": costs.fee_bps, "slippage_per_side": costs.slippage_bps,
                             "full_spread": costs.spread_bps} for name, costs in scenarios.items()},
        "filter_assumption": "supplied current Spot filters" if spot_filters else "approximate 10 USDT at stop; unrounded quantities",
        "signal_counts_by_window": {},
        "windows": {},
    }
    for name, (start, end) in WINDOWS.items():
        report["signal_counts_by_window"][name] = int(sum(
            frame.loc[(frame.index >= pd.Timestamp(start, tz="UTC")) & (frame.index < pd.Timestamp(end, tz="UTC")), "buy"].sum()
            for frame in signals.values()
        ))
        report["windows"][name] = {}
        for scenario, costs in scenarios.items():
            metrics = replay(market, signals, start, end, costs, spot_filters)
            report["windows"][name][scenario] = metrics
            print(name, scenario, json.dumps(metrics), flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
