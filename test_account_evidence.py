import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from account_evidence import attribution, origin, recent_buys
from dashboard import _closed_trade_rows
from risk_manager import normalize_trade_records


class AccountEvidenceTests(unittest.TestCase):
    def test_attribution_uses_entry_never_exit_label(self):
        sale = dict(action="SELL", strategy="risk_managed", timestamp="2026-12-05T10:00:00Z",
                    symbol="BTC/USDT", fee=.2, accounting_complete=True, pnl=-12)
        rows, missing = _closed_trade_rows([
            dict(sale, route="manual_operator", strategy="wide_swings"),
            dict(sale, route="wide_swings", pnl=5),
            dict(sale, route="macro_donchian_ema72", pnl=2),
            dict(sale, pnl=-3), dict(sale, accounting_complete=False),
        ])
        self.assertEqual(missing, 1)
        report = attribution(rows)
        self.assertEqual(report["Manual"]["net"], -12)
        self.assertEqual(report["Wide Swings"]["net"], 5)
        self.assertEqual(report["Trial"]["net"], 2)
        self.assertEqual(report["Other / unknown"]["net"], -3)
        self.assertEqual(sum(v["net"] for v in report.values()), -8)
        self.assertEqual(origin(dict(strategy="wide_swings")), "Other / unknown")

    def test_archive_replacement_and_unresolved(self):
        sale = dict(action="SELL", order_id="1", timestamp="2026-12-05T10:00:00Z",
                    symbol="BTC/USDT", accounting_complete=False, route="manual_operator")
        result = normalize_trade_records([sale, dict(sale, accounting_complete=True, pnl=4, fee=.1),
                                          dict(sale, order_id="2")])
        rows, pending = _closed_trade_rows(result)
        self.assertEqual((len(result),len(rows),pending), (2,1,1))
        self.assertIsNone(attribution(rows)["Wide Swings"]["net"])

    def test_attempts_use_only_confirmed_terminal_quantities(self):
        now = datetime(2026,12,31,20,tzinfo=timezone.utc)
        buy = dict(side="BUY", state="CANCELED", filled="0", created_at=now.isoformat(),
                   applied=True, request_json={"source":"bot"}, client_order_id="private")
        rows = [buy, dict(buy,state="REJECTED"), dict(buy,state="FILLED",filled=1),
                dict(buy,state="PARTIAL_CLOSED",filled=".01"), dict(buy,filled=".2"),
                dict(buy,state="UNKNOWN"), dict(buy,filled="NaN"), dict(buy,applied=False),
                dict(buy,request_json={"source":"manual"}), dict(buy,request_json=None),
                dict(buy,side="SELL"), dict(buy,created_at=(now+timedelta(seconds=1)).isoformat()),
                dict(buy,created_at=(now-timedelta(days=8)).isoformat())]
        result = recent_buys(SimpleNamespace(list_order_intents=lambda limit: rows),now)
        self.assertEqual(result["attempts"],8)
        self.assertEqual(result["unresolved"],4)
        for key in ("full","partial","canceled","rejected","manual","unknown_source"):
            self.assertEqual(result[key],1)
        self.assertNotIn("private",str(result))

    def test_failure_and_truncation_do_not_claim_zero_fills(self):
        for rows in ([{}]*10000, [{"side":"BUY","created_at":"bad"}],None):
            self.assertIsNone(recent_buys(SimpleNamespace(list_order_intents=lambda n: rows),
                                          datetime.now(timezone.utc)))

    def test_quote_coverage_counts_intents_and_measures_only_observed_delays(self):
        now = datetime.now(timezone.utc)
        a = dict(side="BUY", state="CANCELED", applied=True, filled="0",
                 created_at=now.isoformat(), request_json={"source":"bot"})
        q = dict(bid=1, ask=2, bid_size=3, ask_size=4, returned_ms=100, cancel_requested_ms=110)
        b = dict(a, response_json={"demo_quotes_v1":[q,dict(q,cancel_requested_ms=120),
                                                     dict(q,cancel_requested_ms=1)]})
        summary = recent_buys(SimpleNamespace(list_order_intents=lambda n:[a,b]),now)
        self.assertEqual(summary["with_quotes"],1)
        self.assertEqual(summary["cancel_samples"],2)
        self.assertEqual(summary["median_cancel_wait_ms"],15)
        self.assertNotIn("ask_size",str(summary))
