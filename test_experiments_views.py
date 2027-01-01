import unittest
from pathlib import Path
from test_demo_replay import ModelTests as _Fixture
from demo_replay import Evidence, H, iso
from futures_paper_view import execution_review


class Experiments(unittest.TestCase):
    def test_separate_trial_and_wide_in_same_hour(self):
        f = _Fixture()
        f.setUp()
        second = f.syms[1]
        f.checks.append(dict(created_at=iso(f.t+1500), details=dict(
            symbol=second,signal="BUY",candle_timestamp=f.t-H,indicators={"strategy":"wide_swings"})))
        f.orders.append(dict(f.orders[0],symbol=second,state="CANCELED",filled=0))
        f.trades[0]["pnl"]=7
        ev=Evidence((f.checks,f.events,f.orders,f.trades),f.t,f.t+f.n*H)
        wide=ev.audit(0)
        self.assertEqual((wide["signals"],wide["submitted"],wide["filled"],wide["actual_net"]),(1,1,0,0))
        self.assertEqual(wide["rows"][0]["symbol"],second)
        self.assertEqual(ev.audit(1)["actual_net"],7)
        self.assertEqual(ev.audit()["signals"],2)

    def test_aggregate_only(self):
        row=dict(full=1,partial=0,unchanged=0,unresolved=1,unfilled=1,closes=0,net=None,order_id="private")
        sample=dict(cutoff=1798546800000,coverage=dict(all_eight=4,expected=5,missing=1),
                    cases=dict(ordinary=row,delayed=row,severe=row),details=["private"])
        public=execution_review(sample)
        self.assertNotIn("private",str(public))
        self.assertIsNone(public["cases"]["ordinary"]["net"])
        row.update(closes=1,net="-2.3")
        self.assertEqual(execution_review(sample)["cases"]["ordinary"]["net"],-2.3)
        row.update(net="nan")
        with self.assertRaises(ValueError):
            execution_review(sample)
        row.update(net="5")
        sample["coverage"]["expected"]=4
        with self.assertRaises(ValueError):
            execution_review(sample)

    def test_modes_and_sibling_link(self):
        page=(Path(__file__).parent/"templates"/"funding_rebound.html").read_text(encoding="utf-8")
        for view in ("demo","matched","execution","archive"):
            self.assertIn('data-view="'+view+'"',page)
        self.assertIn("v1-profit-observer-production.up.railway.app/#trend-check",page)
        self.assertIn("statement?.restricted",page)
        self.assertIn("data-pair=\"experiment\"",page)


class ResearchFeedTests(unittest.TestCase):
    def fetch(self, payload, size=300, status=200):
        from unittest.mock import patch, MagicMock, AsyncMock
        from dashboard import WebDashboard

        with patch("aiohttp.ClientSession") as session:
            client = session.return_value.__aenter__.return_value = MagicMock()
            request = client.get.return_value.__aenter__.return_value
            request.status = status
            request.content_length = size
            request.json = AsyncMock(return_value=payload)
            with self.assertRaises(StopIteration) as completed:
                WebDashboard.handle_strategy_research(None, {}).send(None)
            response = completed.exception.value
            client.get.assert_called_once_with(
                "http://experiment-reports.railway.internal:8796/scores/accounts", allow_redirects=False)
            self.assertIn("no-store", response.headers["Cache-Control"])
            return response

    def test_score_response(self):
        import json
        report = {"days": [], "accounts": [{"cases": {}, "complete": False}],
                  "weekly": [{"cases": {"normal": [0, 0, None, 0, 0, None]}}]}
        response = self.fetch(report)
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.text), report)

    def test_rejects_oversize_redirects_and_bad_shapes(self):
        for size, status in [(None, 200), (600000, 200), (20, 302)]:
            r = self.fetch({"days": [], "weekly": [], "accounts": []}, size, status)
            self.assertEqual(r.status, 503)
        self.assertEqual(self.fetch({"days": [], "weekly": [], "accounts": {}}).status, 503)
        r = self.fetch({"days": [], "weekly": [], "accounts": [], "unexpected": "private"})
        self.assertEqual(r.status, 503)
        self.assertNotIn("private", r.text)
