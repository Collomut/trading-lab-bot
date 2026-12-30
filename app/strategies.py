"""
Trading strategies — the brain of the bot.

Each strategy analyzes market data using technical indicators
and produces BUY/SELL/HOLD signals. All strategies prioritize
capital preservation over aggressive gains.

Upgraded features:
  - 50 EMA trend filter (buy entries only when sufficient history exists)
  - ATR (Average True Range) volatility calculation for dynamic risk
  - Volume Confirmation Filter (avoids low-liquidity fakeouts)
"""

import logging
import math
from enum import Enum
from dataclasses import dataclass

import pandas as pd
import numpy as np
from ta.trend import ADXIndicator, EMAIndicator, MACD, SMAIndicator
from ta.momentum import RSIIndicator
from ta.volatility import AverageTrueRange

logger = logging.getLogger("bot.strategy")


class Signal(Enum):
    """Trading signal."""
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


@dataclass
class TradeSignal:
    """A trading signal with heuristic metadata.

    Note: `confidence` represents a heuristic rule-matching score (0.0 to 1.0),
    not a calibrated statistical probability of profit (F-21).
    """
    signal: Signal
    symbol: str
    confidence: float  # Heuristic score between 0.0 and 1.0 (not calibrated probability)
    reason: str
    indicators: dict

    def __str__(self):
        emoji = {"BUY": "🟢", "SELL": "🔴", "HOLD": "⚪"}[self.signal.value]
        return (
            f"{emoji} {self.signal.value} {self.symbol} "
            f"(score: {self.confidence:.0%}) — {self.reason}"
        )


def ohlcv_to_dataframe(ohlcv: list) -> pd.DataFrame:
    """Convert ccxt OHLCV data to a pandas DataFrame."""
    df = pd.DataFrame(
        ohlcv,
        columns=["timestamp", "open", "high", "low", "close", "volume"]
    )
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
    df.set_index("timestamp", inplace=True)
    return df


class EMA_Crossover_Strategy:
    """
    Exponential Moving Average Crossover Strategy with Trend Filter.

    BUY when short EMA crosses ABOVE long EMA (bullish crossover).
    SELL when short EMA crosses BELOW long EMA (bearish crossover).

    Risk level: LOW-MEDIUM
    """

    def __init__(self, short_period: int = 9, long_period: int = 21, crossover_lookback: int = 2):
        self.short_period = short_period
        self.long_period = long_period
        self.crossover_lookback = max(1, int(crossover_lookback))

    def analyze(self, df: pd.DataFrame, symbol: str) -> TradeSignal:
        """Analyze data and produce a trading signal."""
        ema_short_indicator = EMAIndicator(close=df["close"], window=self.short_period)
        ema_long_indicator = EMAIndicator(close=df["close"], window=self.long_period)

        df["ema_short"] = ema_short_indicator.ema_indicator()
        df["ema_long"] = ema_long_indicator.ema_indicator()

        if len(df) < self.long_period + 2:
            return TradeSignal(
                signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                reason="Not enough data", indicators={}
            )

        current = df.iloc[-1]
        ema_short_now = current["ema_short"]
        ema_long_now = current["ema_long"]

        if any(pd.isna([ema_short_now, ema_long_now])):
            return TradeSignal(
                signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                reason="Insufficient data for EMA calculation", indicators={}
            )

        indicators = {
            "ema_short": round(ema_short_now, 2),
            "ema_long": round(ema_long_now, 2),
            "price": round(current["close"], 2),
        }

        # Keep a fresh cross actionable for the next two completed candles.
        recent_cross = None
        first_pair = max(1, len(df) - self.crossover_lookback)
        for index in range(first_pair, len(df)):
            previous = df.iloc[index - 1]
            current_pair = df.iloc[index]
            values = [previous["ema_short"], previous["ema_long"],
                      current_pair["ema_short"], current_pair["ema_long"]]
            if any(pd.isna(values)):
                continue
            if values[0] <= values[1] and values[2] > values[3]:
                recent_cross = (Signal.BUY, len(df) - 1 - index)
            elif values[0] >= values[1] and values[2] < values[3]:
                recent_cross = (Signal.SELL, len(df) - 1 - index)

        # Bullish crossover
        if recent_cross and recent_cross[0] == Signal.BUY and ema_short_now > ema_long_now:
            gap_pct = abs(ema_short_now - ema_long_now) / ema_long_now * 100
            confidence = min(0.8, 0.4 + gap_pct * 10)
            return TradeSignal(
                signal=Signal.BUY, symbol=symbol, confidence=confidence,
                reason=f"EMA{self.short_period} crossed above EMA{self.long_period} ({recent_cross[1]} candle(s) ago)",
                indicators=indicators
            )

        # Bearish crossover
        if recent_cross and recent_cross[0] == Signal.SELL and ema_short_now < ema_long_now:
            gap_pct = abs(ema_short_now - ema_long_now) / ema_long_now * 100
            confidence = min(0.8, 0.4 + gap_pct * 10)
            return TradeSignal(
                signal=Signal.SELL, symbol=symbol, confidence=confidence,
                reason=f"EMA{self.short_period} crossed below EMA{self.long_period} ({recent_cross[1]} candle(s) ago)",
                indicators=indicators
            )

        return TradeSignal(
            signal=Signal.HOLD, symbol=symbol, confidence=0.0,
            reason="No crossover detected", indicators=indicators
        )


