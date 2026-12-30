"""الأسرار لا تُطبع ولا تُرفع، ومسار live_feed للقراءة فقط. كل المفاتيح هنا وهمية."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import live_feed
import trading_room as tr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READ_ONLY_RPC = {"getAccountInfo", "getTokenLargestAccounts", "getTokenSupply"}
READ_ONLY_HOSTS = {"api.dexscreener.com", "api.jup.ag", "rpc.test", "cryptopanic.com",
                   "data-api.binance.vision"}   # شموع الساعة لقاعدة الاتجاه، قراءة فقط


def printed(func, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        func(*args, **kwargs)
    return buf.getvalue()


class SecretOutputTests(unittest.TestCase):
    def test_malformed_telegram_token_is_not_printed(self):
        out = printed(tr.send_telegram, "123456789:FAKE TOKEN", "1", "x")
        self.assertIn("تعذّر الإرسال", out)
        self.assertNotIn("FAKE", out)
        self.assertNotIn("123456789", out)

    def test_malformed_rpc_query_key_is_not_printed(self):
        out = printed(tr._http_json, "https://rpc.test/?api-key=FAKE KEY", {})
        self.assertIn("rpc.test", out)
        self.assertNotIn("FAKE", out)
        self.assertNotIn(" KEY", out)

    def test_rpc_key_in_path_is_not_printed(self):
        with patch.object(tr.urllib.request, "urlopen", side_effect=OSError("down")):
            out = printed(tr._http_json, "https://rpc.test/v2/FAKEPATHKEY", {})
        self.assertIn("down", out)
        self.assertNotIn("FAKEPATHKEY", out)

    def test_malformed_header_key_is_not_printed(self):
        key = "FAKE\nHEADERKEY"
        with patch.dict(os.environ, {"JUPITER_API_KEY": key}):
            out = printed(tr._http_json, "https://127.0.0.1:1/q", headers={"x-api-key": key})
        self.assertIn("Invalid header value", out)
        self.assertNotIn("HEADERKEY", out)

    def test_notifier_redacts_terminal_and_telegram(self):
        env = {"TELEGRAM_BOT_TOKEN": "123456789:FAKETOKEN", "TELEGRAM_CHAT_ID": "1",
               "SOLANA_SECRET_KEY": "FAKESECRETKEY", "SOLANA_RPC_URL": "https://rpc.test/v2/FAKEPATHKEY"}
        with patch.dict(os.environ, env), patch.object(tr, "send_telegram", return_value=True) as tg:
            out = printed(tr.Notifier().send, "خطأ '/?api-key=FAKE KEY' FAKESECRETKEY /v2/FAKEPATHKEY")
        for text in (out, tg.call_args.args[2]):
            self.assertIn("خطأ", text)
            self.assertNotIn("FAKE", text)

    def test_ordinary_messages_are_unchanged(self):
        msg = "[إغلاق] SOL | +1.00% | tx 5VERv8NMvzbJMEkV8xnrLkEaWRtSz9CosKDYjCJjBRnbJLgp8uirBgmQpjKhoR4tjF3ZpRzrFmBV6UjKdiSZkQUW"
        self.assertEqual(tr.redact_secrets(msg), msg)

    def test_scan_does_not_print_configured_keys(self):
        keys = {"HELIUS_API_KEY": "FAKEHELIUS", "CRYPTOPANIC_TOKEN": "FAKENEWS"}
        with patch.object(live_feed, "KEYS", keys), \
             patch.object(live_feed, "log_price"), patch.object(live_feed, "log_decision"), \
             patch.object(tr.time, "sleep"), \
             patch.object(tr, "SOLANA_RPC_URL", "https://rpc.test/?api-key=FAKEHELIUS"), \
             patch.object(tr.urllib.request, "urlopen", side_effect=OSError("down")):
            room = tr.ChiefOrchestrator(tr.TradingConfig(), tr.Notifier())
            out = printed(live_feed.scan_once, room)
        self.assertIn("Helius: مفعّل", out)
        self.assertNotIn("FAKE", out)


@unittest.skipUnless(shutil.which("git") and os.path.exists(os.path.join(ROOT, ".git")), "يتطلب نسخة Git")
class GitHygieneTests(unittest.TestCase):
    SECRET_FILES = ["keys.txt", "keys_backup.txt", ".env", ".env.local", "id.json", "my-keypair.json",
                    "wallet.json", "a.pem", "a.key", "secrets/x", "live_positions.json",
                    "live_positions.json.tmp", "closed_trades_live.csv", "decisions_v2.csv", "price_history.csv",
                    "whales.txt", "whale_state.json", "whale_state.json.tmp", "whale_events.csv",
                    "agent_scores.csv", "dashboard.html", "dashboard_prices.csv",
                    "agent_scores_live.csv", "price_history_live.csv", "decisions_live.csv", "live_runner.lock",
                    "STOP.txt", "STOP.txt.clearing"]

    def test_secret_files_are_ignored(self):
        for name in self.SECRET_FILES:
            with self.subTest(name):
                res = subprocess.run(["git", "check-ignore", "-q", "--no-index", name], cwd=ROOT)
                self.assertEqual(res.returncode, 0)

    def test_no_tracked_file_matches_ignore_rules(self):
        out = subprocess.run(["git", "ls-files", "-ci", "--exclude-standard"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out, "")


class ReadOnlyFeedTests(unittest.TestCase):
    def test_scan_uses_only_read_requests(self):
        requests = []

        def fake_urlopen(req, data=None, timeout=None):
            url = req if isinstance(req, str) else req.full_url
            body = None if isinstance(req, str) else req.data
            requests.append((url, json.loads(body) if body else None))
            host = tr.urllib.parse.urlsplit(url).hostname
            if host == "api.dexscreener.com":
                payload = {"pairs": [{"chainId": "solana", "priceUsd": "100", "liquidity": {"usd": 1e6},
                                      "volume": {"m5": 1000}, "baseToken": {"symbol": "SOL"}}]}
            elif host == "api.jup.ag":
                payload = {"outAmount": "499000000"}
            elif host == "cryptopanic.com":
                payload = {"results": []}
            else:
                payload = {"result": {"value": {"data": {"parsed": {"info": {"decimals": 9}}}}}}
            return io.BytesIO(json.dumps(payload).encode())

        with patch.object(live_feed, "KEYS", {"CRYPTOPANIC_TOKEN": "FAKE"}), \
             patch.object(live_feed, "log_price"), patch.object(live_feed, "log_decision"), \
             patch.object(tr.time, "sleep"), \
             patch.dict(os.environ, {"SOLANA_RPC_URL": "https://rpc.test/"}), \
             patch.object(tr, "SOLANA_RPC_URL", "https://rpc.test/"), \
             patch.object(tr.urllib.request, "urlopen", side_effect=fake_urlopen):
            printed(live_feed.main, [])

        methods = {body["method"] for _, body in requests if body}
        self.assertEqual(methods, READ_ONLY_RPC)
        self.assertEqual({tr.urllib.parse.urlsplit(u).hostname for u, _ in requests}, READ_ONLY_HOSTS)
        for url, body in requests:
            if "api.jup.ag" in url:
                self.assertIn("/quote?", url)
                self.assertIsNone(body)
            if "data-api.binance.vision" in url:
                self.assertIn("/api/v3/klines?", url)
                self.assertIsNone(body)

    def test_feed_does_not_load_signing_modules(self):
        code = ("import sys, live_feed; "
                "print([m for m in ('live_executor', 'solana_signer', 'run_live') if m in sys.modules])")
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "[]")

    def test_direct_run_forces_paper_mode(self):
        with patch.object(live_feed, "scan_once") as scan:
            live_feed.main([])
        self.assertTrue(scan.call_args.args[0].cfg.paper_mode)

    def test_position_message_matches_mode(self):
        for paper, expected, wrong in ((True, "مركز المحاكاة", "الحقيقي"), (False, "المركز الحقيقي", "المحاكاة")):
            cfg = tr.TradingConfig()
            cfg.paper_mode = paper
            room = tr.ChiefOrchestrator(cfg, tr.Notifier())
            room.portfolio.positions["SOL"] = tr.Position("SOL", 100.0, 0.01, 1.0, 92.0, 100.0, 100.0)
            opp = tr.Opportunity("SOL", "main", 100.0, 1e6, 1e3, True, True, [], [], [100.0] * 10)
            with patch.object(live_feed, "WATCHLIST", [("SOL", "M", "main")]), \
                 patch.object(live_feed, "build_opportunity", return_value=opp), \
                 patch.object(live_feed, "log_price"):
                out = printed(live_feed.scan_once, room)
            with self.subTest(paper=paper):
                self.assertIn(expected, out)
                self.assertNotIn(wrong, out)

    def test_malformed_helius_key_is_url_encoded(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in os.listdir(ROOT):
                if name.endswith(".py"):
                    shutil.copy(os.path.join(ROOT, name), tmp)
            with open(os.path.join(tmp, "keys.txt"), "w", encoding="utf-8") as fh:
                fh.write("HELIUS_API_KEY=FAKE KEY\n")
            out = subprocess.run([sys.executable, "-c", "import trading_room, live_feed, os; print(os.environ['SOLANA_RPC_URL'])"],
                                 cwd=tmp, capture_output=True, text=True, check=True).stdout
        self.assertTrue(out.strip().endswith("?api-key=FAKE%20KEY"))


if __name__ == "__main__":
    unittest.main()
