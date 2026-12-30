"""أزرار تشغيل وإلغاء التداول الحقيقي في اللوحة: محلية فقط، ولا تقبل مفتاحاً، ولا تشغّل شيئاً بلا مفتاح في البيئة."""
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
import live_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE_SECRET = "FAKE_TEST_SECRET_NOT_A_KEY"


class FakeProc:
    def __init__(self, pid=424242, returncode=None):
        self.pid = pid
        self.returncode = returncode

    def poll(self):
        return self.returncode


class DashboardControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("STOP_FILE", "INTENT_FILE", "OUT_FILE", "LIVE_PID_FILE", "LIVE_LOG_FILE", "LIVE_NOTICE_FILE"):
            p = patch.object(db, name, os.path.join(tmp.name, name))
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(live_guard, "LOCK_FILE", os.path.join(tmp.name, "lock"))
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(db, "_LIVE_PROC", None)
        p.start()
        self.addCleanup(p.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SOLANA_SECRET_KEY", None)
        os.environ.pop("TRADING_ROOM_LIVE", None)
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
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code, ""

    def test_page_shows_start_and_cancel_and_blocked_without_key(self):
        page = db.build(interactive=True)
        self.assertIn("التداول الحقيقي: محظور، المفتاح غير موجود", page)
        self.assertIn('action="/control/start-live"', page)
        self.assertIn("تشغيل التداول الحقيقي", page)
        self.assertIn('action="/control/stop"', page)
        self.assertIn("إلغاء / إيقاف الدخول الجديد", page)
        self.assertIn("python run_live.py --i-understand --loop 300", page)
        self.assertIn("I_ACCEPT_REAL_LOSSES", page)
        self.assertIn("ولا يبيع أي مركز", page)
        self.assertNotIn('type="password"', page)
        self.assertNotIn("<input", page)
        self.assertIn("spot فقط", page)
        self.assertIn("2.0x", page)
        self.assertIn("درجته ثابتة 40", page)
        static = db.build()
        self.assertNotIn("<form", static)

    def test_start_without_key_refuses_and_launches_nothing(self):
        db.create_stop_file()
        port = self.serve()
        with patch.object(subprocess, "Popen") as popen, patch.object(os, "system") as system:
            code, page = self.post(port, "/control/start-live", b"SOLANA_SECRET_KEY=" + FAKE_SECRET.encode())
        self.assertEqual(code, 200)
        popen.assert_not_called()
        system.assert_not_called()
        self.assertIn("رُفض التشغيل: مفتاح المحفظة السري غير موجود", page)
        self.assertIn("محظور", page)
        self.assertNotIn(FAKE_SECRET, page)
        self.assertTrue(os.path.exists(db.STOP_FILE))          # الرفض لا يزيل STOP.txt
        self.assertFalse(os.path.exists(db.LIVE_PID_FILE))
        with open(db.LIVE_NOTICE_FILE, encoding="utf-8") as fh:
            self.assertNotIn(FAKE_SECRET, fh.read())

    def test_start_with_key_in_environment_launches_run_live_once(self):
        os.environ["SOLANA_SECRET_KEY"] = FAKE_SECRET
        db.create_stop_file()
        port = self.serve()
        with patch.object(subprocess, "Popen", return_value=FakeProc()) as popen, \
                patch.object(db.time, "sleep"):
            code, page = self.post(port, "/control/start-live")
            self.assertEqual(code, 200)
            code, page = self.post(port, "/control/start-live")   # ضغطة ثانية لا تشغّل نسخة ثانية
        self.assertEqual(popen.call_count, 1)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][1:], [os.path.join(db.live_feed.HERE, "run_live.py"), "--i-understand", "--loop", "300"])
        self.assertEqual(kwargs["env"]["TRADING_ROOM_LIVE"], "I_ACCEPT_REAL_LOSSES")
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertNotIn(FAKE_SECRET, " ".join(args[0]))
        self.assertFalse(os.path.exists(db.STOP_FILE))          # التشغيل يزيل STOP.txt
        self.assertIn("يعمل", page)
        self.assertNotIn(FAKE_SECRET, page)
        with open(db.LIVE_PID_FILE, encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), "424242")

    def test_start_that_exits_immediately_keeps_stop(self):
        os.environ["SOLANA_SECRET_KEY"] = FAKE_SECRET
        db.create_stop_file()
        with patch.object(subprocess, "Popen", return_value=FakeProc(returncode=2)), patch.object(db.time, "sleep"):
            notice = db.start_live_trading()
        self.assertIn("انتهت عملية التداول الحقيقي فور تشغيلها", notice)
        self.assertTrue(os.path.exists(db.STOP_FILE))

    def test_cancel_creates_stop_file_and_does_not_kill_or_sell(self):
        os.environ["SOLANA_SECRET_KEY"] = FAKE_SECRET
        port = self.serve()
        with patch.object(subprocess, "Popen", return_value=FakeProc()), patch.object(db.time, "sleep"):
            db.start_live_trading()
        with patch.object(os, "kill") as kill:
            code, page = self.post(port, "/control/stop")
        self.assertEqual(code, 200)
        self.assertTrue(os.path.exists(db.STOP_FILE))
        self.assertFalse(os.path.exists(db.INTENT_FILE))
        kill.assert_not_called()
        self.assertIn("التداول الحقيقي: متوقف", page)
        self.assertIn("تراقب وقف المراكز المفتوحة", page)
        self.assertIn("لم يُبَع أي مركز", page)

    def test_prepare_start_still_records_intent_without_starting(self):
        os.environ["SOLANA_SECRET_KEY"] = FAKE_SECRET
        port = self.serve()
        with patch.object(subprocess, "Popen") as popen:
            self.assertEqual(self.post(port, "/control/prepare-start")[0], 200)
        popen.assert_not_called()
        self.assertTrue(os.path.exists(db.INTENT_FILE))

    def test_post_body_is_ignored_and_unknown_paths_rejected(self):
        port = self.serve()
        self.assertEqual(self.post(port, "/control/prepare-start", b"secret=SHOULD_NOT_BE_SAVED")[0], 200)
        with open(db.INTENT_FILE, encoding="utf-8") as fh:
            self.assertNotIn("SHOULD_NOT_BE_SAVED", fh.read())
        self.assertEqual(self.post(port, "/control/start")[0], 404)
        self.assertEqual(self.post(port, "/")[0], 404)

    def test_foreign_host_or_origin_rejected(self):
        os.environ["SOLANA_SECRET_KEY"] = FAKE_SECRET
        port = self.serve()
        with patch.object(subprocess, "Popen") as popen:
            self.assertEqual(self.post(port, "/control/stop", headers={"Host": f"evil.example:{port}"})[0], 404)
            self.assertEqual(self.post(port, "/control/stop", headers={"Origin": "http://evil.example"})[0], 404)
            self.assertEqual(self.post(port, "/control/start-live", headers={"Origin": "http://evil.example"})[0], 404)
        popen.assert_not_called()
        self.assertFalse(os.path.exists(db.STOP_FILE))

    def test_server_binds_localhost_only(self):
        port = self.serve()
        self.assertEqual(db.PORT, 8765)
        import inspect
        self.assertIn('("127.0.0.1", port)', inspect.getsource(db.start_server))
        self.assertGreater(port, 0)

    def test_controls_do_not_load_signing_modules(self):
        code = ("import sys, dashboard; dashboard.controls_section(True); dashboard.rules_section(); "
                "print([m for m in ('live_executor', 'solana_signer', 'run_live') if m in sys.modules])")
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