class RSI_Mean_Reversion_Strategy:
    """
    RSI Mean Reversion Strategy.

    BUY only after RSI recovers upward through the pullback level.
    SELL when RSI rises above the overbought level.

    Risk level: LOW
    """

    def __init__(
        self,
        rsi_period: int = 14,
        oversold: float = 30.0,
        overbought: float = 70.0,
        pullback_recovery: float = 40.0,
    ):
        self.rsi_period = rsi_period
        self.oversold = oversold
        self.overbought = overbought
        self.pullback_recovery = pullback_recovery

    def analyze(self, df: pd.DataFrame, symbol: str) -> TradeSignal:
        """Analyze data and produce a trading signal."""
        rsi_indicator = RSIIndicator(close=df["close"], window=self.rsi_period)
        df["rsi"] = rsi_indicator.rsi()

        if df["rsi"].isna().all():
            return TradeSignal(
                signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                reason="Not enough data for RSI", indicators={}
            )

        current_rsi = df["rsi"].iloc[-1]
        prev_rsi = df["rsi"].iloc[-2] if len(df) > 1 else current_rsi

        if pd.isna(current_rsi):
            return TradeSignal(
                signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                reason="RSI not yet available", indicators={}
            )

        indicators = {
            "rsi": round(current_rsi, 2),
            "price": round(df["close"].iloc[-1], 2),
            "oversold_threshold": self.oversold,
            "overbought_threshold": self.overbought,
            "pullback_recovery_threshold": self.pullback_recovery,
        }

        # Require a confirmed recovery through 40 after a pullback; an RSI that
        # is still falling through oversold territory is not a reversal vote.
        if not pd.isna(prev_rsi) and prev_rsi < self.pullback_recovery <= current_rsi:
            confidence = min(0.75, 0.45 + (current_rsi - self.pullback_recovery) / 100)
            return TradeSignal(
                signal=Signal.BUY, symbol=symbol, confidence=confidence,
                reason=f"RSI pullback recovered above {self.pullback_recovery:.0f} ({prev_rsi:.1f} → {current_rsi:.1f})",
                indicators=indicators
            )

        # Overbought — potential sell
        if current_rsi > self.overbought:
            depth = (current_rsi - self.overbought) / (100 - self.overbought)
            confidence = min(0.85, 0.5 + depth)

            if not pd.isna(prev_rsi) and current_rsi < prev_rsi:
                confidence = min(0.9, confidence + 0.1)
                reason = f"RSI={current_rsi:.1f} overbought AND turning down"
            else:
                reason = f"RSI={current_rsi:.1f} overbought (above {self.overbought})"

            return TradeSignal(
                signal=Signal.SELL, symbol=symbol, confidence=confidence,
                reason=reason, indicators=indicators
            )

        if current_rsi <= self.oversold:
            hold_reason = (
                f"RSI={current_rsi:.1f} oversold (below {self.oversold:.0f}); "
                f"waiting for recovery above {self.pullback_recovery:.0f} before an RSI BUY vote"
            )
        elif current_rsi < self.pullback_recovery:
            hold_reason = (
                f"RSI={current_rsi:.1f} below recovery level {self.pullback_recovery:.0f}; "
                "waiting for a confirmed recovery"
            )
        else:
            hold_reason = f"RSI={current_rsi:.1f} neutral; no RSI threshold trigger"

        return TradeSignal(
            signal=Signal.HOLD, symbol=symbol, confidence=0.0,
            reason=hold_reason,
            indicators=indicators
        )


