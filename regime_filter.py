"""Causal 4h regime and hourly entry features for the V1 capital candidate."""

from __future__ import annotations

import numpy as np
import pandas as pd
from ta.momentum import RSIIndicator
from ta.trend import ADXIndicator, MACD
from ta.volatility import AverageTrueRange

HOUR = pd.Timedelta(hours=1)
COLUMNS = ("open", "high", "low", "close", "volume")


def closed_candle_features(candles: pd.DataFrame) -> pd.DataFrame:
    """Build a row at the close of each hourly bar from opening-time indexed input."""
    index = candles.index
    if (not isinstance(index, pd.DatetimeIndex) or index.tz is None
            or not index.is_monotonic_increasing or not index.is_unique
            or not index.equals(index.floor("h"))
            or not index.to_series().diff().iloc[1:].eq(HOUR).all()
            or len(index) < 800):
        raise ValueError("Expected at least 800 contiguous UTC hourly candles")
    hourly = candles.loc[:, list(COLUMNS)].astype(float).copy()
    hourly.index = index.tz_convert("UTC")
    if not np.isfinite(hourly.to_numpy()).all() or (hourly.volume < 0).any():
        raise ValueError("Non-finite prices or invalid volume")
    bounds = hourly[["open", "close"]]
    if (hourly.low.le(0) | hourly.low.gt(bounds.min(axis=1)) | hourly.high.lt(bounds.max(axis=1))).any():
        raise ValueError("Inconsistent OHLC ranges")

    grouped = hourly.resample("4h", label="right", closed="left")
    higher = grouped.agg({"high": "max", "low": "min", "close": "last"}).loc[grouped.size().eq(4)]
    close = higher.close
    higher["adx"] = ADXIndicator(higher.high, higher.low, close, window=14).adx()
    higher["ema200"] = close.ewm(span=200, adjust=False, min_periods=200).mean()
    ema50 = close.ewm(span=50, adjust=False, min_periods=50).mean()
    higher["ema50_slope"] = ema50.div(ema50.shift(6)).sub(1)
    higher["regime"] = np.select(
        [higher.ema200.isna(), higher.adx.lt(20), higher.adx.le(25),
         close.gt(higher.ema200) & higher.ema50_slope.gt(0),
         close.lt(higher.ema200) & higher.ema50_slope.lt(0)],
        ["warmup", "range", "transition", "uptrend", "downtrend"],
        default="mixed",
    )
    hourly.index = hourly.index + HOUR
    aligned = higher.reindex(hourly.index, method="ffill")
    atr = AverageTrueRange(hourly.high, hourly.low, hourly.close, window=14).average_true_range()
    atr_fraction = atr.div(hourly.close).where(atr.gt(0))
    prior_range = atr_fraction.shift(1).rolling(100, min_periods=100)
    atr_low = prior_range.quantile(.10)
    atr_high = prior_range.quantile(.95)
    acceptable_volatility = atr_fraction.between(atr_low, atr_high)

    close = hourly.close
    ema20 = close.ewm(span=20, adjust=False, min_periods=20).mean()
    band = ema20 - 1.5 * atr
    rsi = RSIIndicator(close, window=14).rsi()
    rsi_hook = rsi.shift().lt(35) & rsi.gt(rsi.shift())
    touched = hourly.low.le(band)
    reclaim = (touched | touched.shift(1, fill_value=False)) & close.gt(band) & close.gt(hourly.open)
    pullback = rsi_hook | reclaim

    hist = MACD(close).macd_diff()
    momentum_shift = hist.diff().gt(0) & hist.diff().shift().le(0)
    bullish_engulfing = (close.gt(hourly.open) & close.shift().lt(hourly.open.shift())
                         & hourly.open.le(close.shift()) & close.ge(hourly.open.shift()))
    volume_ratio = hourly.volume.div(hourly.volume.shift().rolling(20, min_periods=20).mean().replace(0, np.nan))
    confirmation = volume_ratio.gt(1.2) & (momentum_shift | bullish_engulfing)
    approved = aligned.regime.eq("uptrend") & acceptable_volatility & pullback & confirmation

    return pd.DataFrame({
        "regime": aligned.regime.fillna("warmup"),
        "adx_4h": aligned.adx,
        "atr": atr,
        "atr_pct": atr_fraction * 100,
        "volatility_ok": acceptable_volatility,
        "pullback": pullback,
        "confirmation": confirmation,
        "volume_ratio": volume_ratio,
        "buy": approved,
    }, index=hourly.index)
