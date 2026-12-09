"""Offline VSRR research components."""

import numpy as np
import pandas as pd
from ta.trend import ADXIndicator
from ta.volatility import AverageTrueRange


def _label_btc_regimes(features: pd.DataFrame) -> pd.DataFrame:
    """Confirm a change only on two consecutive closes with the same new signal."""
    confirmed = "defensive"
    pending = None
    rows = []
    columns = ["close", "sma100", "adx14", "atr14", "atr60"]
    for close, sma, adx, atr, average_atr in features[columns].itertuples(index=False, name=None):
        sufficiently_warm = np.isfinite([close, sma, adx, atr, average_atr]).all()
        candidate = confirmed
        if sufficiently_warm:
            if close < sma:
                candidate = "defensive"
            elif close > sma and adx > 25:
                candidate = "trending"
            elif close > sma and adx < 18:
                candidate = "ranging"

        if candidate == confirmed:
            pending = None
        elif candidate == pending:
            confirmed = candidate
            pending = None
        else:
            pending = candidate

        volatility_override = bool(sufficiently_warm and atr > 1.3 * average_atr)
        exposure_multiplier = 0.0 if confirmed == "defensive" else 1.0
        if volatility_override:
            exposure_multiplier *= 0.5
        rows.append((confirmed, volatility_override, exposure_multiplier))

    return pd.DataFrame(
        rows,
        index=features.index,
        columns=["regime", "volatility_override", "exposure_multiplier"],
    ).astype({"regime": "string", "volatility_override": bool, "exposure_multiplier": float})


def classify_btc_regime(bars: pd.DataFrame, *, as_of: pd.Timestamp) -> pd.DataFrame:
    """Classify completed BTC daily candles indexed by their UTC open time.

    Results are indexed at the UTC close, when the state becomes available.
    Warm-up days are defensive. The volatility override uses the trailing
    60-day average ATR through the current close and halves the active leg's
    exposure without changing its confirmed regime.
    """
    cutoff = pd.Timestamp(as_of)
    if pd.isna(cutoff) or cutoff.tzinfo is None:
        raise ValueError("The cutoff must be a timezone-aware timestamp")
    if not isinstance(bars.index, pd.DatetimeIndex) or bars.index.tz is None:
        raise ValueError("BTC candles require a timezone-aware daily index")

    opens = bars.index.tz_convert("UTC")
    if opens.hasnans or not opens.is_monotonic_increasing or not opens.is_unique or not opens.equals(opens.normalize()):
        raise ValueError("BTC candles must have unique, increasing UTC midnight opens")
    duration = pd.Timedelta(days=1)
    available_at = opens + duration
    ready = available_at <= cutoff
    if not {"high", "low", "close"}.issubset(bars.columns):
        raise ValueError("BTC candles must contain high, low, and close")
    closed = bars.loc[ready, ["high", "low", "close"]].astype(float)
    closed.index = available_at[ready].rename("available_at")
    if len(closed) > 1 and ((closed.index[1:] - closed.index[:-1]) != duration).any():
        raise ValueError("BTC candles have a missing UTC day")
    prices = closed.to_numpy()
    if (not np.isfinite(prices).all() or (prices <= 0).any()
            or (closed["low"] > closed["close"]).any() or (closed["close"] > closed["high"]).any()):
        raise ValueError("BTC candle prices are invalid")

    features = closed[["close"]].assign(
        sma100=closed["close"].rolling(100).mean(), adx14=np.nan, atr14=np.nan, atr60=np.nan,
    )
    if len(closed) >= 100:
        high, low, close = closed["high"], closed["low"], closed["close"]
        features["adx14"] = ADXIndicator(high, low, close, window=14).adx()
        atr = AverageTrueRange(high, low, close, window=14).average_true_range()
        atr.iloc[:13] = np.nan  # The indicator pads its initial window with zeros.
        features["atr14"] = atr
        features["atr60"] = atr.rolling(60).mean()

    return _label_btc_regimes(features)
