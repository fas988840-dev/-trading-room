import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import live_feed
import trading_room as tr


def make_opportunity(symbol="SOL"):
    return tr.Opportunity(
        symbol=symbol,
        category="main",
        price=100.0,
        liquidity_usd=100000.0,
        volume_5m_usd=1000.0,
        mint_revoked=True,
        freeze_revoked=True,
        whale_events=[],
        news=[],
        price_history=[100.0] * 10,
    )


class GeckoTerminalOhlcvTests(unittest.TestCase):
    @patch.object(tr, "_http_json")
    def test_valid_recent_candles_return_ordered_close_history(self, http_json):
        now = time.time()
        http_json.return_value = {
            "data": {"attributes": {"ohlcv_list": [
                [now - 600, 10, 11, 9, 10.5, 1200],
                [now - 300, 10.5, 12, 10, 11.5, 1500],
                [now, 11.5, 12, 11, 11.8, 900],
            ]}}
        }
        # Endpoint needs at least ten bars; pad with valid 5-minute rows.
        http_json.return_value["data"]["attributes"]["ohlcv_list"] = [
            [now - (i * 300), 10, 11, 9, 10 + (11 - i) / 100, 100] for i in range(12)
        ]
        closes = tr.fetch_pool_ohlcv("pool-address")
        self.assertEqual(len(closes), 12)
        self.assertLess(closes[0], closes[-1])
        self.assertIn("/ohlcv/minute?", http_json.call_args.args[0])

    @patch.object(tr, "_http_json")
    def test_stale_or_malformed_candles_fail_closed(self, http_json):
        now = time.time()
        http_json.return_value = {
            "data": {"attributes": {"ohlcv_list": [
                [now - 3600 - i * 300, 10, 11, 9, 10, 100] for i in range(12)
            ]}}
        }
        self.assertIsNone(tr.fetch_pool_ohlcv("pool-address"))
        http_json.return_value = {
            "data": {"attributes": {"ohlcv_list": [
                [now, 10, 9, 11, 10, 100] for _ in range(12)
            ]}}
        }
        self.assertIsNone(tr.fetch_pool_ohlcv("pool-address"))

    @patch.object(tr, "_http_json", return_value=None)
    def test_provider_failure_returns_none(self, _http_json):
        self.assertIsNone(tr.fetch_pool_ohlcv("pool-address"))


class PaperExecutionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.paper_mode = True
        self.portfolio = tr.Portfolio(self.cfg)
        self.notifier = tr.Notifier()
        self.engine = tr.ExecutionEngine(self.cfg, self.portfolio, self.notifier)

    @patch.object(tr, "emergency_stop_active", return_value=False)
    def test_price_below_initial_stop_closes_paper_position(self, _stop):
        opp = make_opportunity()
        self.engine.open_position(opp, 0.01, 1.0)

        closed = self.engine.on_price("SOL", 91.0)

        self.assertIsNotNone(closed)
        self.assertEqual(closed.symbol, "SOL")
        self.assertEqual(closed.reason, "وقف خسارة أولي")
        self.assertNotIn("SOL", self.portfolio.positions)
        self.assertEqual(len(self.portfolio.closed), 1)

    @patch.object(tr, "emergency_stop_active", return_value=False)
    def test_breakeven_trailing_stop_never_moves_down(self, _stop):
        opp = make_opportunity()
        pos = self.engine.open_position(opp, 0.01, 1.0)

        self.engine.on_price("SOL", 120.0)
        protected_stop = pos.stop
        self.engine.on_price("SOL", 110.0)

        self.assertTrue(pos.breakeven)
        self.assertGreaterEqual(pos.stop, protected_stop)
        self.assertGreaterEqual(pos.stop, pos.entry)

    def test_live_execution_is_rejected(self):
        self.cfg.paper_mode = False
        with self.assertRaises(RuntimeError):
            self.engine.open_position(make_opportunity(), 0.01, 1.0)

    def test_invalid_price_ticks_are_ignored_without_mutating_position(self):
        pos = self.engine.open_position(make_opportunity(), 0.01, 1.0)
        original_stop = pos.stop
        for bad_price in (0, -1, float("nan"), float("inf"), None, "bad"):
            self.assertIsNone(self.engine.on_price("SOL", bad_price))
        self.assertIn("SOL", self.portfolio.positions)
        self.assertEqual(pos.last_price, 100.0)
        self.assertEqual(pos.stop, original_stop)
        self.assertEqual(self.portfolio.closed, [])

    def test_price_for_unknown_position_is_ignored(self):
        self.assertIsNone(self.engine.on_price("UNKNOWN", 100.0))
        self.assertEqual(self.portfolio.closed, [])


class LiveFeedMonitoringTests(unittest.TestCase):
    @patch.object(live_feed, "build_opportunity")
    @patch.object(live_feed, "log_price")
    @patch.object(live_feed, "log_closed_trade")
    def test_close_cycle_does_not_reenter(self, log_closed, _log_price, build):
        build.return_value = make_opportunity()
        closed = tr.ClosedTrade("SOL", 100.0, 90.0, -10.0, -0.001, 1.0, "stop")
        room = SimpleNamespace(
            executor=SimpleNamespace(on_price=lambda _s, _p: closed),
            portfolio=SimpleNamespace(positions={}),
            evaluate=unittest.mock.Mock(),
        )

        # Isolate this test to one watched asset; the production watchlist has multiple assets.
        with patch.object(live_feed, "WATCHLIST", [("SOL", "test-mint", "main")]):
            live_feed.scan_once(room)

        log_closed.assert_called_once_with(closed)
        room.evaluate.assert_not_called()

    @patch.object(live_feed, "build_opportunity")
    @patch.object(live_feed, "log_price")
    def test_existing_position_is_monitored_without_second_evaluation(self, _log_price, build):
        build.return_value = make_opportunity()
        position = SimpleNamespace(entry=100.0, last_price=101.0, stop=92.0)
        room = SimpleNamespace(
            executor=SimpleNamespace(on_price=lambda _s, _p: None),
            portfolio=SimpleNamespace(positions={"SOL": position}),
            evaluate=unittest.mock.Mock(),
        )

        # Isolate this test to one watched asset; the production watchlist has multiple assets.
        with patch.object(live_feed, "WATCHLIST", [("SOL", "test-mint", "main")]):
            live_feed.scan_once(room)

        room.evaluate.assert_not_called()

    def test_closed_trade_csv_contains_expected_columns(self):
        trade = tr.ClosedTrade("SOL", 100.0, 95.0, -5.0, -0.0005, 1.0, "stop")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "closed.csv")
            with patch.object(live_feed, "CLOSED_LOG", path):
                live_feed.log_closed_trade(trade)

            with open(path, encoding="utf-8") as handle:
                contents = handle.read()

        self.assertIn("symbol", contents.splitlines()[0])
        self.assertIn("exit_price", contents.splitlines()[0])
        self.assertIn("SOL", contents)
        self.assertIn("95.0", contents)


if __name__ == "__main__":
    unittest.main()
