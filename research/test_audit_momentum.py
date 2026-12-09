import numpy as np
import pandas as pd

from research.backtest_audit_momentum import simulate, target_weights


def test_incomplete_bar_cannot_change_next_open_signal():
    index = pd.date_range("2025-01-01", periods=50, freq="4h", tz="UTC")
    closes = pd.DataFrame({"BTCUSDT": np.linspace(100, 102, len(index))}, index=index)
    cutoff = index[-1] + pd.Timedelta(hours=3)
    before = target_weights(closes, cutoff, 4, 42, 30, False)
    closes.iloc[-1, 0] = 20
    after = target_weights(closes, cutoff, 4, 42, 30, False)
    pd.testing.assert_frame_equal(before, after)
    assert after.index[-1] == index[-1]
    assert after.iloc[-1, 0] > 0


def test_caps_and_subsequent_open_pricing():
    index = pd.date_range("2025-01-01", periods=50, freq="4h", tz="UTC")
    closes = pd.DataFrame(
        {symbol: np.linspace(100, 101, len(index)) for symbol in ("A", "B", "C", "D")},
        index=index,
    )
    weights = target_weights(closes, index[-1], 4, 42, 30, False)
    assert weights.iloc[-1].gt(0).sum() == 3
    assert weights.sum(axis=1).max() <= 0.20
    assert weights.max().max() <= 0.20 / 3

    opens = pd.DataFrame({"A": [100, 200, 300, 400]}, index=index[:4])
    targets = pd.DataFrame({"A": [0.2, 0]}, index=index[1:3])
    _, _, trades = simulate(opens, opens, targets, index[0], index[4], 0)
    assert trades == [(index[1], index[2], 1000.0)]
