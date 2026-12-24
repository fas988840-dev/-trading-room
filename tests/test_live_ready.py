import base64
import os
import unittest
from unittest.mock import MagicMock, patch

import live_executor as le
import solana_signer as ss
import trading_room as tr
from test_paper_execution import make_opportunity


class SignerTests(unittest.TestCase):
    def test_rfc8032_vector_1(self):
        seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        self.assertEqual(ss.public_key(seed).hex(),
                         "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        self.assertEqual(ss.sign(seed, b"").hex(),
                         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555f"
                         "b8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")

    def test_base58_roundtrip(self):
        data = b"\x00\x00hello solana"
        self.assertEqual(ss.b58decode(ss.b58encode(data)), data)

    def _tx(self, payer_pub):
        msg = bytes([1, 0, 1]) + bytes([1]) + payer_pub + b"\x00" * 40
        return base64.b64encode(bytes([1]) + b"\0" * 64 + msg).decode()

    def test_signs_only_own_fee_payer(self):
        seed = b"\x07" * 32
        pub = ss.public_key(seed)
        addr = ss.b58encode(pub)
        signed = base64.b64decode(ss.sign_transaction_b64(self._tx(pub), seed, addr))
        self.assertEqual(signed[1:65], ss.sign(seed, signed[65:]))
        with self.assertRaises(ValueError):
            ss.sign_transaction_b64(self._tx(b"\x09" * 32), seed, addr)


class LiveGateTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        seed = b"\x05" * 32
        self.secret = ss.b58encode(seed + ss.public_key(seed))

    def test_blocked_when_paper_mode_or_env_missing(self):
        sw = le.LiveSwapper(self.cfg, self.secret)
        with self.assertRaises(le.LiveTradingBlocked):
            sw.assert_allowed(False)                       # paper_mode=True
        self.cfg.paper_mode = False
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(le.LiveTradingBlocked):
                sw.assert_allowed(False)                   # no env flag

    def test_blocked_by_stop_file_and_size_cap(self):
        self.cfg.paper_mode = False
        sw = le.LiveSwapper(self.cfg, self.secret)
        with patch.dict(os.environ, {"TRADING_ROOM_LIVE": le.LIVE_ENV_VALUE}):
            with self.assertRaises(le.LiveTradingBlocked):
                sw.assert_allowed(True)
            with self.assertRaises(le.LiveTradingBlocked):
                sw.assert_allowed(False, self.cfg.live_max_trade_sol + 0.01)
            sw.assert_allowed(False, 0.01)                 # يمر

    def test_engine_live_open_and_sell_on_close(self):
        self.cfg.paper_mode = False
        portfolio = tr.Portfolio(self.cfg)
        engine = tr.ExecutionEngine(self.cfg, portfolio, tr.Notifier())
        with self.assertRaises(RuntimeError):              # بدون swapper
            engine.open_position(make_opportunity(), 0.01, 1.0)
        swapper = MagicMock()
        swapper.buy.return_value = le.FillResult("SIG", 10_000_000, 555, 10_010_000)
        swapper.sell.return_value = le.FillResult("S2", 555, 0, 9_000_000)
        engine.enable_live(swapper)
        opp = make_opportunity()
        opp.mint = "MINT"
        with patch.object(tr, "emergency_stop_active", return_value=False):
            with self.assertRaises(RuntimeError):
                engine.open_position(opp, 0.01, 2.0)       # رافعة مرفوضة
            pos = engine.open_position(opp, 0.01, 1.0)
        self.assertTrue(pos.live)
        self.assertEqual(pos.token_amount, 555)
        trade = engine.close_position("SOL", 90.0, "test")
        swapper.sell.assert_called_once_with("MINT", 555)
        # الربح/الخسارة من SOL الفعلي: 0.009 - 0.01001
        self.assertAlmostEqual(trade.pnl_sol, 0.009 - 0.01001, places=6)

    def test_failed_live_sell_keeps_position_open(self):
        self.cfg.paper_mode = False
        portfolio = tr.Portfolio(self.cfg)
        engine = tr.ExecutionEngine(self.cfg, portfolio, tr.Notifier())
        swapper = MagicMock()
        swapper.buy.return_value = le.FillResult("SIG", 1, 5)
        swapper.sell.side_effect = RuntimeError("fail")
        engine.enable_live(swapper)
        opp = make_opportunity()
        opp.mint = "MINT"
        with patch.object(tr, "emergency_stop_active", return_value=False):
            engine.open_position(opp, 0.01, 1.0)
        with self.assertRaises(RuntimeError):
            engine.close_position("SOL", 90.0, "test")
        self.assertIn("SOL", portfolio.positions)


