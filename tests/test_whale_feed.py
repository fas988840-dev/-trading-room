"""مراقبة الحيتان: التصنيف، الاستئناف، والعزل عن التداول. كل البيانات مصطنعة وبلا شبكة."""
import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import trading_room as tr
import whale_feed as wf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
W = "W" * 40
OTHER = "Q" * 40
JUP = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
MEME = "M" * 40


def tx(sol=0.0, tokens=None, fee=5000, payer=True, err=None):
    """معاملة jsonParsed: tokens = {mint: (قبل، بعد)} بست خانات عشرية."""
    def rows(i):
        return [{"owner": W, "mint": m, "uiTokenAmount": {"amount": str(int(v[i] * 10**6)), "decimals": 6}}
                for m, v in (tokens or {}).items() if v[i]]
    pre = 10**12
    mine = (pre, pre + round(sol * 1e9) - (fee if payer else 0))
    pairs = [mine, (5, 5)] if payer else [(5, 5), mine]
    keys = [W, OTHER] if payer else [OTHER, W]
    return {"transaction": {"message": {"accountKeys": [{"pubkey": k} for k in keys]}},
            "meta": {"err": err, "fee": fee, "preBalances": [p[0] for p in pairs],
                     "postBalances": [p[1] for p in pairs],
                     "preTokenBalances": rows(0), "postTokenBalances": rows(1)}}


class ClassifyTests(unittest.TestCase):
    def check(self, t, action, value=None, currency="", mint=JUP):
        e = wf.classify(t, W)
        self.assertEqual((e["action"], e["currency"], e["mint"]), (action, currency, mint))
        if value is None:
            self.assertIsNone(e["value"])
        else:
            self.assertAlmostEqual(e["value"], value, places=6)

    def test_trades(self):
        self.check(tx(-50, {JUP: (0, 100)}), "buy", 50, "SOL")
        self.check(tx(50, {JUP: (100, 0)}), "sell", 50, "SOL")
        self.check(tx(-50, {JUP: (0, 100)}, payer=False), "buy", 50, "SOL")
        self.check(tx(0, {JUP: (0, 100), wf.WSOL: (50, 0)}), "buy", 50, "SOL")
        self.check(tx(-0.002, {JUP: (0, 100), tr.USDC_MINT: (5000, 0)}), "buy", 5000, "USD")
        self.check(tx(20, {tr.USDC_MINT: (2000, 0)}), "buy", 2000, "USD", wf.WSOL)

    def test_non_trades_are_not_called_buy_or_sell(self):
        self.check(tx(0, {JUP: (0, 100)}), "transfer_in")
        self.check(tx(-0.002, {JUP: (100, 0)}), "transfer_out")
        self.check(tx(0, {JUP: (0, 100), MEME: (7, 0)}), "swap")
        self.check(tx(-50, {JUP: (100, 0)}), "other")                       # إضافة سيولة
        self.check(tx(-5, {JUP: (0, 100), tr.USDC_MINT: (0, 9)}), "other")

    def test_ignored(self):
        self.assertIsNone(wf.classify(tx(-50, {JUP: (0, 100)}, err={"x": 1}), W))
        self.assertIsNone(wf.classify(tx(-50), W))                          # تحويل SOL فقط
        self.assertIsNone(wf.classify(tx(0, {JUP: (5, 5)}), W))
        self.assertIsNone(wf.classify(None, W))

    def test_thresholds(self):
        def notable(**kw):
            return wf.is_notable({"mint": MEME, "value": None, "currency": "", **kw}, {JUP})
        self.assertTrue(notable(value=wf.MIN_SOL, currency="SOL"))
        self.assertFalse(notable(value=wf.MIN_SOL - 1, currency="SOL"))
        self.assertFalse(notable(value=wf.MIN_USD - 1, currency="USD"))
        self.assertFalse(notable())
        self.assertTrue(notable(mint=JUP))


class MonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, file in (("WHALES_FILE", "whales.txt"), ("STATE_FILE", "s.json"), ("EVENT_LOG", "e.csv")):
            p = patch.object(wf, name, os.path.join(tmp.name, file))
            p.start()
            self.addCleanup(p.stop)
        env = patch.dict(os.environ, {"SOLANA_RPC_URL": "https://rpc.test/"})
        env.start()
        self.addCleanup(env.stop)
        self.notifier = MagicMock()
        p = patch.object(wf, "check_token")        # له اختبارات مستقلة أدناه
        p.start()
        self.addCleanup(p.stop)

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def scan(self, responses):
        self.calls = []

        def fake(method, params):
            self.calls.append((method, params))
            r = responses.get(method)
            return r(params) if callable(r) else r
        buf = io.StringIO()
        with patch.object(tr, "_rpc", side_effect=fake), contextlib.redirect_stdout(buf):
            wf.scan_once(self.notifier)
        return buf.getvalue()

    def test_wallet_flow_resumes_and_alerts_only_on_new(self):
        self.write(wf.WHALES_FILE, f"# تعليق\n{W} حوت أول\n")
        buy = tx(-50, {JUP: (0, 100)})
        out = self.scan({"getSignaturesForAddress": [{"signature": "S1", "err": None, "blockTime": 1}],
                         "getTransaction": buy})
        self.assertIn("حوت أول | شراء 100.0000 JUP مقابل 50.00 SOL", out)
        self.notifier.send.assert_not_called()                              # أول فحص بلا Telegram
        self.scan({"getSignaturesForAddress": [{"signature": "S3", "err": None}, {"signature": "S2", "err": None}],
                   "getTransaction": lambda p: buy if p[0] == "S2" else None})
        self.assertEqual(self.calls[0][1][1]["until"], "S1")
        self.assertEqual(self.notifier.send.call_count, 1)
        self.assertEqual(wf.load_state()["wallets"][W], "S2")               # S3 فشلت: يُعاد لاحقاً
        with open(wf.EVENT_LOG, encoding="utf-8") as fh:
            self.assertEqual(len(fh.readlines()), 3)

    def test_transaction_failing_twice_is_skipped_with_notice(self):
        self.write(wf.WHALES_FILE, W)
        responses = {"getSignaturesForAddress": [{"signature": "BAD", "err": None}]}
        self.assertIn("يُعاد جلبها", self.scan(responses))
        self.assertNotIn(W, wf.load_state()["wallets"])
        self.assertIn("BAD", self.scan(responses))
        self.assertEqual(wf.load_state()["wallets"][W], "BAD")

    def test_version_1_transactions_are_requested(self):
        self.write(wf.WHALES_FILE, W)
        self.scan({"getSignaturesForAddress": [{"signature": "S1", "err": None}], "getTransaction": tx()})
        params = next(p for m, p in self.calls if m == "getTransaction")
        self.assertEqual(params[1]["maxSupportedTransactionVersion"], 1)

    def test_holders_skipped_without_private_rpc(self):
        os.environ.pop("SOLANA_RPC_URL")
        self.assertIn("يلزم HELIUS_API_KEY", self.scan({}))
        self.assertEqual(self.calls, [])

    def test_rpc_failure_keeps_position(self):
        self.write(wf.WHALES_FILE, W)
        wf.save_state({"wallets": {W: "S1"}, "holders": {}})
        self.assertIn("تعذر جلب المعاملات", self.scan({}))
        self.assertEqual(wf.load_state()["wallets"][W], "S1")

    def test_malformed_transaction_does_not_stop_monitoring(self):
        self.write(wf.WHALES_FILE, W)
        out = self.scan({"getSignaturesForAddress": [{"signature": "S1", "err": None}],
                         "getTransaction": {"meta": {"err": None}}})
        self.assertIn("صيغة معاملة غير متوقعة", out)
        self.assertEqual(wf.load_state()["wallets"][W], "S1")

    def test_holder_changes_are_labelled_as_indicator(self):
        def data(a, b):
            return {"getTokenSupply": {"value": {"amount": "1000"}},
                    "getTokenLargestAccounts": {"value": [{"address": W, "amount": a}, {"address": b, "amount": "10"}]}}
        self.assertIn("أول فحص", self.scan(data("100", OTHER)))
        out = self.scan(data("150", "Z" * 40))
        self.assertIn("+5.00%", out)
        self.assertIn("مؤشر فقط", out)
        self.assertIn("دخل القائمة 1 وخرج منها 1", out)
        self.assertNotIn(wf.WSOL, [c[1][0] for c in self.calls])

    def test_pasted_secret_key_is_rejected_and_not_printed(self):
        secret = "5" * 87
        self.write(wf.WHALES_FILE, secret + "\n")
        out = self.scan({})
        self.assertIn("السطر 1", out)
        self.assertNotIn("5555", out)
        self.assertNotIn("getSignaturesForAddress", [c[0] for c in self.calls])

    def test_corrupt_state_starts_fresh(self):
        for text in ("{bad", "[]", '{"wallets": 3}'):
            self.write(wf.STATE_FILE, text)
            self.assertEqual(wf.load_state(), {"wallets": {}, "holders": {}, "failed": {}, "tokens": {},
                                              "followed": {}, "unfollowed": {}})


