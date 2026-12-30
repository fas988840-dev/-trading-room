import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import live_executor as le
import live_feed
import live_guard
import run_live
import solana_signer as ss
import trading_room as tr
from test_paper_execution import make_opportunity


def setUpModule():
    """لا تلمس الاختبارات ملفات الحالة الحية الحقيقية."""
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    for target, name, fname in ((tr.ExecutionEngine, "LIVE_STATE_FILE", "live.json"),
                                (le, "PENDING_SELLS_FILE", "pending.json"),
                                (le, "PENDING_BUYS_FILE", "pending_buys.json"),
                                (le, "STOP_FILE", "STOP.txt")):
        p = patch.object(target, name, os.path.join(tmp.name, fname))
        p.start()
        unittest.addModuleCleanup(p.stop)


def _engine(live=True):
    cfg = tr.TradingConfig()
    cfg.paper_mode = not live
    portfolio = tr.Portfolio(cfg)
    engine = tr.ExecutionEngine(cfg, portfolio, tr.Notifier())
    swapper = MagicMock()
    swapper.buy.return_value = le.FillResult("SIG", 1, 77, 10_000_000)
    swapper.sell.return_value = le.FillResult("S2", 77, 0, 9_000_000)
    if live:
        engine.enable_live(swapper)
    return cfg, portfolio, engine, swapper


def _secret():
    seed = b"\x05" * 32
    return ss.b58encode(seed + ss.public_key(seed))


class TrailingStopPersistedTests(unittest.TestCase):
    def test_trailing_stop_and_breakeven_survive_restart(self):
        _c, _p, engine, _s = _engine()
        engine.cfg.trend_rule = False   # الوقف المتحرك يبقى عند إيقاف قاعدة الاتجاه
        opp = make_opportunity("JUP"); opp.mint = "M"
        with patch.object(tr, "emergency_stop_active", return_value=False):
            engine.open_position(opp, 0.01, 1.0)
        self.assertIsNone(engine.on_price("JUP", 120.0))       # +20%: تأمين ووقف متحرك
        moved = engine.portfolio.positions["JUP"]
        self.assertTrue(moved.breakeven)
        self.assertGreater(moved.stop, moved.entry * 0.999)
        _c2, portfolio2, engine2, _s2 = _engine()
        self.assertEqual(engine2.restore_live_state(), 1)
        restored = portfolio2.positions["JUP"]
        self.assertTrue(restored.breakeven)
        self.assertAlmostEqual(restored.stop, moved.stop)
        self.assertAlmostEqual(restored.peak, 120.0)


class CorruptLiveStateTests(unittest.TestCase):
    def test_corrupt_state_file_is_not_treated_as_no_positions(self):
        _c, _p, engine, _s = _engine()
        with open(engine.LIVE_STATE_FILE, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        with self.assertRaises(tr.LiveStateCorrupt):
            engine.restore_live_state()

    def test_unexpected_position_shape_is_corrupt(self):
        _c, _p, engine, _s = _engine()
        with open(engine.LIVE_STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"JUP": {"symbol": "JUP", "unknown_field": 1}}, fh)
        with self.assertRaises(tr.LiveStateCorrupt):
            engine.restore_live_state()

    def test_missing_state_file_means_no_positions(self):
        _c, _p, engine, _s = _engine()
        try:
            os.remove(engine.LIVE_STATE_FILE)
        except FileNotFoundError:
            pass
        self.assertEqual(engine.restore_live_state(), 0)


class PendingSellRestartTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.paper_mode = False
        try:
            os.remove(le.PENDING_SELLS_FILE)
        except FileNotFoundError:
            pass
        env = patch.dict(os.environ, {"TRADING_ROOM_LIVE": le.LIVE_ENV_VALUE})
        env.start()
        self.addCleanup(env.stop)

    def _swapper(self):
        return le.LiveSwapper(self.cfg, _secret())

    def test_pending_sell_survives_restart_and_blocks_second_sale(self):
        sw = self._swapper()
        sw.token_balance = MagicMock(return_value=1234)
        sw.sol_balance = MagicMock(return_value=100)
        sw._submit = MagicMock(return_value="SIG")
        sw._confirm = MagicMock(side_effect=OSError("network"))
        with self.assertRaises(OSError):
            sw.sell("M", 5)
        self.assertTrue(os.path.exists(le.PENDING_SELLS_FILE))

        restarted = self._swapper()                     # عملية جديدة: الذاكرة فارغة، القرص لا
        self.assertIn("M", restarted._pending_sells)
        restarted.token_balance = MagicMock(return_value=1234)
        restarted.sol_balance = MagicMock(return_value=100)
        restarted._submit = MagicMock(return_value="SIG2")
        with patch.object(le, "_rpc", return_value={"value": [None]}), \
             patch.object(le.time, "time", return_value=le.time.time()):
            with self.assertRaises(RuntimeError):
                restarted.sell("M", 5)
        restarted._submit.assert_not_called()

    def test_restart_reports_fill_if_pending_sale_landed_without_reselling(self):
        sw = self._swapper()
        sw.token_balance = MagicMock(return_value=1234)
        sw.sol_balance = MagicMock(return_value=100)
        sw._submit = MagicMock(return_value="SIG")
        sw._confirm = MagicMock(side_effect=OSError("network"))
        with self.assertRaises(OSError):
            sw.sell("M", 5)
        restarted = self._swapper()
        restarted.token_balance = MagicMock(return_value=1229)
        restarted.sol_balance = MagicMock(return_value=900)
        restarted._submit = MagicMock()
        fill = restarted.sell("M", 5)
        self.assertEqual((fill.signature, fill.sol_delta), ("SIG", 800))
        restarted._submit.assert_not_called()
        self.assertFalse(os.path.exists(le.PENDING_SELLS_FILE))

    def test_corrupt_pending_file_blocks_startup(self):
        with open(le.PENDING_SELLS_FILE, "w", encoding="utf-8") as fh:
            fh.write("[]")
        with self.assertRaises(le.PendingSellsCorrupt):
            self._swapper()
        os.remove(le.PENDING_SELLS_FILE)


