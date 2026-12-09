"""Offline archived Binance Spot momentum screen. No exchange or bot imports."""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

SYMBOLS = ("ADAUSDT", "BNBUSDT", "BTCUSDT", "DOGEUSDT", "ETHUSDT", "LINKUSDT", "SOLUSDT", "XRPUSDT")
START = pd.Timestamp("2023-03-25", tz="UTC")
TRAIN = pd.Timestamp("2024-01-01", tz="UTC")
REVIEW = pd.Timestamp("2025-01-01", tz="UTC")
END = pd.Timestamp("2026-11-01", tz="UTC")
CANDIDATES = {
    "A_4h": (4, 42, 30, False),
    "A_1d": (24, 30, 20, False),
    "B_1d": (24, 30, 20, True),
}


def load_bars(directory, hours, start, end):
    hourly_index = pd.date_range(start, end, freq="1h", inclusive="left")
    opens, closes = {}, {}
    for symbol in SYMBOLS:
        data = pd.read_csv(directory / f"{symbol}_1h.csv", usecols=["timestamp_ms", "open", "close"])
        data.index = pd.to_datetime(data["timestamp_ms"], unit="ms", utc=True)
        expected = data.reindex(hourly_index)
        prices = expected[["open", "close"]].to_numpy()
        if not np.isfinite(prices).all() or (prices <= 0).any() or len(expected) % hours:
            raise ValueError(f"{symbol}: archived period is incomplete or contains invalid prices")
        bars = expected.resample(f"{hours}h")
        opens[symbol], closes[symbol] = bars["open"].first(), bars["close"].last()
    return pd.DataFrame(opens), pd.DataFrame(closes)


def target_weights(closes, cutoff, hours, momentum, vol_period, use_variance_ratio):
    """Return weights indexed by the later open at which each signal may execute."""
    duration = pd.Timedelta(hours=hours)
    closed = closes.loc[closes.index + duration <= cutoff]
    returns = np.log(closed).diff()
    vol = returns.rolling(vol_period).std() * np.sqrt(365 * 24 / hours)
    eligible = closed.pct_change(momentum, fill_method=None) > 0
    if use_variance_ratio:
        weekly = returns.rolling(5).sum()
        ratio = weekly.rolling(250).var() / (5 * returns.rolling(250).var())
        eligible &= ratio > 1.1
    weights = (0.15 / vol).clip(upper=1).where(eligible & vol.notna(), 0)
    ranked = weights.rank(axis=1, ascending=False, method="first")
    weights = weights.where(ranked <= 3, 0) * (0.20 / 3)
    weights.index += duration
    return weights


def simulate(opens, closes, weights, start, end, side_cost):
    """Mark at UTC close and fill exclusively at a subsequent bar open."""
    bars = opens.loc[(opens.index >= start) & (opens.index < end)]
    if bars.empty:
        raise ValueError("Empty evaluation period")
    closing = closes.loc[bars.index].to_numpy()
    targets = weights.reindex(bars.index).fillna(0).to_numpy()
    cash = 10_000.0
    shares = np.zeros(len(bars.columns))
    trade_cashflows = np.zeros(len(shares))
    entries = [None] * len(shares)
    completed, equity = [], []
    for opened_at, prices, mark, target in zip(bars.index, bars.to_numpy(), closing, targets):
        nav = cash + shares @ prices
        # Reserve the maximum buy cost so the target gross cap also holds after fees.
        want = target * nav * (1 - side_cost * 0.20) / prices
        order = want - shares
        deltas = order * prices
        cashflows = -deltas - abs(deltas) * side_cost
        for idx in range(len(shares)):
            if want[idx] > 0 and shares[idx] == 0:
                entries[idx] = opened_at
            trade_cashflows[idx] += cashflows[idx]
            if want[idx] == 0 and shares[idx] > 0:
                completed.append((entries[idx], opened_at, float(trade_cashflows[idx])))
                trade_cashflows[idx] = 0
        cash += cashflows.sum()
        shares = want
        equity.append(cash + shares @ mark)
    daily = pd.Series(equity, index=bars.index).resample("1D").last()
    returns = daily.pct_change()
    returns.iloc[0] = daily.iloc[0] / 10_000 - 1
    return daily, returns, completed


