"""أزرار تجهيز التداول الحقيقي في اللوحة: محلية فقط، لا تشغّل شيئاً، ولا تقبل مفتاحاً."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import dashboard as db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DashboardControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("STOP_FILE", "INTENT_FILE", "OUT_FILE"):
            p = patch.object(db, name, os.path.join(tmp.name, name))
            p.start()
            self.addCleanup(p.stop)
        self.dir = tmp.name

    def serve(self):
        state = {"page": db.build(interactive=True)}
        state["rebuild"] = lambda: db.build(interactive=True)
        server = db.start_server(state, port=0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def post(self, port, path, data=b"", headers=None):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST",
                                     headers=headers or {})
        try:
            with opener.open(req) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code

    def test_page_shows_prepared_not_started_and_rules(self):
        page = db.build(interactive=True)
        self.assertIn("التداول الحقيقي: مجهّز ولم يبدأ", page)
        self.assertIn('action="/control/prepare-start"', page)
        self.assertIn('action="/control/stop"', page)
        self.assertIn("python run_live.py --i-understand --loop 300", page)
        self.assertIn("I_ACCEPT_REAL_LOSSES", page)
        self.assertIn("ولا يبيع المراكز المفتوحة", page)
        self.assertNotIn('type="password"', page)
        self.assertNotIn("<input", page)
        self.assertIn("spot فقط", page)
        self.assertIn("2.0x", page)
        self.assertIn("درجته ثابتة 40", page)
        static = db.build()
        self.assertNotIn("<form", static)

    def test_stop_button_creates_stop_file_only(self):
        port = self.serve()
        self.assertEqual(self.post(port, "/control/stop"), 200)     # بعد التحويل إلى /
        self.assertTrue(os.path.exists(db.STOP_FILE))
        self.assertFalse(os.path.exists(db.INTENT_FILE))

    def test_prepare_start_records_intent_without_starting_or_clearing_stop(self):
        db.create_stop_file()
        port = self.serve()
        with patch.object(subprocess, "Popen") as popen, patch.object(os, "system") as system:
            self.assertEqual(self.post(port, "/control/prepare-start"), 200)
        popen.assert_not_called()
        system.assert_not_called()
        self.assertTrue(os.path.exists(db.INTENT_FILE))
        self.assertTrue(os.path.exists(db.STOP_FILE))             # لا يحذف STOP.txt

    def test_post_body_is_ignored_and_unknown_paths_rejected(self):
        port = self.serve()
        self.assertEqual(self.post(port, "/control/prepare-start", b"secret=SHOULD_NOT_BE_SAVED"), 200)
        with open(db.INTENT_FILE, encoding="utf-8") as fh:
            self.assertNotIn("SHOULD_NOT_BE_SAVED", fh.read())
        self.assertEqual(self.post(port, "/control/start-live"), 404)
        self.assertEqual(self.post(port, "/"), 404)

    def test_foreign_host_or_origin_rejected(self):
        port = self.serve()
        self.assertEqual(self.post(port, "/control/stop", headers={"Host": f"evil.example:{port}"}), 404)
        self.assertEqual(self.post(port, "/control/stop", headers={"Origin": "http://evil.example"}), 404)
        self.assertFalse(os.path.exists(db.STOP_FILE))

    def test_controls_do_not_load_signing_modules(self):
        code = ("import sys, dashboard; dashboard.controls_section(True); dashboard.rules_section(); "
                "print([m for m in ('live_executor', 'solana_signer', 'run_live') if m in sys.modules])")
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