class SymbolIsolationTests(unittest.TestCase):
    def test_error_on_first_symbol_does_not_skip_stop_check_of_next(self):
        cfg, portfolio, engine, swapper = _engine()
        room = tr.ChiefOrchestrator(cfg, tr.Notifier())
        room.executor = engine
        engine.portfolio = room.portfolio
        opp = make_opportunity("JUP"); opp.mint = "M"
        with patch.object(tr, "emergency_stop_active", return_value=False):
            engine.open_position(opp, 0.01, 1.0)

        def build(symbol, mint, category):
            if symbol == "SOL":
                raise OSError("feed down")
            o = make_opportunity(symbol); o.mint = mint
            o.price = 90.0                              # تحت الوقف الأولي 92
            return o

        watch = [("SOL", "So11111111111111111111111111111111111111112", "main"), ("JUP", "M", "main")]
        with patch.object(live_feed, "WATCHLIST", watch), \
             patch.object(live_feed, "build_opportunity", side_effect=build), \
             patch.object(live_feed, "deepest_pool_idle", return_value=False), \
             patch.object(live_feed, "log_price"), patch.object(live_feed, "log_closed_trade"), \
             contextlib.redirect_stdout(io.StringIO()):
            live_feed.scan_once(room)
        swapper.sell.assert_called_once()
        self.assertNotIn("JUP", room.portfolio.positions)


class RunLiveStartupTests(unittest.TestCase):
    def _run(self, balance, stop_exists, state=None):
        stop = le.STOP_FILE
        for path in (stop, tr.ExecutionEngine.LIVE_STATE_FILE):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        if stop_exists:
            open(stop, "w").close()
        if state is not None:
            with open(tr.ExecutionEngine.LIVE_STATE_FILE, "w", encoding="utf-8") as fh:
                fh.write(state)
        swapper = MagicMock(spec=le.LiveSwapper)
        swapper.address = "A" * 44
        scans = []
        out = io.StringIO()
        with patch.dict(os.environ, {"TRADING_ROOM_LIVE": le.LIVE_ENV_VALUE, "SOLANA_SECRET_KEY": _secret()}), \
             patch.object(le, "LiveSwapper", return_value=swapper), \
             patch.object(run_live, "_balance_sol", return_value=balance), \
             patch.object(live_feed, "scan_once", side_effect=lambda room: scans.append(room)), \
             patch.object(live_guard, "LOCK_FILE", stop + ".lock"), patch.object(live_feed, "use_live_logs"), \
             patch.object(tr, "emergency_stop_active", side_effect=lambda: os.path.exists(stop)), \
             contextlib.redirect_stdout(out):
            code = run_live.main(["--i-understand"])
        return code, scans, out.getvalue(), os.path.exists(stop)

    def test_stop_file_at_startup_still_monitors_open_positions(self):
        code, scans, out, _ = self._run(0.5, stop_exists=True)
        self.assertEqual(code, 0)
        self.assertEqual(len(scans), 1)
        self.assertIn("STOP.txt موجود", out)

    def test_low_balance_is_reported(self):
        _c, _s, out, _ = self._run(0.006804611, stop_exists=False)
        self.assertIn("لن يُفتح دخول جديد", out)

    def test_corrupt_state_creates_stop_and_refuses(self):
        code, scans, _o, stopped = self._run(0.5, stop_exists=False, state="{broken")
        self.assertEqual(code, 2)
        self.assertEqual(scans, [])
        self.assertTrue(stopped)

    def test_cash_sync_uses_wallet_balance_without_subtracting_positions(self):
        cfg, portfolio, engine, _s = _engine()
        room = tr.ChiefOrchestrator(cfg, tr.Notifier())
        pos = tr.Position(symbol="JUP", entry=1, margin_sol=0.02, leverage=1, stop=0.9, peak=1,
                          last_price=1, live=True)
        room.portfolio.positions["JUP"] = pos
        with patch.object(run_live, "_balance_sol", return_value=0.18):
            run_live._sync_cash(room, MagicMock())
        self.assertAlmostEqual(room.portfolio.cash_sol, 0.18)
        self.assertAlmostEqual(room.portfolio.available_sol(), 0.08)


if __name__ == "__main__":
    unittest.main()