class DiscoveryTests(unittest.TestCase):
    def run_check(self, signatures, get_tx, last=None, known=None):
        state = {"tokens": {JUP: last} if last else {}}
        self.notifier = MagicMock()
        self.calls = []

        def fake(method, params):
            self.calls.append((method, params))
            return signatures if method == "getSignaturesForAddress" else get_tx(params[0])
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, patch.object(wf, "EVENT_LOG", os.path.join(tmp, "e.csv")), \
             patch.object(tr, "_rpc", side_effect=fake), contextlib.redirect_stdout(buf):
            wf.check_token("JUP", JUP, state, known or {}, self.notifier)
        return buf.getvalue(), state

    @staticmethod
    def signed(t, *signers):
        for k in t["transaction"]["message"]["accountKeys"]:
            k["signer"] = k["pubkey"] in signers
        return t

    def test_finds_trader_behind_fee_payer(self):
        t = self.signed(tx(-50, {JUP: (0, 100)}, payer=False), W, OTHER)
        wallet, event = wf.find_trade(t, JUP)
        self.assertEqual((wallet, event["action"], event["value"]), (W, "buy", 50))
        self.assertIsNone(wf.find_trade(t, MEME))
        self.assertIsNone(wf.find_trade(self.signed(t, OTHER), JUP))

    def test_reports_only_large_trades_and_alerts_only_on_new(self):
        txs = {"BIG": self.signed(tx(50, {JUP: (100, 0)}), W), "SMALL": self.signed(tx(-1, {JUP: (0, 2)}), W),
               "MOVE": self.signed(tx(0, {JUP: (0, 9999)}), W)}
        sigs = [{"signature": s, "err": None} for s in txs] + [{"signature": "BAD", "err": {"x": 1}}]
        out, state = self.run_check(sigs, txs.get)
        self.assertIn("بيع 100.0000 JUP مقابل 50.00 SOL", out)
        self.assertIn("صفقات كبيرة: 1 | قُرئت 3 معاملة من 3", out)
        self.notifier.send.assert_not_called()
        self.assertEqual(state["tokens"][JUP], "BIG")
        self.run_check(sigs, txs.get, last="OLD")
        self.assertEqual(self.calls[0][1][1]["until"], "OLD")
        self.notifier.send.assert_called_once()
        self.run_check(sigs, txs.get, last="OLD", known={W: "x"})
        self.notifier.send.assert_not_called()

    def test_gap_and_fetch_failures_are_disclosed(self):
        sigs = [{"signature": str(i), "err": None} for i in range(wf.MAX_TX_PER_TOKEN + 5)]
        out, _ = self.run_check(sigs, lambda s: None, last="OLD")
        self.assertIn(f"قُرئت 0 معاملة من {len(sigs)}", out)
        self.assertIn("لم تُقرأ كل المعاملات", out)

    def test_failed_listing_keeps_position(self):
        out, state = self.run_check(None, None, last="OLD")
        self.assertIn("تعذر", out)
        self.assertEqual(state["tokens"][JUP], "OLD")

    def test_scan_discovers_without_whales_file_and_skips_sol(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wf, "check_token") as token, \
             patch.object(wf, "check_holders"), patch.object(wf, "WHALES_FILE", os.path.join(tmp, "w")), \
             patch.object(wf, "STATE_FILE", os.path.join(tmp, "s")), contextlib.redirect_stdout(io.StringIO()):
            wf.scan_once(MagicMock())
        self.assertEqual([c.args[1] for c in token.call_args_list], [JUP])


class IsolationTests(unittest.TestCase):
    def test_write_methods_are_refused(self):
        with patch.object(tr, "_rpc") as inner:
            for method in ("sendTransaction", "simulateTransaction", "requestAirdrop"):
                with self.assertRaises(ValueError):
                    wf.rpc(method, [])
        inner.assert_not_called()
        self.assertTrue(all(m.startswith("get") for m in wf.READ_ONLY_METHODS))

    def test_no_trading_module_uses_whale_feed(self):
        for name in os.listdir(ROOT):
            if name.endswith(".py") and name not in ("whale_feed.py", "dashboard.py"):   # أدوات عرض فقط
                with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                    self.assertIsNone(re.search(r"^\s*(import|from)\s+(whale_feed|dashboard)", fh.read(), re.M), name)

    def test_does_not_load_signing_modules(self):
        code = ("import sys, whale_feed; "
                "print([m for m in ('live_executor', 'solana_signer', 'run_live') if m in sys.modules])")
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "[]")

    def test_bad_arguments(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(wf.main(["--loop"]), 2)
            self.assertEqual(wf.main(["--loop", "x"]), 2)


if __name__ == "__main__":
    unittest.main()
