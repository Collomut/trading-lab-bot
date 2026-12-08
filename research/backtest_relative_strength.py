"""Fixed-universe research screen for a long-only relative-strength candidate.

Compare a daily winner among the four highest trailing-turnover markets with
the stable-uptrend Donchian route. Both use the same next-open fill model,
portfolio constraints, and cost scenarios. Close times define daily decisions.
This survivor-only screen does not reproduce maker queues or the live router's
separate downtrend route. Run from the checkout with hourly CSVs in research/data.
"""
from __future__ import annotations

import argparse
import json

import pandas as pd
from ta.volatility import AverageTrueRange

from backtest_downtrend_rsi_recovery import EXPANDED_SYMBOLS
from backtest_ema72_donchian import HOUR_MS
from backtest_frequency_variants import build_variant, gate_masks, load_market
from backtest_strategy import FEE_BPS, SLIPPAGE_BPS, STRESS_FEE_BPS, STRESS_SLIPPAGE_BPS, simulate, summarize


def build_frames(markets: dict[str, pd.DataFrame]) -> tuple[dict, dict]:
    closes = pd.DataFrame({symbol: frame.set_index("timestamp_ms").close for symbol, frame in markets.items()})
    if closes.empty or closes.isna().any().any() or not closes.index.to_series().diff().iloc[1:].eq(HOUR_MS).all():
        raise ValueError("Relative-strength screen requires aligned, contiguous hourly archives")
    turnover = pd.DataFrame({
        symbol: frame.set_index("timestamp_ms").eval("close * volume") for symbol, frame in markets.items()
    })
    liquid = turnover.rolling(720).median().rank(axis=1, ascending=False, method="first").le(4)
    momentum = closes.pct_change(168, fill_method=None)
    rank = momentum.where(liquid & momentum.gt(0)).rank(axis=1, ascending=False, method="first")
    decision_bar = (closes.index // HOUR_MS) % 24 == 23
    baseline, rotation = {}, {}
    for symbol, market in markets.items():
        atr = AverageTrueRange(market.high, market.low, market.close, window=14).average_true_range()
        atr_ok = atr.div(market.close).le(0.025)
        trend = gate_masks(market)["production_3bar"]
        baseline[symbol] = build_variant(market, 168, trend & atr_ok.to_numpy())
        rotated = market.copy()
        rotated["atr"] = atr
        rotated["swing_low_reference"] = market.low.shift(1).rolling(5).min()
        rotated["signal"] = "HOLD"
        eligible_rank = rank[symbol].to_numpy()
        rotated.loc[decision_bar & ~(eligible_rank <= 2), "signal"] = "SELL"
        rotated.loc[decision_bar & (eligible_rank == 1) & atr_ok.to_numpy(), "signal"] = "BUY"
        rotation[symbol] = rotated
    return baseline, rotation


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, help="First day of evaluation in UTC (YYYY-MM-DD)")
    parser.add_argument("--end", required=True, help="First day excluded from evaluation in UTC (YYYY-MM-DD)")
    args = parser.parse_args()
    start, end = (int(pd.Timestamp(day, tz="UTC").timestamp() * 1000) for day in (args.start, args.end))
    markets = {symbol: load_market(symbol) for symbol in sorted(EXPANDED_SYMBOLS)}
    if start >= end or any(
        frame.timestamp_ms.iloc[0] > start - 2500 * HOUR_MS or frame.timestamp_ms.iloc[-1] < end - HOUR_MS
        for frame in markets.values()
    ):
        parser.error("Every symbol needs 2,500 hours of warmup and full coverage of the requested period")
    markets = {
        symbol: frame.loc[frame.timestamp_ms.between(start - 2500 * HOUR_MS, end - HOUR_MS)].reset_index(drop=True)
        for symbol, frame in markets.items()
    }
    baseline, rotation = build_frames(markets)
    variants = (("stable_uptrend_breakout", baseline), ("daily_relative_strength", rotation))
    cost_scenarios = (("base", FEE_BPS, SLIPPAGE_BPS), ("stress", STRESS_FEE_BPS, STRESS_SLIPPAGE_BPS))
    for variant, frames in variants:
        for costs, fee, slippage in cost_scenarios:
            simulation = simulate(
                frames, fee, slippage, start_timestamp_ms=start, end_timestamp_ms=end,
                initial_stop_model="swing_low_floor_4pct", take_profit_atr_multiple=100.0,
                enable_breakeven_trailing=False,
            )
            result = summarize(variant, simulation)
            result["period_end_liquidations"] = sum(trade["reason"] == "period_end" for trade in simulation["trades"])
            print(json.dumps({"costs": costs, **result}, allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
