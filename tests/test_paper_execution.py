import os
import tempfile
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
        self.cfg.trend_rule = False   # الوقف المتحرك يبقى عند إيقاف قاعدة الاتجاه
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
        room = SimpleNamespace(cfg=SimpleNamespace(paper_mode=True), 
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
        room = SimpleNamespace(cfg=SimpleNamespace(paper_mode=True), 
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


class EmergencyStopRegressionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.paper_mode = True
        self.portfolio = tr.Portfolio(self.cfg)
        self.notifier = tr.Notifier()
        self.engine = tr.ExecutionEngine(self.cfg, self.portfolio, self.notifier)

    @patch.object(tr, "emergency_stop_active", return_value=True)
    def test_emergency_stop_rejects_new_paper_position(self, _stop):
        with self.assertRaisesRegex(RuntimeError, "إيقاف طارئ"):
            self.engine.open_position(make_opportunity(), 0.01, 1.0)
        self.assertEqual(self.portfolio.positions, {})
        self.assertEqual(self.portfolio.closed, [])

    @patch.object(tr, "emergency_stop_active", return_value=True)
    def test_orchestrator_ignores_new_opportunity_during_emergency_stop(self, _stop):
        self.cfg.entry_threshold = 0.0   # لولا الإيقاف لكان القرار دخولاً
        room = tr.ChiefOrchestrator(self.cfg, self.notifier)
        decision = room.evaluate(make_opportunity())
        self.assertEqual(decision.action, "IGNORE")
        self.assertIn("إيقاف طارئ", decision.reason)
        self.assertEqual(decision.size_sol, 0.0)
        self.assertEqual(room.portfolio.positions, {})

    def test_existing_paper_position_remains_monitorable_during_stop(self):
        with patch.object(tr, "emergency_stop_active", return_value=False):   # لا يتأثر بوجود STOP.txt على الجهاز
            pos = self.engine.open_position(make_opportunity(), 0.01, 1.0)
        with patch.object(tr, "emergency_stop_active", return_value=True):
            closed = self.engine.on_price("SOL", pos.stop - 0.01)
        self.assertIsNotNone(closed)
        self.assertEqual(closed.symbol, "SOL")
        self.assertNotIn("SOL", self.portfolio.positions)
        self.assertEqual(len(self.portfolio.closed), 1)


if __name__ == "__main__":
    unittest.main()


class TipAccountingTests(unittest.TestCase):
    @patch.object(tr, "emergency_stop_active", return_value=False)
    def test_closed_pnl_includes_tip(self, _stop):
        cfg = tr.TradingConfig()
        portfolio = tr.Portfolio(cfg)
        engine = tr.ExecutionEngine(cfg, portfolio, tr.Notifier())
        start_cash = portfolio.cash_sol
        engine.open_position(make_opportunity(), 0.01, 1.0)
        trade = engine.close_position("SOL", 100.0, "flat")   # سعر الدخول نفسه
        tip_sol = cfg.jito_tip_lamports / 1e9
        self.assertAlmostEqual(trade.pnl_sol, -tip_sol, places=6)
        self.assertAlmostEqual(portfolio.cash_sol, start_cash - tip_sol, places=9)