class MACD_Strategy:
    """
    MACD Strategy.

    BUY when MACD line crosses above signal line.
    SELL when MACD line crosses below signal line.

    Risk level: LOW-MEDIUM
    """

    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9):
        self.fast = fast
        self.slow = slow
        self.signal_period = signal
        self.crossover_lookback = 2

    def analyze(self, df: pd.DataFrame, symbol: str) -> TradeSignal:
        """Analyze data and produce a trading signal."""
        macd_indicator = MACD(
            close=df["close"],
            window_fast=self.fast,
            window_slow=self.slow,
            window_sign=self.signal_period
        )

        df["macd"] = macd_indicator.macd()
        df["macd_signal"] = macd_indicator.macd_signal()
        df["macd_hist"] = macd_indicator.macd_diff()

        if df["macd"].isna().all() or df["macd_signal"].isna().all():
            return TradeSignal(
                signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                reason="Not enough data for MACD", indicators={}
            )

        current = df.iloc[-1]

        if any(pd.isna([current["macd"], current["macd_signal"]])):
            return TradeSignal(
                signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                reason="MACD values not yet available", indicators={}
            )

        indicators = {
            "macd": round(current["macd"], 4),
            "macd_signal": round(current["macd_signal"], 4),
            "macd_histogram": round(current["macd_hist"], 4),
            "price": round(current["close"], 2),
        }

        recent_cross = None
        first_pair = max(1, len(df) - self.crossover_lookback)
        for index in range(first_pair, len(df)):
            previous = df.iloc[index - 1]
            current_pair = df.iloc[index]
            values = [previous["macd"], previous["macd_signal"],
                      current_pair["macd"], current_pair["macd_signal"]]
            if any(pd.isna(values)):
                continue
            if values[0] <= values[1] and values[2] > values[3]:
                recent_cross = (Signal.BUY, len(df) - 1 - index)
            elif values[0] >= values[1] and values[2] < values[3]:
                recent_cross = (Signal.SELL, len(df) - 1 - index)

        # Bullish crossover
        if (recent_cross and recent_cross[0] == Signal.BUY
                and current["macd"] > current["macd_signal"]):
            confidence = min(0.75, 0.4 + abs(current["macd_hist"]) * 100)
            return TradeSignal(
                signal=Signal.BUY, symbol=symbol, confidence=confidence,
                reason=f"MACD crossed above signal line ({recent_cross[1]} candle(s) ago)",
                indicators=indicators
            )

        # Bearish crossover
        if (recent_cross and recent_cross[0] == Signal.SELL
                and current["macd"] < current["macd_signal"]):
            confidence = min(0.75, 0.4 + abs(current["macd_hist"]) * 100)
            return TradeSignal(
                signal=Signal.SELL, symbol=symbol, confidence=confidence,
                reason=f"MACD crossed below signal line ({recent_cross[1]} candle(s) ago)",
                indicators=indicators
            )

        return TradeSignal(
            signal=Signal.HOLD, symbol=symbol, confidence=0.0,
            reason="No MACD crossover", indicators=indicators
        )


class MacroDonchianEma72Strategy:
    """Research candidate: 7-day breakout above EMA480, exit below EMA72.

    Signals use completed hourly candles. The execution/risk layer supplies the
    prior-five-bar swing stop with a 4% maximum distance and a distant 100xATR
    target used by the independent replay as a finite approximation of no cap.
    """

    ENTRY_LOOKBACK = 168
    MACRO_EMA_PERIOD = 480
    EXIT_EMA_PERIOD = 72
    MIN_CANDLES = 2500
    INTERVAL = pd.Timedelta(hours=1)

    def __init__(self, max_atr_pct: float = 2.5):
        # Skip entries when ATR14 exceeds this share of price. The tuning sweep
        # (research/EMA72_TUNING_2026_11_15.md) showed this trims drawdown at
        # equal profit factor; exits are never gated by volatility.
        value = float(max_atr_pct)
        if not math.isfinite(value) or value <= 0:
            raise ValueError("max_atr_pct must be a finite value greater than 0")
        self.max_atr_pct = value

    def analyze(self, df: pd.DataFrame, symbol: str, *, in_position: bool = False) -> TradeSignal:
        empty = TradeSignal(Signal.HOLD, symbol, 0.0, "Waiting for 2,500 contiguous hourly candles", {})
        required = {"high", "low", "close"}
        if df is None or len(df) < self.MIN_CANDLES or not required.issubset(df.columns):
            return empty
        if not isinstance(df.index, pd.DatetimeIndex):
            return TradeSignal(Signal.HOLD, symbol, 0.0, "Hourly candle timestamps are unavailable", {})
        window = df.iloc[-self.MIN_CANDLES:]
        if window.index.has_duplicates or not window.index.is_monotonic_increasing:
            return TradeSignal(Signal.HOLD, symbol, 0.0, "Candle timestamps are invalid", {})
        if not window.index.to_series().diff().iloc[1:].eq(self.INTERVAL).all():
            return TradeSignal(Signal.HOLD, symbol, 0.0, "A gap exists in the 2,500-candle strategy warmup", {})

        try:
            close = pd.to_numeric(window["close"], errors="raise")
            high = pd.to_numeric(window["high"], errors="raise")
            low = pd.to_numeric(window["low"], errors="raise")
            values = np.concatenate((close.to_numpy(), high.to_numpy(), low.to_numpy()))
            if not np.isfinite(values).all() or (close <= 0).any() or (high <= 0).any() or (low <= 0).any():
                raise ValueError("non-finite or non-positive candle values")
            if (high < low).any() or (close > high).any() or (close < low).any():
                raise ValueError("inconsistent OHLC values")
            macro_ema = EMAIndicator(close=close, window=self.MACRO_EMA_PERIOD).ema_indicator()
            exit_ema = EMAIndicator(close=close, window=self.EXIT_EMA_PERIOD).ema_indicator()
            atr = AverageTrueRange(high=high, low=low, close=close, window=14).average_true_range()
            prior_high = high.shift(1).rolling(self.ENTRY_LOOKBACK, min_periods=self.ENTRY_LOOKBACK).max()
            swing_low = low.shift(1).rolling(5, min_periods=5).min()
            current_close = float(close.iloc[-1])
            macro_value = float(macro_ema.iloc[-1])
            exit_value = float(exit_ema.iloc[-1])
            high_value = float(prior_high.iloc[-1])
            swing_value = float(swing_low.iloc[-1])
            atr_value = float(atr.iloc[-1])
            if not all(math.isfinite(v) and v > 0 for v in (
                current_close, macro_value, exit_value, high_value, swing_value, atr_value
            )):
                raise ValueError("indicator warmup is incomplete")
            # Matches research/backtest_tune_ema72.py: ATR14 as a percentage of the
            # completed close. Applied to entries only, never to exits.
            atr_pct = atr_value / current_close * 100.0
        except (TypeError, ValueError, OverflowError) as exc:
            return TradeSignal(Signal.HOLD, symbol, 0.0, f"Invalid strategy data ({type(exc).__name__})", {})

        breakout_ready = bool(current_close > high_value and current_close > macro_value)
        atr_within_band = bool(atr_pct <= self.max_atr_pct)
        indicators = {
            "close": current_close,
            "ema480": macro_value,
            "ema72": exit_value,
            "donchian_high168": high_value,
            "swing_low_5": swing_value,
            "atr": atr_value,
            "atr_pct": atr_pct,
            "max_atr_pct": self.max_atr_pct,
            "strategy": "macro_donchian_ema72",
            "breakout_ready": breakout_ready,
            # entry_ready is the tradeable state: a breakout that also passes the
            # entry-only volatility band. Templates key their badges off this.
            "entry_ready": bool(breakout_ready and atr_within_band),
            "exit_ready": bool(current_close < exit_value),
        }
        if in_position:
            if current_close < exit_value:
                return TradeSignal(
                    Signal.SELL, symbol, 0.85,
                    f"Completed 1h close below EMA72 ({current_close:.8g} < {exit_value:.8g})",
                    indicators,
                )
            return TradeSignal(Signal.HOLD, symbol, 0.0, "Position open; waiting for a completed close below EMA72", indicators)

        if breakout_ready:
            if not atr_within_band:
                return TradeSignal(
                    Signal.HOLD, symbol, 0.0,
                    (f"Breakout skipped: ATR14 {atr_pct:.2f}% of price exceeds the "
                     f"{self.max_atr_pct:.2f}% volatility band"),
                    indicators,
                )
            return TradeSignal(
                Signal.BUY, symbol, 0.85,
                f"Completed 1h close broke the prior 168-bar high above EMA480",
                indicators,
            )
        return TradeSignal(Signal.HOLD, symbol, 0.0, "No 168-bar breakout above EMA480", indicators)