if __name__ == "__main__":
    unittest.main()


class LiveGapTests(unittest.TestCase):
    def _engine(self, tmp):
        cfg = tr.TradingConfig()
        cfg.paper_mode = False
        portfolio = tr.Portfolio(cfg)
        engine = tr.ExecutionEngine(cfg, portfolio, tr.Notifier())
        engine.LIVE_STATE_FILE = os.path.join(tmp, "live.json")
        swapper = MagicMock()
        swapper.buy.return_value = le.FillResult("SIG", 1, 77, 0)
        swapper.sell.return_value = le.FillResult("S2", 77, 0, 5_000_000)
        engine.enable_live(swapper)
        return cfg, portfolio, engine, swapper

    def test_size_clamped_to_live_cap(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _p, engine, swapper = self._engine(tmp)
            opp = make_opportunity(); opp.mint = "M"
            with patch.object(tr, "emergency_stop_active", return_value=False):
                pos = engine.open_position(opp, 0.15, 1.0)
            self.assertEqual(pos.margin_sol, cfg.live_max_trade_sol)
            self.assertEqual(swapper.buy.call_args[0][1], cfg.live_max_trade_sol)

    def test_positions_survive_restart_and_clear_on_close(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            _c, _p, engine, _s = self._engine(tmp)
            opp = make_opportunity(); opp.mint = "M"
            with patch.object(tr, "emergency_stop_active", return_value=False):
                engine.open_position(opp, 0.01, 1.0)
            _c2, portfolio2, engine2, _s2 = self._engine(tmp)
            self.assertEqual(engine2.restore_live_state(), 1)
            restored = portfolio2.positions["SOL"]
            self.assertTrue(restored.live)
            self.assertEqual((restored.mint, restored.token_amount), ("M", 77))
            engine2.close_position("SOL", 90.0, "t")
            self.assertEqual(engine2.restore_live_state(), 0)


class ExecutorReconcileTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.paper_mode = False
        seed = b"\x05" * 32
        self.sw = le.LiveSwapper(self.cfg, ss.b58encode(seed + ss.public_key(seed)))
        self.env = patch.dict(os.environ, {"TRADING_ROOM_LIVE": le.LIVE_ENV_VALUE})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_buy_uses_actual_wallet_delta_not_quote(self):
        self.sw.token_balance = MagicMock(side_effect=[100, 1100])
        self.sw.sol_balance = MagicMock(side_effect=[5_000_000_000, 4_989_000_000])
        self.sw._submit = MagicMock(return_value="SIG")
        self.sw._confirm = MagicMock(return_value=True)
        fill = self.sw.buy("M", 0.01, False)
        self.assertEqual(fill.out_amount, 1000)
        self.assertEqual(fill.sol_delta, 11_000_000)

    def test_unresolved_buy_halts_and_raises(self):
        self.sw.token_balance = MagicMock(return_value=0)
        self.sw.sol_balance = MagicMock(return_value=1)
        self.sw._submit = MagicMock(return_value="SIG")
        self.sw._confirm = MagicMock(return_value=False)
        self.sw._wait_balance = MagicMock(return_value=None)
        self.sw._halt = MagicMock()
        with self.assertRaises(RuntimeError):
            self.sw.buy("M", 0.01, False)
        self.sw._halt.assert_called_once()

    def test_timed_out_buy_that_landed_is_tracked(self):
        self.sw.token_balance = MagicMock(side_effect=[0, 500])
        self.sw.sol_balance = MagicMock(side_effect=[2_000_000_000, 1_990_000_000])
        self.sw._submit = MagicMock(return_value="SIG")
        self.sw._confirm = MagicMock(return_value=False)
        self.sw._wait_balance = MagicMock(return_value=500)
        self.assertEqual(self.sw.buy("M", 0.01, False).out_amount, 500)

    def test_sell_leaves_tokens_held_before_the_position(self):
        self.sw.token_balance = MagicMock(return_value=1234)
        self.sw.sol_balance = MagicMock(side_effect=[1_000_000_000, 1_010_000_000])
        self.sw._submit = MagicMock(return_value="SIG")
        self.sw._confirm = MagicMock(return_value=True)
        fill = self.sw.sell("M", 5)
        self.sw._submit.assert_called_once_with("M", le.WSOL_MINT, 5)
        self.assertEqual((fill.in_amount, fill.sol_delta), (5, 10_000_000))

    def test_sell_is_capped_at_actual_balance(self):
        self.sw.token_balance = MagicMock(return_value=3)
        self.sw.sol_balance = MagicMock(side_effect=[0, 1])
        self.sw._submit = MagicMock(return_value="SIG")
        self.sw._confirm = MagicMock(return_value=True)
        self.sw.sell("M", 5)
        self.sw._submit.assert_called_once_with("M", le.WSOL_MINT, 3)

    def test_sell_refuses_unknown_amount_or_empty_wallet(self):
        self.sw._submit = MagicMock()
        for amount, balance in ((0, 1234), (5, 0)):
            self.sw.token_balance = MagicMock(return_value=balance)
            with self.assertRaises(RuntimeError):
                self.sw.sell("M", amount)
        self.sw._submit.assert_not_called()

    def _timed_out_sell(self, balance_after):
        """بيع 5 من رصيد 1234 انتهت مهلة تأكيده، ثم أصبح الرصيد balance_after."""
        self.sw.token_balance = MagicMock(return_value=1234)
        self.sw.sol_balance = MagicMock(side_effect=[0, 7])
        self.sw._submit = MagicMock(return_value="SIG")
        self.sw._confirm = MagicMock(return_value=False)
        self.sw._wait_balance = MagicMock(
            side_effect=lambda mint, done: balance_after if done(balance_after) else None)
        return self.sw.sell("M", 5)

    def test_timed_out_sell_is_detected_despite_remaining_tokens(self):
        self.assertEqual(self._timed_out_sell(1229).sol_delta, 7)

    def test_timed_out_sell_that_did_not_land_keeps_position(self):
        with self.assertRaises(RuntimeError):
            self._timed_out_sell(1234)

    def _sell_after_lost_confirmation(self, balance_on_retry):
        self.sw.token_balance = MagicMock(side_effect=[1234, balance_on_retry])
        self.sw.sol_balance = MagicMock(return_value=0)
        self.sw._submit = MagicMock(return_value="SIG")
        self.sw._confirm = MagicMock(side_effect=[OSError("network"), True])
        with self.assertRaises(OSError):
            self.sw.sell("M", 5)
        self.sw.sell("M", 5)
        return self.sw._submit.call_count

    def test_retry_does_not_sell_twice_if_first_sale_landed(self):
        self.assertEqual(self._sell_after_lost_confirmation(1229), 1)

    def test_retry_sells_again_if_first_sale_did_not_land(self):
        self.assertEqual(self._sell_after_lost_confirmation(1234), 2)

    def test_buying_sol_with_sol_is_blocked(self):
        self.sw._submit = MagicMock()
        with self.assertRaises(le.LiveTradingBlocked):
            self.sw.buy(le.WSOL_MINT, 0.01, False)
        self.sw._submit.assert_not_called()

    def test_default_jupiter_host_is_not_lite(self):
        self.assertNotIn("lite-api", le.JUPITER_BASE)


class LiveSolSkipTests(unittest.TestCase):
    def _decide(self, paper, mint):
        cfg = tr.TradingConfig()
        cfg.paper_mode = paper
        cfg.entry_threshold = 0.0                          # يضمن قرار الدخول
        room = tr.ChiefOrchestrator(cfg, tr.Notifier())
        room.executor.open_position = MagicMock()
        opp = make_opportunity()
        opp.mint = mint
        with patch.object(tr, "emergency_stop_active", return_value=False):
            return room.evaluate(opp).action, room.executor.open_position.called

    def test_live_sol_is_skipped_without_raising(self):
        self.assertEqual(self._decide(False, tr.WSOL_MINT), ("IGNORE", False))

    def test_other_tokens_and_paper_mode_are_unaffected(self):
        self.assertEqual(self._decide(False, "MINT"), ("ENTER", True))
        self.assertEqual(self._decide(True, tr.WSOL_MINT), ("ENTER", True))


class RunLiveTests(unittest.TestCase):
    def test_hidden_input_fails_closed_without_tty(self):
        import getpass, run_live
        def fake(prompt):
            import warnings
            warnings.warn("no echo control", getpass.GetPassWarning)
            return "SECRET"
        with patch.object(getpass, "getpass", fake):
            self.assertEqual(run_live._hidden_input("k: "), "")
