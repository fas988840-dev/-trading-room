"""أسعار شاذة لا تصل إلى الدخول أو مراقبة الوقف أو عرض اللوحة. بلا شبكة."""
import contextlib
import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import dashboard as db
import live_feed
import trading_room as tr

JUP = live_feed.WATCHLIST[1][1]


def pool(price, liquidity, mint=JUP, trades=10):
    return {"chainId": "solana", "baseToken": {"address": mint, "symbol": "X"},
            "priceUsd": str(price), "liquidity": {"usd": liquidity},
            "volume": {"h24": liquidity, "m5": 10},
            "txns": {"h1": {"buys": trades, "sells": 0}}}


class PriceOutlierTests(unittest.TestCase):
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
        with contextlib.redirect_stdout(io.StringIO()):
            self.room = tr.ChiefOrchestrator(cfg, tr.Notifier())
        self.good = [pool(0.1917, 1_358_775), pool(0.1920, 399_210), pool(0.1921, 154_276)]
        self.bad = pool(1885.81, 684_471_202)

    def fetch(self, pairs):
        with patch.object(tr, "_http_json", return_value={"pairs": pairs}), \
             patch.object(tr, "fetch_mint_info", return_value={
                 "mint_revoked": True, "freeze_revoked": True, "decimals": 6, "risky_extensions": []}), \
             patch.object(tr, "fetch_top10_pct", return_value=None), \
             patch.object(tr, "fetch_sell_slippage_pct", return_value=0.1), \
             patch.object(live_feed, "fetch_news", return_value=[]), \
             contextlib.redirect_stdout(io.StringIO()):
            return live_feed.build_opportunity("JUP", JUP, "main")

    def test_all_price_paths_ignore_recorded_outliers(self):
        for bad_price in (1282.23, 1935.49, 974.015, 1885.81, 0.00002):
            with self.subTest(price=bad_price):
                pairs = [pool(bad_price, 684_471_202)] + self.good
                opp = self.fetch(pairs)
                self.assertAlmostEqual(opp.price, 0.1917)
                self.assertEqual(opp.liquidity_usd, 1_358_775)
                self.assertAlmostEqual(live_feed.pick_monitor_price(pairs, JUP), 0.1917)
                self.assertAlmostEqual(db.pick_display_price(pairs, JUP), 0.1917)

    def test_decision_ignores_pool_with_other_base_token(self):
        foreign = pool(1885.81, 684_471_202, mint="OTHER")
        self.assertAlmostEqual(self.fetch([foreign] + self.good[:1]).price, 0.1917)
        self.assertIsNone(self.fetch([foreign]))

    def test_filtered_pool_and_idle_check_use_same_pool(self):
        idle = pool(0.1917, 1_358_775, trades=0)
        self.fetch([self.bad, idle] + self.good[1:])
        self.assertTrue(live_feed.deepest_pool_idle(JUP))

    def test_outlier_does_not_raise_stop_or_close_position(self):
        pos = tr.Position(symbol="JUP", entry=0.19, margin_sol=0.02, leverage=1.0,
                          stop=0.1748, peak=0.19, last_price=0.19, mint=JUP)
        self.room.portfolio.positions["JUP"] = pos
        opp = self.fetch([self.bad] + self.good)
        with patch.object(live_feed, "WATCHLIST", [("JUP", JUP, "main")]), \
             patch.object(live_feed, "build_opportunity", return_value=opp), \
             contextlib.redirect_stdout(io.StringIO()):
            live_feed.scan_once(self.room)
        self.assertIn("JUP", self.room.portfolio.positions)
        self.assertAlmostEqual(pos.peak, 0.1917)
        self.assertAlmostEqual(pos.stop, 0.1748)

        fallback = [self.bad, pool(0.17, 1_358_775), pool(0.171, 399_210), pool(0.169, 154_276)]
        with patch.object(live_feed, "WATCHLIST", [("JUP", JUP, "main")]), \
             patch.object(live_feed, "build_opportunity", return_value=None), \
             patch.object(tr, "_http_json", return_value={"pairs": fallback}), \
             contextlib.redirect_stdout(io.StringIO()):
            live_feed.scan_once(self.room)
        self.assertNotIn("JUP", self.room.portfolio.positions)
        self.assertAlmostEqual(self.room.portfolio.closed[-1].exit_price, 0.17)

    def test_chart_hides_old_spikes_without_deleting_records(self):
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        for symbol in ("JUP", "SOL"):
            values = [0.19, 0.191, 1980.17, 1976.31, 0.192, 0.193, 1885.81]
            rows = [{"when": now + timedelta(minutes=5 * i), "symbol": symbol, "price": str(v)}
                    for i, v in enumerate(values)]
            original = [dict(r) for r in rows]
            chart = db.price_chart(symbol, rows)
            self.assertIn("$0.193", chart)
            self.assertNotIn("$1,885.81", chart)
            self.assertNotIn("$1,980.17", chart)
            self.assertIn("قراءات شاذة عددها 3", chart)
            self.assertEqual(rows, original)

    def test_consistent_market_move_is_not_rejected(self):
        pairs = [pool(0.10, 1_358_775), pool(0.101, 399_210), pool(0.099, 154_276)]
        self.assertAlmostEqual(self.fetch(pairs).price, 0.10)


if __name__ == "__main__":
    unittest.main()