class DowntrendRsiRecoveryTestnetStrategy:
    """Low-risk, experimental long-only downtrend recovery route for Testnet.

    The regime router must first confirm a stable downtrend. Entry then waits
    for RSI(14) to recover through a configurable oversold level (default 25).
    The default was lowered from the original 40 after a cost-adjusted sweep
    (research/backtest_downtrend_variants.py): the deeper trigger had a higher
    profit factor in the 2024-2025 validation (1.26 vs 0.29) and 2026 review
    (1.55 vs 1.01) slices at the cost of fewer entries. No long-only downtrend
    candidate passed the profit-factor screen in all three slices, so this
    remains entry-disabled by default. The execution layer applies a 0.20%
    equity risk budget, a four-percent-capped swing stop, and a 2-ATR target.
    This is not a validated live-market strategy.
    """

    MIN_CANDLES = 2500
    INTERVAL = pd.Timedelta(hours=1)
    STRATEGY_ID = "downtrend_rsi_recovery_testnet"

    def __init__(self, rsi_recovery_level: float = 25.0):
        value = float(rsi_recovery_level)
        if not math.isfinite(value) or not 10.0 <= value <= 45.0:
            raise ValueError("rsi_recovery_level must be a finite value between 10 and 45")
        self.rsi_recovery_level = value

    def analyze(self, df: pd.DataFrame, symbol: str, *, in_position: bool = False) -> TradeSignal:
        if df is None or len(df) < self.MIN_CANDLES or not {"high", "low", "close"}.issubset(df.columns):
            return TradeSignal(Signal.HOLD, symbol, 0.0, "Waiting for 2,500 contiguous hourly candles", {})
        if not isinstance(df.index, pd.DatetimeIndex):
            return TradeSignal(Signal.HOLD, symbol, 0.0, "Hourly candle timestamps are unavailable", {})
        window = df.iloc[-self.MIN_CANDLES:]
        if window.index.has_duplicates or not window.index.is_monotonic_increasing or not window.index.to_series().diff().iloc[1:].eq(self.INTERVAL).all():
            return TradeSignal(Signal.HOLD, symbol, 0.0, "A gap exists in the 2,500-candle strategy warmup", {})
        try:
            close = pd.to_numeric(window["close"], errors="raise")
            high = pd.to_numeric(window["high"], errors="raise")
            low = pd.to_numeric(window["low"], errors="raise")
            values = np.concatenate((close.to_numpy(), high.to_numpy(), low.to_numpy()))
            if not np.isfinite(values).all() or (close <= 0).any() or (high <= 0).any() or (low <= 0).any() or (high < low).any() or (close > high).any() or (close < low).any():
                raise ValueError("invalid OHLC values")
            rsi = RSIIndicator(close, window=14).rsi()
            ema20 = EMAIndicator(close, window=20).ema_indicator()
            ema200 = EMAIndicator(close, window=200).ema_indicator()
            adx = ADXIndicator(high, low, close, window=14).adx()
            atr = AverageTrueRange(high, low, close, window=14).average_true_range()
            swing_low = low.shift(1).rolling(5, min_periods=5).min()
            i = len(window) - 1
            vals = [float(series.iloc[i]) for series in (rsi, rsi.shift(1), ema20, ema200, ema200.shift(24), adx, atr, swing_low)]
            if not all(math.isfinite(value) and value > 0 for value in vals):
                raise ValueError("indicator warmup is incomplete")
            rsi_now, rsi_prev, ema20_now, ema200_now, ema200_prev, adx_now, atr_now, swing_now = vals
            close_now = float(close.iloc[i])
        except (TypeError, ValueError, OverflowError, IndexError) as exc:
            return TradeSignal(Signal.HOLD, symbol, 0.0, f"Invalid recovery-strategy data ({type(exc).__name__})", {})

        atr_pct = atr_now / close_now * 100.0
        trend_ok = close_now < ema200_now and ema200_now < ema200_prev
        regime_ok = adx_now >= 25.0 and atr_pct <= 3.0
        entry_ready = trend_ok and regime_ok and rsi_prev < self.rsi_recovery_level <= rsi_now
        exit_ready = close_now > ema20_now or rsi_now > 70.0
        indicators = {
            "strategy": self.STRATEGY_ID,
            "close": close_now,
            "rsi": rsi_now,
            "ema20": ema20_now,
            "ema200": ema200_now,
            "ema200_24h_slope_pct": (ema200_now / ema200_prev - 1.0) * 100.0,
            "adx": adx_now,
            "atr": atr_now,
            "atr_pct": atr_pct,
            "swing_low_5": swing_now,
            "rsi_recovery_level": self.rsi_recovery_level,
            "entry_ready": entry_ready,
            "exit_ready": exit_ready,
            "risk_multiplier": 0.20,
        }
        if in_position:
            if exit_ready:
                return TradeSignal(Signal.SELL, symbol, 0.85, "Completed 1h close above EMA20 or RSI above 70", indicators)
            return TradeSignal(Signal.HOLD, symbol, 0.0, "Recovery position open; waiting for EMA20 or RSI exit", indicators)
        if entry_ready:
            return TradeSignal(Signal.BUY, symbol, 0.65, f"Downtrend recovery: RSI crossed above {self.rsi_recovery_level:g} after stable regime confirmation", indicators)
        return TradeSignal(Signal.HOLD, symbol, 0.0, "No RSI recovery entry in the confirmed downtrend", indicators)


