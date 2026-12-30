"""مركز مفتوح: سعر أعمق مجمّع لا يصل إلى فحص الوقف إذا كان المجمّع بلا صفقات خلال الساعة، حتى لو بلّغ عن m5. بلا شبكة."""
import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import patch

import live_feed
import trading_room as tr

JUP = live_feed.WATCHLIST[1][1]


def pool(price, liquidity, trades, mint=JUP, m5=None, h1=True):
    data = {"chainId": "solana", "baseToken": {"address": mint}, "priceUsd": price,
            "liquidity": {"usd": liquidity}, "volume": {"h24": liquidity, **({} if m5 is None else {"m5": m5})}}
    if h1:
        data["txns"] = {"h1": {"buys": trades, "sells": 0}}
    return data


class IdleDeepestStopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("PRICE_LOG", "DECISION_LOG", "CLOSED_LOG", "AGENT_LOG"):
            p = patch.object(live_feed, name, os.path.join(tmp.name, name))
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict(tr.LAST_DEX_PAIRS, {}, clear=True)
        p.start()
        self.addCleanup(p.stop)
        cfg = tr.TradingConfig()
        cfg.paper_mode = True
        trend = patch.object(live_feed, "trend_state", return_value="above")
        trend.start()
        self.addCleanup(trend.stop)
        self.room = tr.ChiefOrchestrator(cfg, tr.Notifier())

    def open_jup(self, entry=1.0, stop=0.92):
        self.room.portfolio.positions["JUP"] = tr.Position(
            symbol="JUP", entry=entry, margin_sol=0.02, leverage=1.0,
            stop=stop, peak=entry, last_price=entry, mint=JUP)

    def scan(self, decision_price, decision_pairs, monitor_pairs):
        opp = tr.Opportunity("JUP", "main", decision_price, 1e6, 0.0, True, True, [], [], [decision_price] * 10)
        tr.LAST_DEX_PAIRS[JUP] = decision_pairs

        def http(url, *args, **kwargs):
            self.monitor_calls += 1
            return {"pairs": monitor_pairs}
        self.monitor_calls = 0
        with patch.object(live_feed, "WATCHLIST", [("JUP", JUP, "main")]), \
             patch.object(live_feed, "build_opportunity", return_value=opp), \
             patch.object(tr, "_http_json", side_effect=http), \
             patch.object(tr, "emergency_stop_active", return_value=False), \
             contextlib.redirect_stdout(io.StringIO()):
            live_feed.scan_once(self.room)

    def test_idle_deepest_with_m5_uses_fresh_price_and_closes(self):
        self.open_jup()
        idle = pool("0.99", 1_365_000, 0, m5=0)          # خامل لكنه يبلّغ m5 = 0، وسعره فوق الوقف
        self.scan(0.99, [idle, pool("0.90", 404_000, 20, m5=5)], [idle, pool("0.90", 404_000, 20)])
        self.assertNotIn("JUP", self.room.portfolio.positions)
        self.assertAlmostEqual(self.room.portfolio.closed[0].exit_price, 0.90)

    def test_idle_deepest_stale_low_price_does_not_close_when_fresh_above_stop(self):
        self.open_jup()
        idle = pool("0.50", 1_365_000, 0, m5=0)
        self.scan(0.50, [idle], [idle, pool("0.95", 404_000, 20)])
        self.assertIn("JUP", self.room.portfolio.positions)
        self.assertAlmostEqual(self.room.portfolio.positions["JUP"].last_price, 0.95)

    def test_idle_deepest_without_fresh_price_leaves_position_unchanged(self):
        self.open_jup()
        idle = pool("0.50", 1_365_000, 0, m5=0)
        self.scan(0.50, [idle], [idle])
        self.assertIn("JUP", self.room.portfolio.positions)
        self.assertAlmostEqual(self.room.portfolio.positions["JUP"].last_price, 1.0)

    def test_active_deepest_price_still_used(self):
        self.open_jup()
        self.scan(0.90, [pool("0.90", 1_365_000, 30, m5=5)], [])
        self.assertNotIn("JUP", self.room.portfolio.positions)
        self.assertAlmostEqual(self.room.portfolio.closed[0].exit_price, 0.90)
        self.assertEqual(self.monitor_calls, 0)

    def test_incomplete_counts_are_not_proof_of_idleness(self):
        for hour, expected in (({"buys": 0, "sells": 0}, True), ({"buys": 0}, None), ({}, None),
                               ({"buys": "x", "sells": 0}, None), ({"buys": 3}, False), ({"buys": 0, "sells": 2}, False)):
            pair = pool("1", 1e6, 0)
            pair["txns"] = {"h1": hour}
            tr.LAST_DEX_PAIRS[JUP] = [pair]
            self.assertIs(live_feed.deepest_pool_idle(JUP), expected, hour)

    def test_no_trend_exit_at_a_stale_price(self):
        self.open_jup()
        idle = [pool("0.95", 1e6, 0, m5=5)]
        with patch.object(live_feed, "trend_state", return_value="below"):
            self.scan(0.95, idle, idle)
            self.assertIn("JUP", self.room.portfolio.positions)
            self.scan(0.95, idle, idle + [pool("0.97", 4e5, 9)])
        self.assertEqual([t.exit_price for t in self.room.portfolio.closed], [0.97])

    def test_unknown_activity_keeps_previous_behavior(self):
        self.open_jup()
        self.scan(0.95, [pool("0.95", 1_365_000, 0, m5=5, h1=False)], [])
        self.assertAlmostEqual(self.room.portfolio.positions["JUP"].last_price, 0.95)

    def test_no_position_idle_deepest_does_not_fetch_monitor_and_entry_unchanged(self):
        idle = pool("0.99", 1_365_000, 0, m5=0)
        with patch.object(self.room, "evaluate", wraps=self.room.evaluate) as evaluate:
            self.scan(0.99, [idle], [])
        evaluate.assert_called_once()
        self.assertEqual(self.monitor_calls, 0)

    def test_fetch_real_opportunity_records_pairs(self):
        pairs = [pool("0.19", 1_365_000, 0)]
        with patch.object(tr, "_http_json", return_value={"pairs": pairs}), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(tr.fetch_real_opportunity(JUP))      # m5 مفقود: مرفوض كما كان
        self.assertEqual(tr.LAST_DEX_PAIRS[JUP], pairs)
        self.assertTrue(live_feed.deepest_pool_idle(JUP))


if __name__ == "__main__":
    unittest.main()
