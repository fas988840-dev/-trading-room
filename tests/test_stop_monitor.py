"""مركز مفتوح يبقى تحت مراقبة وقف الخسارة عندما تُرفض بيانات أعمق مجمّع. بلا شبكة."""
import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import patch

import live_feed
import trading_room as tr

JUP = live_feed.WATCHLIST[1][1]


def pool(price, liquidity, volume, trades, mint=JUP, chain="solana"):
    return {"chainId": chain, "baseToken": {"address": mint}, "priceUsd": price,
            "liquidity": {"usd": liquidity}, "volume": {"h24": volume},
            "txns": {"h1": {"buys": trades, "sells": 0}}}


class StopMonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("PRICE_LOG", "DECISION_LOG", "CLOSED_LOG", "AGENT_LOG"):
            p = patch.object(live_feed, name, os.path.join(tmp.name, name))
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

    def scan(self, pairs):
        with patch.object(live_feed, "build_opportunity", return_value=None), \
             patch.object(tr, "_http_json", return_value={"pairs": pairs}), \
             contextlib.redirect_stdout(io.StringIO()):
            live_feed.scan_once(self.room)

    def test_pick_skips_idle_thin_and_foreign_pools(self):
        pools = [pool("0.1917", 1_365_000, 900_000, 0),
                 pool("0.5", 100, 999_000_000, 50),
                 pool("9", 1e6, 1e9, 50, mint="OTHER"),
                 pool("8", 1e6, 1e9, 50, chain="base"),
                 pool("0.18", 404_000, 434_000, 256)]
        self.assertEqual(live_feed.pick_monitor_price(pools, JUP), 0.18)
        self.assertIsNone(live_feed.pick_monitor_price(pools[:1], JUP))

    def test_open_position_closes_on_fresh_price_below_stop(self):
        self.open_jup()
        self.scan([pool("0.1917", 1_365_000, 900_000, 0), pool("0.90", 404_000, 434_000, 20)])
        self.assertNotIn("JUP", self.room.portfolio.positions)
        self.assertEqual(len(self.room.portfolio.closed), 1)
        self.assertAlmostEqual(self.room.portfolio.closed[0].exit_price, 0.90)

    def test_open_position_stays_when_fresh_price_above_stop(self):
        self.open_jup()
        self.scan([pool("0.95", 404_000, 434_000, 20)])
        self.assertIn("JUP", self.room.portfolio.positions)
        self.assertAlmostEqual(self.room.portfolio.positions["JUP"].last_price, 0.95)

    def test_no_fresh_price_leaves_position_untouched(self):
        self.open_jup()
        self.scan([pool("0.50", 1_365_000, 900_000, 0)])
        self.assertIn("JUP", self.room.portfolio.positions)
        self.assertAlmostEqual(self.room.portfolio.positions["JUP"].last_price, 1.0)

    def test_missing_data_without_position_does_not_fetch_monitor_price(self):
        with patch.object(live_feed, "build_opportunity", return_value=None), \
             patch.object(tr, "_http_json") as http, \
             contextlib.redirect_stdout(io.StringIO()):
            live_feed.scan_once(self.room)
        http.assert_not_called()
        self.assertEqual(self.room.portfolio.positions, {})


if __name__ == "__main__":
    unittest.main()