class MacroTrendPullbackStrategy:
    """Multi-timeframe trend continuation strategy: 1H pullback re-entry in confirmed macro uptrend.

    This candidate safely increases completed trade frequency without lowering
    risk standards or chasing breakout tops.
    
    Rules:
      1. Macro Trend: 1H Close > EMA200, EMA20 > EMA50, and EMA200 is rising over 24h.
      2. Pullback: Current or previous 1H Low touches or dips below EMA20 (value zone).
      3. Reclaim: Completed 1H candle closes bullish (Close > Open) and reclaims EMA9.
      4. Volatility Gate: ATR14 / Close * 100 <= max_atr_pct (default 3.0%).
      5. Exit: Completed 1H close below trailing EMA36 (locks in trend gains faster than EMA72).
      6. Stop Reference: Prior 5-bar swing low, floored at 4% below entry price.
    """

    MIN_CANDLES = 600
    INTERVAL = pd.Timedelta(hours=1)
    STRATEGY_ID = "macro_trend_pullback"

    def __init__(self, max_atr_pct: float = 3.0):
        value = float(max_atr_pct)
        if not math.isfinite(value) or value <= 0:
            raise ValueError("max_atr_pct must be a finite value greater than 0")
        self.max_atr_pct = value

    def analyze(self, df: pd.DataFrame, symbol: str, *, in_position: bool = False) -> TradeSignal:
        empty = TradeSignal(Signal.HOLD, symbol, 0.0, f"Waiting for {self.MIN_CANDLES} contiguous hourly candles", {})
        required = {"open", "high", "low", "close"}
        if df is None or len(df) < self.MIN_CANDLES or not required.issubset(df.columns):
            return empty
        if not isinstance(df.index, pd.DatetimeIndex):
            return TradeSignal(Signal.HOLD, symbol, 0.0, "Hourly candle timestamps are unavailable", {})
        window = df.iloc[-self.MIN_CANDLES:]
        if window.index.has_duplicates or not window.index.is_monotonic_increasing:
            return TradeSignal(Signal.HOLD, symbol, 0.0, "Candle timestamps are invalid", {})
        if not window.index.to_series().diff().iloc[1:].eq(self.INTERVAL).all():
            return TradeSignal(Signal.HOLD, symbol, 0.0, f"A gap exists in the {self.MIN_CANDLES}-candle strategy warmup", {})

        try:
            close = pd.to_numeric(window["close"], errors="raise")
            high = pd.to_numeric(window["high"], errors="raise")
            low = pd.to_numeric(window["low"], errors="raise")
            open_ = pd.to_numeric(window["open"], errors="raise")
            values = np.concatenate((close.to_numpy(), high.to_numpy(), low.to_numpy(), open_.to_numpy()))
            if not np.isfinite(values).all() or (close <= 0).any() or (high <= 0).any() or (low <= 0).any() or (open_ <= 0).any():
                raise ValueError("non-finite or non-positive candle values")
            if (high < low).any() or (close > high).any() or (close < low).any() or (open_ > high).any() or (open_ < low).any():
                raise ValueError("inconsistent OHLC values")

            ema9 = EMAIndicator(close=close, window=9).ema_indicator()
            ema20 = EMAIndicator(close=close, window=20).ema_indicator()
            ema50 = EMAIndicator(close=close, window=50).ema_indicator()
            ema36 = EMAIndicator(close=close, window=36).ema_indicator()
            ema200 = EMAIndicator(close=close, window=200).ema_indicator()
            atr = AverageTrueRange(high=high, low=low, close=close, window=14).average_true_range()
            swing_low = low.shift(1).rolling(5, min_periods=5).min()

            i = len(window) - 1
            close_now = float(close.iloc[i])
            open_now = float(open_.iloc[i])
            low_now = float(low.iloc[i])
            low_prev = float(low.iloc[i - 1])
            ema9_now = float(ema9.iloc[i])
            ema20_now = float(ema20.iloc[i])
            ema20_prev = float(ema20.iloc[i - 1])
            ema50_now = float(ema50.iloc[i])
            ema36_now = float(ema36.iloc[i])
            ema200_now = float(ema200.iloc[i])
            ema200_24h_ago = float(ema200.iloc[i - 24])
            atr_now = float(atr.iloc[i])
            swing_now = float(swing_low.iloc[i])

            check_vals = (
                close_now, open_now, low_now, low_prev, ema9_now, ema20_now,
                ema20_prev, ema50_now, ema36_now, ema200_now, ema200_24h_ago,
                atr_now, swing_now
            )
            if not all(math.isfinite(v) and v > 0 for v in check_vals):
                raise ValueError("indicator warmup is incomplete")

            atr_pct = atr_now / close_now * 100.0
        except (TypeError, ValueError, OverflowError, IndexError) as exc:
            return TradeSignal(Signal.HOLD, symbol, 0.0, f"Invalid strategy data ({type(exc).__name__})", {})

        macro_bullish = bool(close_now > ema200_now and ema20_now > ema50_now and ema200_now > ema200_24h_ago)
        pulled_back = bool(low_now <= ema20_now or low_prev <= ema20_prev)
        reclaimed = bool(close_now > open_now and close_now > ema9_now)
        atr_within_band = bool(atr_pct <= self.max_atr_pct)
        entry_ready = bool(macro_bullish and pulled_back and reclaimed and atr_within_band)
        exit_ready = bool(close_now < ema36_now)

        indicators = {
            "close": close_now,
            "ema9": round(ema9_now, 4),
            "ema20": round(ema20_now, 4),
            "ema36": round(ema36_now, 4),
            "ema50": round(ema50_now, 4),
            "ema200": round(ema200_now, 4),
            "ema200_24h_slope_pct": round((ema200_now / ema200_24h_ago - 1.0) * 100.0, 4),
            "swing_low_5": round(swing_now, 4),
            "atr": round(atr_now, 4),
            "atr_pct": round(atr_pct, 4),
            "max_atr_pct": self.max_atr_pct,
            "strategy": self.STRATEGY_ID,
            "macro_bullish": macro_bullish,
            "pulled_back": pulled_back,
            "reclaimed": reclaimed,
            "entry_ready": entry_ready,
            "exit_ready": exit_ready,
        }

        if in_position:
            if exit_ready:
                return TradeSignal(
                    Signal.SELL, symbol, 0.85,
                    f"Completed 1h close below EMA36 ({close_now:.8g} < {ema36_now:.8g})",
                    indicators,
                )
            return TradeSignal(
                Signal.HOLD, symbol, 0.0,
                "Position open; waiting for a completed close below EMA36",
                indicators,
            )

        if entry_ready:
            return TradeSignal(
                Signal.BUY, symbol, 0.85,
                "1H EMA20 pullback reclaimed with bullish close in confirmed macro uptrend",
                indicators,
            )

        if not macro_bullish:
            reason = "No macro uptrend (Close must exceed rising EMA200 with EMA20 > EMA50)"
        elif not pulled_back:
            reason = "Waiting for price pullback to EMA20 value zone"
        elif not reclaimed:
            reason = "Pullback observed; waiting for bullish close above EMA9 to confirm reclaim"
        else:
            reason = f"Setup skipped: ATR14 {atr_pct:.2f}% exceeds {self.max_atr_pct:.2f}% limit"

        return TradeSignal(Signal.HOLD, symbol, 0.0, reason, indicators)


