"""Regression tests for the V1 capital-preservation handover."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import ccxt
import numpy as np
import pandas as pd
import pytest

from capital_guard import DAY_MS, HOUR_MS, CapitalGuard
from capital_sizing import Costs, MAX_ALLOCATION, REWARD_RISK, RISK_FRACTION, acceptable_spread, plan_entry, updated_stop
from exchange import ExchangeConnector
from execution import ReadBackoff, ReadCooldown, normalize_spot_bracket
from regime_filter import closed_candle_features
from state_store import StateStore


def candles(rows=1400):
    index = pd.date_range("2024-01-01", periods=rows, freq="h", tz="UTC")
    x = np.arange(rows)
    base = 100 + 0.02 * x + 3 * np.sin(x / 75)
    price = {"open": base, "high": base + .4, "low": base - .4,
             "close": base + .15 * np.sin(x / 4), "volume": 100 + x % 30}
    return pd.DataFrame(price, index=index)


def test_four_hour_alignment_and_prefix_causality():
    data = candles()
    prefix = data.iloc[:1175]
    observed = closed_candle_features(prefix)
    adversarial = data.copy()
    adversarial.iloc[len(prefix):, :4] *= 1.35
    actual = closed_candle_features(adversarial).loc[observed.index]
    pd.testing.assert_frame_equal(observed, actual, check_freq=False)
    warm = observed.dropna(subset=["adx_4h"]).adx_4h
    assert warm.index[0].minute == 0
    for timestamp, value in warm.items():
        if timestamp.hour % 4:
            assert value == pytest.approx(warm.get(timestamp.floor("4h"), value))


def test_candle_gap_duplicate_and_invalid_volume_are_rejected():
    data = candles()
    for malformed in (data.drop(data.index[802]), pd.concat([data.iloc[:900], data.iloc[899:]])):
        with pytest.raises(ValueError):
            closed_candle_features(malformed)
    data.iloc[-1, -1] = -1
    with pytest.raises(ValueError):
        closed_candle_features(data)


def test_round_trip_risk_target_and_stop_never_loosen():
    costs = Costs(10, 5, 5)
    plan = plan_entry(opening=100, atr=2, equity=10_000, cash=2000, exposure=1500, costs=costs)
    assert plan is not None
    assert plan.amount * plan.cost + 1500 <= MAX_ALLOCATION * 10_000 + 1e-8
    assert plan.amount * plan.risk_per_unit <= RISK_FRACTION * 10_000 + 1e-8
    assert (plan.target * costs.sell_factor - plan.cost) / plan.risk_per_unit == pytest.approx(REWARD_RISK)
    at_1r = (plan.cost + 1.01 * plan.risk_per_unit) / costs.sell_factor
    break_even = updated_stop(plan, plan.stop, at_1r, 2, costs)
    assert break_even * costs.sell_factor == pytest.approx(plan.cost)
    at_2r = (plan.cost + 2 * plan.risk_per_unit) / costs.sell_factor
    trailed = updated_stop(plan, break_even, at_2r, 2, costs)
    assert trailed > break_even
    assert updated_stop(plan, trailed, at_1r, 3, costs) == trailed
    assert plan_entry(opening=100, atr=2, equity=10_000, cash=2000, exposure=2000, costs=costs) is None
    assert not acceptable_spread(99.96, 100.04)


def test_rolling_daily_pause_and_loss_cooldown_survive_sqlite_restart():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "capital.sqlite3"
        start = int(datetime(2026, 1, 1, 22, tzinfo=UTC).timestamp() * 1000)
        guard = CapitalGuard()
        guard.observe(start, 10_000)
        guard.observe(start + 3 * HOUR_MS, 9_750)
        assert guard.flatten_pending
        guard.save(StateStore(path))
        guard = CapitalGuard.load(StateStore(path))
        assert not guard.allows_entry(start + 4 * HOUR_MS)
        assert guard.flatten_pending
        guard.flatten_pending = False
        assert not guard.allows_entry(start + DAY_MS)
        after_daily = start + DAY_MS + 3 * HOUR_MS
        guard.observe(after_daily, 9_750)
        assert guard.allows_entry(after_daily)
        for _ in range(3):
            guard.closed_trade(after_daily, -1)
        guard.save(StateStore(path))
        guard = CapitalGuard.load(StateStore(path))
        guard.observe(after_daily + 3 * HOUR_MS, 9_747)
        assert not guard.allows_entry(after_daily + 3 * HOUR_MS)
        guard.observe(after_daily + 4 * HOUR_MS, 9_747)
        assert guard.allows_entry(after_daily + 4 * HOUR_MS)
        guard.observe(after_daily + 5 * HOUR_MS, 9_499)
        assert guard.peak_locked and guard.flatten_pending


def test_native_spot_filter_preflight_rounds_without_increasing_risk():
    filters = [
        {"filterType": "PRICE_FILTER", "minPrice": ".01", "maxPrice": "100000", "tickSize": ".01"},
        {"filterType": "LOT_SIZE", "minQty": ".001", "maxQty": "1000", "stepSize": ".001"},
        {"filterType": "MARKET_LOT_SIZE", "minQty": ".002", "maxQty": "1000", "stepSize": ".002"},
        {"filterType": "NOTIONAL", "minNotional": "10", "maxNotional": "100000",
         "applyMinToMarket": True, "applyMaxToMarket": True},
    ]
    plan = plan_entry(opening=100, atr=1.307, equity=10000, cash=2000, exposure=9, costs=Costs(10, 5, 5))
    amount, stop, target = normalize_spot_bracket(plan, bid=99.98, ask=100.02, filters=filters)
    assert amount <= Decimal(str(plan.amount)) and amount % Decimal(".002") == 0
    assert stop >= Decimal(str(plan.stop)) and target >= Decimal(str(plan.target))
    filters[-1]["minNotional"] = "10000"
    with pytest.raises(ValueError, match="minimum notional"):
        normalize_spot_bracket(plan, bid=99.98, ask=100.02, filters=filters)


def test_read_backoff_obeys_rate_limit_and_ban():
    now = [100.0]
    waits = []
    retry = ReadBackoff(clock=lambda: now[0], sleep=waits.append)
    stalled = Mock(side_effect=[ccxt.RequestTimeout(), ccxt.ExchangeNotAvailable(), {"ok": True}])
    assert retry.run(stalled, lambda _: None, lambda: {}) == {"ok": True}
    assert waits == [.2, .4]
    blocked = Mock(side_effect=ccxt.RateLimitExceeded())
    with pytest.raises(ccxt.RateLimitExceeded):
        retry.run(blocked, lambda _: 429, lambda: {"Retry-After": "42"})
    stalled.reset_mock()
    with pytest.raises(ReadCooldown):
        retry.run(stalled, lambda _: None, lambda: {})
    stalled.assert_not_called()
    now[0] = 142.0
    banned = Mock(side_effect=ccxt.DDoSProtection())
    with pytest.raises(ccxt.DDoSProtection):
        retry.run(banned, lambda _: 418, lambda: {"Retry-After": "240"})
    assert retry.next_allowed == 382


def test_public_backoff_is_independent_of_paper_client():
    connector = object.__new__(ExchangeConnector)
    connector.exchange = Mock()
    connector.exchange.fetch_order_book.return_value = {"asks": [], "bids": []}
    connector.market_data_exchange = Mock()
    connector.market_data_exchange.last_response_headers = {"Retry-After": "10"}
    connector.market_data_exchange.fetch_ohlcv.side_effect = ccxt.RateLimitExceeded("429")
    assert connector.fetch_ohlcv("BTC/USDT", "1h", 10) == []
    assert connector.fetch_ohlcv("BTC/USDT", "1h", 10) == []
    assert connector.market_data_exchange.fetch_ohlcv.call_count == 1
    assert connector.get_order_book("BTC/USDT") == {"asks": [], "bids": []}


def automated_entry_fixture(open_positions, bid, ask, equity=10_000.0, free_cash=10_000.0):
    from bot_engine import TradingBot
    from config import BotConfig
    from strategies import Signal, TradeSignal

    bot = object.__new__(TradingBot)
    bot.config = BotConfig(dashboard_token="test", post_only_entries=False)
    bot.config.strategy.name = "combined"
    bot._bot_managed_equity = Mock(return_value=equity)
    bot.risk_manager = Mock()
    bot.risk_manager.open_positions = open_positions
    bot.risk_manager.can_open_position.return_value = (True, "")
    bot.risk_manager.calculate_stop_loss.return_value = 96.0
    bot.risk_manager.calculate_position_size.return_value = 20.0
    bot.exchange = Mock()
    bot.exchange.get_usdt_balance.return_value = free_cash
    bot.exchange.get_current_price.return_value = 100.0
    bot.exchange.get_market_limits.return_value = {"active": True}
    bot.exchange.amount_to_precision.side_effect = lambda _, amount: str(amount)
    bot.exchange.get_order_book.return_value = {"bids": [[bid, 1000]], "asks": [[ask, 1000]]}
    bot._has_correlated_open_position = Mock(return_value=(False, ""))
    bot._submit_market_order = Mock(return_value=(None, "fixture"))
    bot._handle_buy_signal(TradeSignal(Signal.BUY, "BTC/USDT", 1.0, "fixture", {}))
    return bot


def test_automated_book_check_blocks_wide_spread_and_fourth_position():
    wide = automated_entry_fixture({}, 99.96, 100.04)
    wide._submit_market_order.assert_not_called()
    assert "5.0 bps" in wide.risk_manager.store.append_event.call_args.args[1]["reason"]
    open_two = {"ETH/USDT": object(), "SOL/USDT": object()}
    third = automated_entry_fixture(open_two, 99.98, 100.0, equity=10_000, free_cash=8_200)
    third._submit_market_order.assert_called_once()
    assert third._submit_market_order.call_args.args[2] * Decimal("100.3") <= Decimal("200")

    full = automated_entry_fixture(open_two | {"XRP/USDT": object()}, 99.98, 100.0)
    full._submit_market_order.assert_not_called()
    assert "3-position limit" in full.risk_manager.store.append_event.call_args.args[1]["reason"]


def test_automated_size_respects_remaining_portfolio_cash_exposure():
    bot = automated_entry_fixture({"ETH/USDT": object()}, 99.98, 100.02, equity=10_000, free_cash=8_100)
    amount = bot._submit_market_order.call_args.args[2]
    ceiling = Decimal("100.02") * (1 + Decimal(str(bot.config.max_slippage_bps)) / 10_000)
    assert Decimal(0) < amount * ceiling <= Decimal(100)  # 2,000 cap less 1,900 deployed.


def test_gap_loss_trips_account_protection_before_a_new_entry():
    from research.backtest_capital_preservation import SYMBOLS, replay

    index = pd.date_range("2026-01-01", periods=24, freq="h", tz="UTC")
    market = {}
    signals = {}
    for symbol in SYMBOLS:
        candles = pd.DataFrame({"open": 100., "high": 100.5, "low": 99.5,
                                "close": 100., "volume": 1000.}, index=index)
        if symbol == "BTCUSDT":
            candles.loc[index[2]:, ["open", "high", "low", "close"]] = (70., 70.5, 69.5, 70.)
        market[symbol] = candles
        decisions = pd.DataFrame({"buy": False, "atr": 1., "volume_ratio": 2.}, index=index)
        if symbol == "BTCUSDT":
            decisions.loc[index[0], "buy"] = True
        if symbol == "ETHUSDT":
            decisions.loc[index[1], "buy"] = True
        signals[symbol] = decisions

    result = replay(market, signals, "2026-01-01", "2026-01-02", Costs(10, 5, 5))
    assert result["peak_locked"]
    assert result["trades"] == 1
    assert result["net_usdt"] < -500  # The stop fills at the adverse open, not its trigger.