def sharpe(returns):
    if len(returns) < 2 or returns.std() <= 0:
        return None
    return float(np.sqrt(365) * returns.mean() / returns.std())


def summarize(daily, returns, trades):
    downside = np.sqrt(returns.clip(upper=0).pow(2).mean())
    drawdown = (1 - daily / daily.cummax().clip(lower=10_000)).max()
    peaks_90d = daily.rolling(90, min_periods=1).max()
    peaks_90d.iloc[:89] = peaks_90d.iloc[:89].clip(lower=10_000)
    annualized = (daily.iloc[-1] / 10_000) ** (365 / len(daily)) - 1
    profits = sum(pnl for _, _, pnl in trades if pnl > 0)
    losses = -sum(pnl for _, _, pnl in trades if pnl < 0)
    # Merging overlapping holds gives a conservative count for clustered altcoin bets.
    cluster_end = None
    clusters = 0
    for entry, exit, _ in sorted(trades):
        if cluster_end is None or entry > cluster_end:
            clusters += 1
            cluster_end = exit
        else:
            cluster_end = max(cluster_end, exit)
    return {
        "return_pct": float((daily.iloc[-1] / 10_000 - 1) * 100),
        "sharpe": sharpe(returns),
        "sortino": float(np.sqrt(365) * returns.mean() / downside) if downside else None,
        "profit_factor": profits / losses if losses else None,
        "round_trips": len(trades),
        "non_overlapping_trade_clusters": clusters,
        "max_rolling_90d_drawdown_pct": float((1 - daily / peaks_90d).max() * 100),
        "calmar": float(annualized / drawdown) if drawdown > 0 else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    results = {}
    for name, (hours, momentum, vol_period, variance_ratio) in CANDIDATES.items():
        opens, closes = load_bars(args.data, hours, START, END)
        weights = target_weights(closes, END, hours, momentum, vol_period, variance_ratio)
        results[name] = {}
        for bps in (15, 25):
            cost = bps / 10_000
            _, reference_returns, _ = simulate(opens, closes, weights, TRAIN, REVIEW, cost)
            daily, returns, trades = simulate(opens, closes, weights, REVIEW, END, cost)
            metrics = summarize(daily, returns, trades)
            reference = sharpe(reference_returns)
            metrics["historical_sharpe_ratio"] = (
                metrics["sharpe"] / reference
                if reference is not None and reference > 0 and metrics["sharpe"] is not None
                else None
            )
            test_days = pd.Timedelta(days=21 if hours == 24 else 10.5)
            fold_starts = pd.date_range(REVIEW, END - test_days, freq=test_days)
            # Use bar counts: half-day 4h fold boundaries need no interpolation.
            fold_returns = []
            for start in fold_starts:
                stop = start + test_days
                _, evaluation, _ = simulate(opens, closes, weights, start, stop, cost)
                fold_returns.append(float((evaluation.add(1).prod() - 1) * 100))
            metrics["positive_fixed_rule_folds"] = sum(value > 0 for value in fold_returns)
            metrics["full_fixed_rule_folds"] = len(fold_returns)
            results[name][str(bps)] = metrics
    print(json.dumps({
        "reference_start": str(TRAIN.date()),
        "historical_review_start": str(REVIEW.date()),
        "historical_review_end_exclusive": str(END.date()),
        "eligible_for_promotion": False,
        "validation_limits": [
            "Previously inspected historical archive",
            "Fixed rules with no parameter selection",
            "Full prior-trial registry unavailable for deflated Sharpe",
        ],
        "candidates_by_cost_bps_per_side": results,
    }, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