class CombinedStrategy:
    """
    Combined rules-based strategy:
      1. Fixed 50-period EMA trend filter: only buy in uptrend.
      2. Multi-indicator consensus: 2/3 agreement across EMA, RSI, MACD.
      3. Volume confirmation: rejects low-volume false breaks.
      4. Dynamic ATR calculation for volatility-adaptive stops.

    """

    def __init__(
        self,
        use_trend_filter: bool = True,
        trend_period: int = 50,
        regime_filter_enabled: bool = True,
        min_trend_adx: float = 20.0,
        max_atr_pct: float = 3.0,
    ):
        self.ema = EMA_Crossover_Strategy()
        self.rsi = RSI_Mean_Reversion_Strategy()
        self.macd = MACD_Strategy()
        self.use_trend_filter = use_trend_filter
        self.trend_period = trend_period
        self.regime_filter_enabled = regime_filter_enabled
        self.min_trend_adx = min_trend_adx
        self.max_atr_pct = max_atr_pct

    def analyze(self, df: pd.DataFrame, symbol: str) -> TradeSignal:
        """
        Run multi-indicator consensus with trend & volume safety filters.
        """
        # Calculate ATR for volatility context
        atr_indicator = AverageTrueRange(
            high=df["high"], low=df["low"], close=df["close"], window=14
        )
        df["atr"] = atr_indicator.average_true_range()
        current_atr = df["atr"].iloc[-1] if not df["atr"].isna().all() else 0.0

        # A fixed, inspectable gate: pause new BUYs in weak-trend or unusually
        # volatile conditions. It never changes its own thresholds.
        regime_ok = True
        regime_reason = "Regime filter disabled"
        regime_adx = np.nan
        atr_pct = np.nan
        regime_label = "filter_off"
        if self.regime_filter_enabled:
            if len(df) < 30:
                regime_ok = False
                regime_reason = "Not enough candles to classify market regime"
                regime_label = "unknown"
            else:
                try:
                    adx_indicator = ADXIndicator(
                        high=df["high"], low=df["low"], close=df["close"], window=14
                    )
                    regime_adx = float(adx_indicator.adx().iloc[-1])
                    current_close = float(df["close"].iloc[-1])
                    atr_pct = (float(current_atr) / current_close * 100.0) if current_close > 0 else np.nan
                    if not np.isfinite(regime_adx) or not np.isfinite(atr_pct):
                        raise ValueError("Non-finite regime indicator")
                    if atr_pct > self.max_atr_pct:
                        regime_ok = False
                        regime_reason = f"High volatility ({atr_pct:.2f}% ATR > {self.max_atr_pct:.2f}% limit)"
                        regime_label = "high_volatility"
                    elif regime_adx < self.min_trend_adx:
                        regime_ok = False
                        regime_reason = f"Weak trend ({regime_adx:.1f} ADX < {self.min_trend_adx:.1f} minimum)"
                        regime_label = "weak_trend"
                    else:
                        regime_reason = f"Trend conditions pass ({regime_adx:.1f} ADX, {atr_pct:.2f}% ATR)"
                        regime_label = "trend"
                except Exception as exc:
                    regime_ok = False
                    regime_reason = f"Regime unavailable; entry paused ({exc})"
                    regime_label = "unknown"

        # Calculate volume moving average
        vol_sma_indicator = SMAIndicator(close=df["volume"], window=20)
        df["vol_sma20"] = vol_sma_indicator.sma_indicator()
        current_vol = df["volume"].iloc[-1]
        vol_avg = df["vol_sma20"].iloc[-1] if not df["vol_sma20"].isna().all() else current_vol
        volume_ok = not (
            not pd.isna(vol_avg) and vol_avg > 0 and current_vol < 0.3 * vol_avg
        )
        volume_detail = (
            "Volume is below 30% of the 20-candle average"
            if not volume_ok else "Volume filter passes"
        )

        # Fixed EMA period; never shrink the trend rule when history is short.
        trend_ok_for_buy = True
        trend_reason = ""
        trend_val = None

        if self.use_trend_filter:
            if len(df) < self.trend_period:
                trend_ok_for_buy = False
                trend_reason = f"Trend filter unavailable: need {self.trend_period} completed candles"
            else:
                trend_ind = EMAIndicator(close=df["close"], window=self.trend_period)
                df["ema_trend"] = trend_ind.ema_indicator()
                trend_val = df["ema_trend"].iloc[-1]
                current_close = df["close"].iloc[-1]

                if pd.isna(trend_val):
                    trend_ok_for_buy = False
                    trend_reason = "Trend filter unavailable; buy entry blocked"
                elif current_close < trend_val:
                    trend_ok_for_buy = False
                    trend_reason = f"Downtrend filter: Price ${current_close:,.2f} < EMA{self.trend_period} ${trend_val:,.2f}"

        # Run sub-strategies
        signals = [
            self.ema.analyze(df.copy(), symbol),
            self.rsi.analyze(df.copy(), symbol),
            self.macd.analyze(df.copy(), symbol),
        ]

        buy_signals = [s for s in signals if s.signal == Signal.BUY]
        sell_signals = [s for s in signals if s.signal == Signal.SELL]

        all_indicators = {
            "atr": round(current_atr, 4) if not pd.isna(current_atr) else 0.0,
            "atr_pct": round(float(atr_pct), 3) if np.isfinite(atr_pct) else None,
            "adx": round(float(regime_adx), 2) if np.isfinite(regime_adx) else None,
            "market_regime": regime_label,
            "volume": round(current_vol, 2),
            "vol_avg20": round(vol_avg, 2) if not pd.isna(vol_avg) else 0.0,
            "entry_gates": {
                "regime": {"enabled": bool(self.regime_filter_enabled), "passed": bool(regime_ok), "detail": str(regime_reason)[:240]},
                "trend": {
                    "enabled": bool(self.use_trend_filter),
                    "passed": bool(trend_ok_for_buy),
                    "detail": str(trend_reason or ("Trend filter passes" if self.use_trend_filter else "Trend filter is off"))[:240],
                },
                "volume": {"enabled": True, "passed": bool(volume_ok), "detail": volume_detail},
            },
        }
        if trend_val and not pd.isna(trend_val):
            all_indicators["ema_trend"] = round(trend_val, 2)

        for s in signals:
            all_indicators.update(s.indicators)
        # Expose the component decisions for status/API diagnostics so a HOLD
        # can be explained without reconstructing hidden votes.
        all_indicators["strategy_votes"] = {
            name: {
                "signal": item.signal.value,
                "reason": item.reason,
                "confidence": round(float(item.confidence), 3),
            }
            for name, item in zip(("ema", "rsi", "macd"), signals)
        }
        all_indicators["consensus_required"] = 2
        buy_candidate = len(buy_signals) >= 2
        all_indicators["buy_candidate"] = buy_candidate
        all_indicators["buy_candidate_votes"] = len(buy_signals)
        all_indicators["sell_candidate_votes"] = len(sell_signals)
        for gate in all_indicators["entry_gates"].values():
            gate["relevant_to_current_buy"] = buy_candidate

        # Handle SELL signals
        if len(sell_signals) >= 2:
            avg_confidence = np.mean([s.confidence for s in sell_signals])
            reasons = " + ".join([s.reason for s in sell_signals])
            return TradeSignal(
                signal=Signal.SELL, symbol=symbol,
                confidence=min(0.95, avg_confidence + 0.1),
                reason=f"SELL CONSENSUS ({len(sell_signals)}/3 agree): {reasons}",
                indicators=all_indicators
            )

        # Handle BUY signals (Must pass Trend Filter + Agreement)
        if len(buy_signals) >= 2:
            if not regime_ok:
                return TradeSignal(
                    signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                    reason=f"BUY PAUSED: {regime_reason}",
                    indicators=all_indicators
                )

            # Check Trend Filter
            if not trend_ok_for_buy:
                return TradeSignal(
                    signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                    reason=f"BUY BLOCKED by {trend_reason}",
                    indicators=all_indicators
                )

            # Check Volume Filter (avoid trading on extreme volume drought)
            if not pd.isna(vol_avg) and vol_avg > 0 and current_vol < 0.3 * vol_avg:
                return TradeSignal(
                    signal=Signal.HOLD, symbol=symbol, confidence=0.0,
                    reason=f"BUY BLOCKED by low volume ({current_vol:.1f} vs avg {vol_avg:.1f})",
                    indicators=all_indicators
                )

            avg_confidence = np.mean([s.confidence for s in buy_signals])
            reasons = " + ".join([s.reason for s in buy_signals])
            return TradeSignal(
                signal=Signal.BUY, symbol=symbol,
                confidence=min(0.95, avg_confidence + 0.1),
                reason=f"BUY CONSENSUS ({len(buy_signals)}/3 agree): {reasons}",
                indicators=all_indicators
            )

        return TradeSignal(
            signal=Signal.HOLD, symbol=symbol, confidence=0.0,
            reason=(f"No consensus (BUY: {len(buy_signals)}/3, SELL: {len(sell_signals)}/3); "
                    f"EMA {signals[0].signal.value}, RSI {signals[1].signal.value}, "
                    f"MACD {signals[2].signal.value}"),
            indicators=all_indicators
        )


