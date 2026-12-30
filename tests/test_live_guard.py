"""إيقاف الحماية لا يزيله الزر، ولا تعمل نسختان حيتان معاً. لا مفتاح حقيقي ولا شبكة."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import dashboard as db
import live_executor as le
import live_feed
import live_guard as lg
import run_live
import test_dashboard_controls as controls

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class StopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "STOP.txt")

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_only_the_dashboard_stop_is_cleared(self):
        self.assertTrue(lg.clear_user_stop(self.path))
        lg.user_stop(self.path)
        self.assertTrue(lg.clear_user_stop(self.path))
        self.assertFalse(os.path.exists(self.path))
        for text in ("", "معاملة شراء غير محسومة: SIG", lg.USER_STOP_MARK + "\nسبب آخر"):
            self.write(text)
            self.assertFalse(lg.clear_user_stop(self.path))
            self.assertTrue(os.path.exists(self.path))

    def test_safety_reason_replaces_user_stop_and_survives_later_stops(self):
        lg.user_stop(self.path)
        lg.safety_stop(self.path, "A")
        lg.safety_stop(self.path, "B")
        lg.safety_stop(self.path, "B")
        lg.user_stop(self.path)
        self.assertEqual(lg.read_stop(self.path), "A\nB")

    def test_reason_written_while_clearing_is_restored(self):
        lg.user_stop(self.path)
        real = os.replace

        def replace(src, dst):
            if src == self.path:
                self.write("سبب حماية")
            real(src, dst)
        with patch.object(lg.os, "replace", side_effect=replace):
            self.assertFalse(lg.clear_user_stop(self.path))
        self.assertEqual(lg.read_stop(self.path), "سبب حماية")

    def test_executor_halt_overrides_user_stop(self):
        lg.user_stop(self.path)
        with patch.object(le, "STOP_FILE", self.path):
            le.LiveSwapper._halt_if_needed(le.LiveSwapper.__new__(le.LiveSwapper), "شراء غير محسوم")
        self.assertEqual(lg.read_stop(self.path), "شراء غير محسوم")
        self.assertFalse(lg.clear_user_stop(self.path))


class LockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(lg, "LOCK_FILE", os.path.join(tmp.name, "lock"))
        p.start()
        self.addCleanup(p.stop)

    def test_lock_of_another_process_is_seen_and_released_when_it_dies(self):
        self.assertFalse(lg.lock_held())
        code = "import sys, live_guard as g; h = g.acquire_lock(sys.argv[1]); print('ok', flush=True); sys.stdin.read()"
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, lg.LOCK_FILE], cwd=ROOT,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual(proc.stdout.readline().strip(), b"ok")
            self.assertTrue(lg.lock_held())
            with self.assertRaises(lg.AlreadyRunning):
                lg.acquire_lock()
        finally:
            proc.kill()
            proc.communicate()
        self.assertFalse(lg.lock_held())

    def test_second_run_live_refuses_before_touching_the_key(self):
        out = io.StringIO()
        with lg.acquire_lock(), patch.object(le, "LiveSwapper") as swapper, \
             patch.object(run_live, "_hidden_input") as ask, contextlib.redirect_stdout(out):
            self.assertEqual(run_live.main(["--i-understand"]), 2)
        swapper.assert_not_called()
        ask.assert_not_called()
        self.assertIn("نسخة أخرى", out.getvalue())
        with patch.object(run_live, "_run", return_value=0) as run:
            self.assertEqual(run_live.main(["--i-understand"]), 0)
        run.assert_called_once()
        self.assertFalse(lg.lock_held())

    def test_malformed_key_is_refused_without_printing_it(self):
        out = io.StringIO()
        for key in ("FAKEKEY", "0OIl-not-base58"):
            with patch.dict(os.environ, {"SOLANA_SECRET_KEY": key, "TRADING_ROOM_LIVE": le.LIVE_ENV_VALUE}), \
                 contextlib.redirect_stdout(out):
                self.assertEqual(run_live.main(["--i-understand"]), 2)
            self.assertNotIn(key, out.getvalue())
        self.assertIn("غير صالح", out.getvalue())

    def test_no_lock_support_fails_closed(self):
        with patch.object(lg, "fcntl", None), patch.object(lg, "msvcrt", None):
            with self.assertRaises(lg.AlreadyRunning):
                lg.acquire_lock()


class ButtonTests(unittest.TestCase):
    setUp = controls.DashboardControlTests.setUp
    serve = controls.DashboardControlTests.serve
    post = controls.DashboardControlTests.post

    def start(self, proc=None, during=lambda: None):
        os.environ["SOLANA_SECRET_KEY"] = "FAKE"
        with patch.object(subprocess, "Popen", return_value=proc or controls.FakeProc()) as popen, \
             patch.object(db.time, "sleep", side_effect=lambda _s: during()):
            return db.start_live_trading(), popen

    def test_start_keeps_a_safety_stop_and_shows_the_reason(self):
        lg.safety_stop(db.STOP_FILE, "معاملة شراء غير محسومة: <b>SIG</b>")
        for _ in range(2):                          # بدء جديد، ثم ضغطة أثناء العمل
            notice, _popen = self.start()
            self.assertIn("راجع المحفظة", notice)
            self.assertTrue(os.path.exists(db.STOP_FILE))
        page = db.build(interactive=True)
        self.assertIn("معاملة شراء غير محسومة: &lt;b&gt;SIG", page)

    def test_cancel_during_startup_wins(self):
        db.create_stop_file()
        notice, _popen = self.start(during=db.cancel_live_entries)
        self.assertTrue(os.path.exists(db.STOP_FILE))
        self.assertIn("أُلغي أثناء البدء", notice)

    def test_runner_started_elsewhere_is_not_duplicated(self):
        with lg.acquire_run_lock():
            self.assertEqual(db.live_runner_pid(), os.getpid())
            notice, popen = self.start()
            self.assertEqual(db.live_state()[0], "running")
        popen.assert_not_called()
        self.assertIn("لم تُشغَّل نسخة ثانية", notice)

    def test_page_cannot_be_framed(self):
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{self.serve()}/") as resp:
            self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
            self.assertIn("frame-ancestors 'none'", resp.headers["Content-Security-Policy"])

    def test_parallel_page_writes_do_not_fail(self):
        errors = []

        def work():
            try:
                for _ in range(60):
                    db.write_page("x" * 50_000)
            except OSError as exc:
                errors.append(exc)
        threads = [threading.Thread(target=work) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])

    def test_live_logs_are_separate_and_labelled(self):
        names = ("PRICE_LOG", "DECISION_LOG", "AGENT_LOG", "CLOSED_LOG")
        paths = {n: os.path.join(self.dir, n) for n in names}
        paths.update({f"LIVE_{n}": os.path.join(self.dir, f"LIVE_{n}") for n in names})
        with patch.multiple(live_feed, **paths):
            self.assertNotIn("سجل التداول الحقيقي", db.build())
            live_feed.use_live_logs()
            live_feed.log_decision(MagicMock(symbol="JUP", price=1.0, liquidity_usd=1.0),
                                   MagicMock(action="ENTER", weighted_score=1, reason="r", reports=[]))
            live_feed.DECISION_LOG = paths["DECISION_LOG"]
            live_feed.CLOSED_LOG = paths["CLOSED_LOG"]
            self.assertFalse(os.path.exists(live_feed.DECISION_LOG))
            page = db.build()
        self.assertIn("✓ دخول (حقيقي)", page)
        self.assertNotIn("✓ دخول (محاكاة)", page)


if __name__ == "__main__":
    unittest.main()
