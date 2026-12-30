import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import live_executor as le
import solana_signer as ss
import trading_room as tr
from test_paper_execution import make_opportunity


def setUpModule():
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    for target, name, fname in ((tr.ExecutionEngine, "LIVE_STATE_FILE", "live.json"),
                                (le, "PENDING_SELLS_FILE", "pending.json"),
                                (le, "PENDING_BUYS_FILE", "pending_buys.json"),
                                (le, "STOP_FILE", "STOP.txt")):
        p = patch.object(target, name, os.path.join(tmp.name, fname))
        p.start()
        unittest.addModuleCleanup(p.stop)


def _secret():
    seed = b"\x05" * 32
    return ss.b58encode(seed + ss.public_key(seed))


class PendingBuyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.paper_mode = False
        for path in (le.PENDING_BUYS_FILE, le.STOP_FILE, tr.ExecutionEngine.LIVE_STATE_FILE):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        env = patch.dict(os.environ, {"TRADING_ROOM_LIVE": le.LIVE_ENV_VALUE})
        env.start()
        self.addCleanup(env.stop)

    def _swapper(self):
        return le.LiveSwapper(self.cfg, _secret())

    def test_interrupted_buy_is_saved_and_blocks_a_second_buy(self):
        sw = self._swapper()
        sw._buy_meta = {"symbol": "JUP", "entry": 1.0, "stop": 0.92}
        sw.token_balance = MagicMock(return_value=100)
        sw.sol_balance = MagicMock(return_value=1_000_000_000)
        sw._submit = MagicMock(return_value="SIG")
        sw._confirm = MagicMock(side_effect=OSError("network"))
        with self.assertRaises(OSError):
            sw.buy("M", 0.01, False)
        self.assertTrue(os.path.exists(le.PENDING_BUYS_FILE))

        restarted = self._swapper()
        self.assertIn("M", restarted._pending_buys)
        restarted.token_balance = MagicMock(return_value=100)
        restarted.sol_balance = MagicMock(return_value=1_000_000_000)
        restarted._submit = MagicMock(return_value="SIG2")
        with patch.object(le, "_rpc", return_value={"value": [None]}):
            with self.assertRaises(RuntimeError):
                restarted.buy("M", 0.01, False)
        restarted._submit.assert_not_called()

    def test_restart_returns_landed_buy_without_buying_again(self):
        sw = self._swapper()
        sw._buy_meta = {"symbol": "JUP", "entry": 1.0, "stop": 0.92}
        sw.token_balance = MagicMock(return_value=100)
        sw.sol_balance = MagicMock(return_value=1_000_000_000)
        sw._submit = MagicMock(return_value="SIG")
        sw._confirm = MagicMock(side_effect=OSError("network"))
        with self.assertRaises(OSError):
            sw.buy("M", 0.01, False)

        restarted = self._swapper()
        restarted.token_balance = MagicMock(return_value=600)
        restarted.sol_balance = MagicMock(return_value=990_000_000)
        restarted._submit = MagicMock()
        fill = restarted.buy("M", 0.01, False)
        self.assertEqual(fill.out_amount, 500)
        self.assertEqual(fill.sol_delta, 10_000_000)
        restarted._submit.assert_not_called()

    def test_startup_adopts_landed_buy_into_a_monitored_position(self):
        sw = self._swapper()
        sw._buy_meta = {"symbol": "JUP", "entry": 2.0, "stop": 1.84}
        sw.token_balance = MagicMock(return_value=10)
        sw.sol_balance = MagicMock(return_value=2_000_000_000)
        sw._submit = MagicMock(return_value="SIG")
        sw._confirm = MagicMock(side_effect=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            sw.buy("MINT", 0.02, False)

        restarted = self._swapper()
        restarted.token_balance = MagicMock(return_value=80)
        restarted.sol_balance = MagicMock(return_value=1_980_000_000)
        cfg = tr.TradingConfig()
        cfg.paper_mode = False
        engine = tr.ExecutionEngine(cfg, tr.Portfolio(cfg), tr.Notifier())
        engine.enable_live(restarted)
        self.assertEqual(engine.adopt_pending_buys(restarted), 1)
        pos = engine.portfolio.positions["JUP"]
        self.assertTrue(pos.live)
        self.assertEqual(pos.token_amount, 70)
        self.assertAlmostEqual(pos.entry, 2.0)
        self.assertAlmostEqual(pos.stop, 1.84)
        self.assertFalse(os.path.exists(le.PENDING_BUYS_FILE))

        again = tr.ExecutionEngine(cfg, tr.Portfolio(cfg), tr.Notifier())
        self.assertEqual(again.restore_live_state(), 1)
        self.assertEqual(again.portfolio.positions["JUP"].token_amount, 70)

    def test_unresolved_pending_buy_creates_stop_and_does_not_buy(self):
        sw = self._swapper()
        sw._buy_meta = {"symbol": "JUP", "entry": 1.0, "stop": 0.92}
        sw.token_balance = MagicMock(return_value=0)
        sw.sol_balance = MagicMock(return_value=1_000_000_000)
        sw._submit = MagicMock(return_value="SIG")
        sw._confirm = MagicMock(side_effect=OSError("network"))
        with self.assertRaises(OSError):
            sw.buy("M", 0.01, False)

        restarted = self._swapper()
        restarted.token_balance = MagicMock(return_value=0)
        cfg = tr.TradingConfig()
        cfg.paper_mode = False
        engine = tr.ExecutionEngine(cfg, tr.Portfolio(cfg), tr.Notifier())
        with patch.object(le, "_rpc", return_value={"value": [None]}):
            self.assertEqual(engine.adopt_pending_buys(restarted), 0)
        self.assertTrue(os.path.exists(le.STOP_FILE))
        self.assertTrue(os.path.exists(le.PENDING_BUYS_FILE))
        self.assertNotIn("JUP", engine.portfolio.positions)

    def test_failed_buy_before_send_is_not_left_pending(self):
        sw = self._swapper()
        sw.token_balance = MagicMock(return_value=0)
        sw.sol_balance = MagicMock(return_value=1)
        sw._submit = MagicMock(side_effect=RuntimeError("quote failed"))
        with self.assertRaises(RuntimeError):
            sw.buy("M", 0.01, False)
        self.assertFalse(os.path.exists(le.PENDING_BUYS_FILE))

    def test_saved_position_clears_pending_buy(self):
        cfg = tr.TradingConfig()
        cfg.paper_mode = False
        engine = tr.ExecutionEngine(cfg, tr.Portfolio(cfg), tr.Notifier())
        sw = self._swapper()
        sw.token_balance = MagicMock(side_effect=[0, 50])
        sw.sol_balance = MagicMock(side_effect=[2_000_000_000, 1_980_000_000])
        sw._submit = MagicMock(return_value="SIG")
        sw._confirm = MagicMock(return_value=True)
        engine.enable_live(sw)
        opp = make_opportunity("JUP")
        opp.mint = "MINT"
        with patch.object(tr, "emergency_stop_active", return_value=False):
            engine.open_position(opp, 0.01, 1.0)
        self.assertIn("JUP", engine.portfolio.positions)
        self.assertFalse(os.path.exists(le.PENDING_BUYS_FILE))

    def test_corrupt_pending_buy_file_blocks_startup(self):
        with open(le.PENDING_BUYS_FILE, "w", encoding="utf-8") as fh:
            fh.write("[]")
        with self.assertRaises(le.PendingBuysCorrupt):
            self._swapper()
        os.remove(le.PENDING_BUYS_FILE)


if __name__ == "__main__":
    unittest.main()