def get_strategy(
    name: str,
    *,
    regime_filter_enabled: bool = True,
    min_trend_adx: float = 20.0,
    max_atr_pct: float = 3.0,
    ema72_max_atr_pct: float = 2.5,
):
    """Factory function to get a strategy by name."""
    if name == "wide_swings":
        from wide_swings import WideSwings
        return WideSwings()
    strategies = {
        "ema_crossover": EMA_Crossover_Strategy,
        "rsi_mean_reversion": RSI_Mean_Reversion_Strategy,
        "macd": MACD_Strategy,
        "combined": CombinedStrategy,
        "macro_donchian_ema72": MacroDonchianEma72Strategy,
        "macro_trend_pullback": MacroTrendPullbackStrategy,
        # Dynamic routing currently has one evidence-screened Testnet candidate;
        # the router selects it only in stable uptrends and otherwise returns HOLD.
        "dynamic_regime": MacroDonchianEma72Strategy,
    }
    if name not in strategies:
        raise ValueError(
            f"Unknown strategy '{name}'. Available: {list(strategies.keys())}"
        )
    if name == "combined":
        return CombinedStrategy(
            regime_filter_enabled=regime_filter_enabled,
            min_trend_adx=min_trend_adx,
            max_atr_pct=max_atr_pct,
        )
    if name == "macro_trend_pullback":
        return MacroTrendPullbackStrategy(max_atr_pct=max_atr_pct)
    if name in {"macro_donchian_ema72", "dynamic_regime"}:
        # The EMA72 profile uses its own research-validated volatility band so the
        # legacy MAX_ATR_PCT default for the combined strategy cannot leak in.
        return MacroDonchianEma72Strategy(max_atr_pct=ema72_max_atr_pct)
    return strategies[name]()
