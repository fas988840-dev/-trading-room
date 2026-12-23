import contextlib
import io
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


class HeliusSafetyTests(unittest.TestCase):
    def test_keys_file_is_gitignored(self):
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as fh:
            self.assertIn("keys.txt", fh.read().split())

    def test_live_executor_uses_helius_from_keys_file(self):
        """عملية مستقلة لأن العنوان يُقرأ مرة واحدة عند الاستيراد."""
        with tempfile.TemporaryDirectory() as tmp:
            for name in os.listdir(ROOT):
                if name.endswith(".py"):
                    shutil.copy(os.path.join(ROOT, name), tmp)
            with open(os.path.join(tmp, "keys.txt"), "w", encoding="utf-8") as fh:
                fh.write("HELIUS_API_KEY=DUMMY\n")
            env = {k: v for k, v in os.environ.items() if k != "SOLANA_RPC_URL"}
            out = subprocess.run(
                [sys.executable, "-c", "import run_live, live_executor; print(live_executor.SOLANA_RPC_URL)"],
                cwd=tmp, env=env, capture_output=True, text=True, check=True).stdout
        self.assertIn("mainnet.helius-rpc.com", out)

    def _banner(self, paper):
        cfg = tr.TradingConfig()
        cfg.paper_mode = paper
        room = tr.ChiefOrchestrator(cfg, tr.Notifier())
        buf = io.StringIO()
        with patch.object(live_feed, "WATCHLIST", []), contextlib.redirect_stdout(buf):
            live_feed.scan_once(room)
        return buf.getvalue()

    def test_banner_matches_mode(self):
        self.assertIn("وضع المحاكاة فقط", self._banner(True))
        live = self._banner(False)
        self.assertIn("تداول حقيقي", live)
        self.assertNotIn("وضع المحاكاة", live)

    def test_slippage_quote_uses_current_jupiter_host_and_key(self):
        for env, expected in (({}, None), ({"JUPITER_API_KEY": "K"}, {"x-api-key": "K"})):
            with patch.dict(os.environ, env), \
                 patch.object(tr, "_http_json", return_value={"outAmount": "495000000"}) as http:
                if not env:
                    os.environ.pop("JUPITER_API_KEY", None)
                self.assertAlmostEqual(tr.fetch_sell_slippage_pct("M", 1.0, 6), 1.0)
            self.assertTrue(http.call_args.args[0].startswith("https://api.jup.ag/swap/v1/quote?"))
            self.assertEqual(http.call_args.kwargs["headers"], expected)


if __name__ == "__main__":
    unittest.main()
