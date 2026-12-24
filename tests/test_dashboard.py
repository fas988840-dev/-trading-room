"""لوحة المتابعة: العزل عن التداول، تهريب النصوص، وعدم كشف الملفات. بلا شبكة خارجية."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import dashboard as db
import live_feed
import trading_room as tr
import whale_feed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
JUP = live_feed.WATCHLIST[1][1]


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        for module, name in ((live_feed, "PRICE_LOG"), (live_feed, "DECISION_LOG"), (live_feed, "CLOSED_LOG"),
                             (live_feed, "AGENT_LOG"), (whale_feed, "EVENT_LOG"), (db, "OUT_FILE"), (db, "DISPLAY_LOG")):
            p = patch.object(module, name, os.path.join(tmp.name, name))
            p.start()
            self.addCleanup(p.stop)

    def stamp(self, minutes=0):
        return (NOW - timedelta(minutes=minutes)).isoformat(timespec="seconds")

    def prices(self, items):
        for minutes, price in items:
            live_feed.append_csv(live_feed.PRICE_LOG, live_feed.PRICE_FIELDS,
                                 {"time": self.stamp(minutes), "symbol": "SOL", "price": price})

    def test_empty_logs_build_a_page(self):
        page = db.build(now=NOW)
        self.assertIn("لا قرارات بعد", page)
        self.assertIn("لا صفقات كبيرة مسجلة بعد", page)
        self.assertIn("البيانات قديمة", page)

    def test_real_decision_shows_agent_scores_and_reason(self):
        room = tr.ChiefOrchestrator(tr.TradingConfig(), tr.Notifier())
        opp = tr.Opportunity("SOL", "main", 60.0, 1e6, 1e3, True, True, [], [], [60.0] * 10)
        with contextlib.redirect_stdout(io.StringIO()), \
             patch.object(tr, "emergency_stop_active", return_value=False), \
             patch.object(live_feed, "now_iso", return_value=self.stamp()):
            decision = room.evaluate(opp)
            live_feed.log_decision(opp, decision)
        page = db.build(now=NOW)
        self.assertIn(decision.reason, page)
        self.assertIn(f"<b>{decision.weighted_score:.1f}</b>", page)
        for name in db.AGENT_NAMES.values():
            self.assertIn(name, page)
        row = db.read_csv(live_feed.AGENT_LOG)[0]
        self.assertEqual([float(row[k]) for k, _ in room.pipeline], [r.score for r in decision.reports])
        self.assertIn("البيانات حديثة", page)

    def test_log_text_is_escaped(self):
        evil = '<script>alert(1)</script>"'
        live_feed.append_csv(live_feed.DECISION_LOG, live_feed.DECISION_FIELDS, {
            "time": self.stamp(), "symbol": "SOL", "action": evil, "score": evil, "reason": evil, "price": evil})
        live_feed.append_csv(whale_feed.EVENT_LOG, whale_feed.EVENT_FIELDS, {
            "time": self.stamp(), "label": evil, "action": evil, "mint": evil, "amount": "1", "value": "2",
            "currency": evil, "signature": '"onmouseover="x', "wallet": evil})
        page = db.build(now=NOW)
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("onmouseover", page)
        self.assertEqual(page.count("<script>"), 1)

    def test_whale_row_links_to_transaction(self):
        live_feed.append_csv(whale_feed.EVENT_LOG, whale_feed.EVENT_FIELDS, {
            "time": self.stamp(5), "label": "W" * 40, "wallet": "W" * 40, "action": "buy", "mint": JUP,
            "amount": "100", "value": "2500", "currency": "USD", "signature": "5" * 88})
        page = db.build(now=NOW)
        self.assertIn("https://solscan.io/tx/" + "5" * 88, page)
        self.assertIn("2,500.00 USD", page)
        self.assertIn("WWWW...WWWW", page)

    def test_chart_breaks_on_gaps_and_ignores_bad_rows(self):
        self.prices([(300, 50), (295, 51), (290, "nan"), (285, 52), (10, 60), (5, 61)])
        with open(live_feed.PRICE_LOG, "a", encoding="utf-8") as fh:
            fh.write("bad,SOL,5\n")
        page = db.build(now=NOW)
        path = page.split('class="line" d="')[1].split('"')[0]
        self.assertEqual((path.count("M"), path.count("L")), (2, 3))
        self.assertIn("+22.00%", page)

    def test_long_history_keeps_latest_point(self):
        self.prices([(m, 100 + m) for m in range(2000, -1, -1)])
        chart = db.price_chart("SOL", db.read_csv(live_feed.PRICE_LOG))
        self.assertLessEqual(chart.count(";") , db.MAX_POINTS + 1)
        self.assertIn("$100.00", chart)

    @staticmethod
    def pool(price, liquidity, volume, trades, mint=JUP, chain="solana"):
        return {"chainId": chain, "baseToken": {"address": mint}, "priceUsd": price,
                "liquidity": {"usd": liquidity}, "volume": {"h24": volume},
                "txns": {"h1": {"buys": trades, "sells": 0}}}

    def test_display_price_skips_idle_thin_and_foreign_pools(self):
        good = self.pool("0.1943", 404_000, 434_000, 256)
        pools = [self.pool("0.1917", 1_365_000, 900_000, 0),            # الأعمق لكنه خامل
                 self.pool("0.5", 100, 999_000_000, 50),                 # سيولة ضئيلة بحجم وهمي
                 self.pool("9", 1e6, 1e9, 50, mint="OTHER"), self.pool("8", 1e6, 1e9, 50, chain="base"),
                 self.pool("nan", 1e6, 1e9, 50), {"chainId": "solana"},
                 self.pool("0.1931", 152_000, 18_000, 9), good]
        self.assertEqual(db.pick_display_price(pools, JUP), 0.1943)
        self.assertIsNone(db.pick_display_price(pools[:1], JUP))

    def test_display_price_shows_without_touching_decision_data(self):
        self.prices([(10, 1.0), (5, 2.0)])
        for minutes, price in ((10, "0.1900"), (5, "0.1943")):
            with patch.object(tr, "_http_json", return_value={"pairs": [self.pool(price, 1e6, 1e6, 5)]}), \
                 patch.object(live_feed, "now_iso", return_value=self.stamp(minutes)), \
                 contextlib.redirect_stdout(io.StringIO()):
                db.record_display_prices()
        page = db.build(now=NOW)
        self.assertIn("$0.1943", page)
        self.assertIn("$2.00", page)                                      # SOL بلا سعر عرض: يبقى سجله القديم
        self.assertEqual({r["symbol"] for r in db.read_csv(live_feed.PRICE_LOG)}, {"SOL"})
        self.assertFalse(os.path.exists(live_feed.DECISION_LOG))

    def test_server_exposes_only_the_page(self):
        server = db.start_server({"page": "مرحبا"}, port=0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        self.assertEqual(host, "127.0.0.1")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/") as resp:
            self.assertEqual(resp.read().decode(), "مرحبا")
        for path in ("/keys.txt", "/dashboard.py", "/../keys.txt", "/?x"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                opener.open(f"http://127.0.0.1:{port}{path}")
            self.assertEqual(caught.exception.code, 404)
            caught.exception.close()

    def test_loop_forces_paper_mode_and_survives_scan_failure(self):
        rooms = []

        def scan(room):
            rooms.append(room)
            raise RuntimeError("down")
        out = io.StringIO()
        with patch.object(live_feed, "scan_once", side_effect=scan), \
             patch.object(db, "record_display_prices") as display, \
             patch.object(whale_feed, "scan_once") as whales, patch.object(db, "start_server", return_value=None), \
             patch.object(db.time, "sleep", side_effect=KeyboardInterrupt) as sleep, contextlib.redirect_stdout(out):
            self.assertEqual(db.main(["--loop", "5"]), 0)
            self.assertEqual(db.main(["--loop"]), 2)
        self.assertTrue(rooms[0].cfg.paper_mode)
        self.assertIsNone(rooms[0].executor.swapper)
        whales.assert_called_once()
        display.assert_called_once()
        sleep.assert_called_once_with(60)
        self.assertTrue(os.path.exists(db.OUT_FILE))

    def test_does_not_load_signing_modules(self):
        code = ("import sys, dashboard; "
                "print([m for m in ('live_executor', 'solana_signer', 'run_live') if m in sys.modules])")
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
