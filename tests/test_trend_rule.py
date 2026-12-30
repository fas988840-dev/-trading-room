"""قاعدة الاتجاه: متوسط 720 ساعة، بلا شبكة."""
import contextlib
import io
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import live_feed
import trading_room as tr


def klines(closes, now, include_open=True):
    """شموع ساعة مكتملة تنتهي قبل now، ثم شمعة حالية غير مكتملة إن طُلب."""
    hour = int(now) // 3600 * 3600
    rows = []
    start = hour - len(closes) * 3600
    for i, close in enumerate(closes):
        open_s = start + i * 3600
        rows.append([open_s * 1000, str(close), str(close), str(close), str(close), "1",
                     (open_s + 3600) * 1000 - 1])
    if include_open:
        rows.append([hour * 1000, "1", "1", "1", "999999", "1", (hour + 3600) * 1000 - 1])
    return rows


def opportunity(symbol="SOL", price=100.0):
    return tr.Opportunity(symbol, "main", price, 1_000_000, 1_000, True, True, [], [], [price] * 10)


class TrendStateTests(unittest.TestCase):
    def setUp(self):
        live_feed._TREND_CACHE.clear()
        self.now = 1_800_000_000

    def state(self, closes, symbol="SOL"):
        with patch.object(tr, "_http_json", return_value=klines(closes, self.now)):
            return live_feed.trend_state(symbol, now=self.now)

    def test_above_when_last_closed_hour_is_above_average(self):
        closes = [100.0] * 719 + [130.0]
        self.assertEqual(self.state(closes), "above")

    def test_below_when_last_closed_hour_is_under_average(self):
        closes = [100.0] * 719 + [80.0]
        self.assertEqual(self.state(closes), "below")

    def test_unfinished_hour_is_ignored(self):
        # الشمعة الحالية سعرها 999999، ولو حُسبت لصار الاتجاه صاعداً.
        closes = [100.0] * 719 + [80.0]
        self.assertEqual(self.state(closes), "below")

    def test_missing_or_short_history_is_unavailable(self):
        self.assertIsNone(self.state([100.0] * 100))
        with patch.object(tr, "_http_json", return_value=None):
            live_feed._TREND_CACHE.clear()
            self.assertIsNone(live_feed.trend_state("SOL", now=self.now))

    def test_window_setting_is_used(self):
        live_feed._TREND_CACHE.clear()
        hour = int(self.now) // 3600
        rows = [[0, 0, 0, 0, str(p), 0, (hour - 10 + i) * 3600000 + 1] for i, p in enumerate([1] * 8 + [9, 5])]
        with patch.object(tr, "_http_json", return_value=rows):
            self.assertEqual(live_feed.trend_state("SOL", now=self.now, window=2), "below")
            self.assertEqual(live_feed.trend_state("SOL", now=self.now, window=10), "above")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(live_feed.trend_state("SOL", now=self.now, window=1000))
        live_feed._TREND_CACHE.clear()

    def test_live_scan_supplies_the_trend(self):
        seen = []
        sol = live_feed.WATCHLIST[0][1]
        opp = tr.Opportunity("X", "main", 1.0, 1e6, 1e3, True, True, [], [], [1.0] * 10)
        with patch.object(tr, "fetch_real_opportunity", return_value=opp), \
             patch.object(live_feed, "trend_state", side_effect=lambda s, **k: "above" if s == "SOL" else None), \
             patch.object(tr.ChiefOrchestrator, "evaluate", side_effect=lambda o, trend_ok=None: seen.append(trend_ok)), \
             contextlib.redirect_stdout(io.StringIO()):
            tr.run_live_scan([sol, "OTHER_MINT"])
        self.assertEqual(seen, [True, None])

    def test_unknown_symbol_is_unavailable(self):
        self.assertIsNone(live_feed.trend_state("MEME", now=self.now))


class TrendDecisionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.paper_mode = True
        self.room = tr.ChiefOrchestrator(self.cfg, tr.Notifier())

    def decide(self, trend_ok):
        with patch.object(tr, "emergency_stop_active", return_value=False), \
             contextlib.redirect_stdout(io.StringIO()):
            return self.room.evaluate(opportunity(), trend_ok=trend_ok)

    def test_uptrend_enters_even_when_weighted_score_is_below_threshold(self):
        decision = self.decide(True)
        self.assertEqual(decision.action, "ENTER")
        self.assertIn("SOL", self.room.portfolio.positions)

    def test_downtrend_does_not_enter(self):
        decision = self.decide(False)
        self.assertEqual(decision.action, "IGNORE")
        self.assertEqual(self.room.portfolio.positions, {})

    def test_missing_trend_does_not_enter(self):
        decision = self.decide(None)
        self.assertEqual(decision.action, "IGNORE")
        self.assertIn("غير متاحة", decision.reason)
        self.assertEqual(self.room.portfolio.positions, {})

    def test_veto_still_blocks_uptrend_entry(self):
        with patch.object(tr, "emergency_stop_active", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()):
            decision = self.room.evaluate(opportunity(), trend_ok=True)
        self.assertEqual(decision.action, "IGNORE")
        self.assertEqual(self.room.portfolio.positions, {})

    def test_reentry_allowed_after_close_under_trend_rule(self):
        self.decide(True)
        pos = self.room.portfolio.positions["SOL"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.room.executor.close_position("SOL", pos.entry, "خروج اتجاه")
        decision = self.decide(True)
        self.assertEqual(decision.action, "ENTER")

    def test_trend_rule_keeps_initial_stop_without_trailing(self):
        self.decide(True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.room.executor.on_price("SOL", 130.0))
        pos = self.room.portfolio.positions["SOL"]
        self.assertFalse(pos.breakeven)
        self.assertAlmostEqual(pos.stop, 100.0 * (1 - self.cfg.initial_stop_pct))


class TrendScanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("PRICE_LOG", "DECISION_LOG", "CLOSED_LOG", "AGENT_LOG"):
            p = patch.object(live_feed, name, os.path.join(tmp.name, name))
            p.start()
            self.addCleanup(p.stop)
        cfg = tr.TradingConfig()
        cfg.paper_mode = True
        self.room = tr.ChiefOrchestrator(cfg, tr.Notifier())

    def scan(self, state):
        with patch.object(live_feed, "WATCHLIST", [("SOL", "mint", "main")]), \
             patch.object(live_feed, "build_opportunity", return_value=opportunity()), \
             patch.object(live_feed, "deepest_pool_idle", return_value=False), \
             patch.object(live_feed, "trend_state", return_value=state), \
             patch.object(tr, "emergency_stop_active", return_value=False), \
             contextlib.redirect_stdout(io.StringIO()):
            live_feed.scan_once(self.room)

    def test_scan_enters_only_in_uptrend(self):
        self.scan("below")
        self.assertEqual(self.room.portfolio.positions, {})
        self.scan("above")
        self.assertIn("SOL", self.room.portfolio.positions)

    def test_scan_exits_open_position_when_trend_turns_down(self):
        self.scan("above")
        self.assertIn("SOL", self.room.portfolio.positions)
        self.scan("below")
        self.assertNotIn("SOL", self.room.portfolio.positions)
        self.assertIn("خروج اتجاه", self.room.portfolio.closed[-1].reason)

    def test_missing_trend_does_not_close_open_position_above_stop(self):
        self.scan("above")
        self.scan(None)
        self.assertIn("SOL", self.room.portfolio.positions)


if __name__ == "__main__":
    unittest.main()
