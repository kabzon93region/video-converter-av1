"""V04: владелец процессов FFmpeg — watchdog, отмена, stderr, Job Object."""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import support  # noqa: E402
from vo_core import process  # noqa: E402

FAKE = TESTS_DIR / "fake_ffmpeg.py"


def _request(*extra, timeout=None, no_progress=None, env=None):
    argv = (sys.executable, str(FAKE), *[str(item) for item in extra])
    return process.ProcessRequest(
        argv=argv,
        deadline_seconds=timeout,
        no_progress_timeout=no_progress,
        stderr_limit_bytes=64 * 1024,
        stop_grace_seconds=1.0,
        tick_interval=0.05,
    ), env


class ProcessRunnerTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("process")
        self.runner = process.ProcessRunner("vo-tests")
        self.addCleanup(self.runner.close)
        self.addCleanup(support.cleanup_work_dir, self.work)

    def test_success_and_progress_frames(self):
        output = self.work / "out.mp4"
        request, env = _request("-y", "-progress", "pipe:1", output)
        request = process.ProcessRequest(
            argv=request.argv, env={"FAKE_FFMPEG_MODE": "ok", "FAKE_FFMPEG_FRAMES": "12"},
            stop_grace_seconds=1.0, tick_interval=0.05,
        )
        seen = []
        result = self.runner.run(request, on_progress=lambda frames, fps: seen.append(frames))
        self.assertTrue(result.ok, result.start_error)
        self.assertEqual(result.normalized_rc, 0)
        self.assertEqual(result.frames, 12)
        self.assertTrue(seen and max(seen) >= 10)
        self.assertGreater(result.elapsed, 0)
        self.assertEqual(result.stderr_tail, "")

    def test_failure_exit_code_and_stderr(self):
        request, _ = _request("-y", str(self.work / "bad.mp4"))
        request = process.ProcessRequest(
            argv=request.argv, env={"FAKE_FFMPEG_MODE": "fail"}, stop_grace_seconds=1.0
        )
        result = self.runner.run(request)
        self.assertFalse(result.ok)
        self.assertEqual(result.normalized_rc, 1)
        self.assertIn("simulated failure", result.stderr_tail)

    def test_silent_hang_watchdog(self):
        request, _ = _request("-y", str(self.work / "hang.mp4"))
        request = process.ProcessRequest(
            argv=request.argv, env={"FAKE_FFMPEG_MODE": "silent_hang"},
            no_progress_timeout=0.5, stop_grace_seconds=0.5, tick_interval=0.05,
        )
        result = self.runner.run(request)
        self.assertTrue(result.timed_out)
        self.assertIn("watchdog", result.stopped_reason)
        self.assertLess(result.elapsed, 6)
        self.assertIsNotNone(result.rc)

    def test_deadline(self):
        request, _ = _request("-y", str(self.work / "deadline.mp4"))
        request = process.ProcessRequest(
            argv=request.argv, env={"FAKE_FFMPEG_MODE": "silent_hang"},
            deadline_seconds=0.5, stop_grace_seconds=0.5, tick_interval=0.05,
        )
        result = self.runner.run(request)
        self.assertTrue(result.timed_out)
        self.assertIn("deadline", result.stopped_reason)

    def test_cancel_during_progress(self):
        request, _ = _request("-y", "-progress", "pipe:1", str(self.work / "cancel.mp4"))
        request = process.ProcessRequest(
            argv=request.argv,
            env={"FAKE_FFMPEG_MODE": "slow", "FAKE_FFMPEG_DELAY": "0.1", "FAKE_FFMPEG_FRAMES": "80"},
            stop_grace_seconds=0.5, tick_interval=0.05,
        )
        cancel = threading.Event()

        def on_progress(frames, fps):
            if frames >= 1:
                cancel.set()

        result = self.runner.run(request, cancel=cancel, on_progress=on_progress)
        self.assertTrue(result.cancelled)
        self.assertLess(result.elapsed, 6)
        self.assertIsNotNone(result.rc)

    def test_stderr_above_pipe_size_does_not_deadlock(self):
        request, _ = _request("-y", str(self.work / "flood.mp4"))
        request = process.ProcessRequest(
            argv=request.argv,
            env={"FAKE_FFMPEG_MODE": "stderr_flood", "FAKE_FFMPEG_STDERR_BYTES": "1000000"},
            stop_grace_seconds=1.0, tick_interval=0.05, stderr_limit_bytes=64 * 1024,
        )
        result = self.runner.run(request)
        self.assertEqual(result.normalized_rc, 0)
        self.assertTrue(result.stderr_truncated)
        self.assertLessEqual(len(result.stderr_tail.encode("utf-8")), 64 * 1024 + 8192)
        self.assertLess(result.elapsed, 15)

    def test_stdout_flood_does_not_deadlock(self):
        request, _ = _request("-y", "-progress", "pipe:1", str(self.work / "stdout.mp4"))
        request = process.ProcessRequest(
            argv=request.argv,
            env={"FAKE_FFMPEG_MODE": "stdout_flood", "FAKE_FFMPEG_STDOUT_BYTES": "500000"},
            stop_grace_seconds=1.0, tick_interval=0.05,
        )
        result = self.runner.run(request)
        self.assertEqual(result.normalized_rc, 0)
        self.assertLess(result.elapsed, 15)

    def test_on_tick_can_stop_silent_child(self):
        request, _ = _request("-y", str(self.work / "tick.mp4"))
        request = process.ProcessRequest(
            argv=request.argv, env={"FAKE_FFMPEG_MODE": "silent_hang"},
            stop_grace_seconds=0.5, tick_interval=0.05,
        )
        result = self.runner.run(request, on_tick=lambda: "disk: место кончилось")
        self.assertEqual(result.stopped_reason, "disk: место кончилось")
        self.assertFalse(result.timed_out)
        self.assertFalse(result.cancelled)
        self.assertIsNotNone(result.rc)

    def test_capture_stdout_for_probes(self):
        request = process.ProcessRequest(
            argv=(sys.executable, "-c", "print('{\"ok\": true}')"),
            capture_stdout=True,
            deadline_seconds=10,
            tick_interval=0.05,
        )
        result = self.runner.run(request)
        self.assertEqual(result.normalized_rc, 0)
        self.assertIn('"ok": true', result.stdout_text)
        self.assertFalse(result.stdout_truncated)

    def test_missing_binary_reports_start_error(self):
        request = process.ProcessRequest(argv=(str(self.work / "no-such-binary.exe"),))
        result = self.runner.run(request)
        self.assertTrue(result.start_error)
        self.assertFalse(result.ok)

    @unittest.skipUnless(sys.platform == "win32", "Job Object — Windows")
    def test_job_close_kills_child(self):
        if not self.runner.job_available:
            self.skipTest(f"Job Object недоступен: {self.runner.job_error}")
        request, _ = _request("-y", str(await_name := self.work / "job.mp4"))
        request = process.ProcessRequest(
            argv=request.argv, env={"FAKE_FFMPEG_MODE": "silent_hang"},
            deadline_seconds=30, stop_grace_seconds=0.5, tick_interval=0.05,
        )
        results = {}

        def target():
            results["value"] = self.runner.run(request)

        thread = threading.Thread(target=target)
        thread.start()
        deadline = time.monotonic() + 5
        while self.runner.current_pid is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(self.runner.current_pid, "процесс не запустился")
        self.runner.close()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive(), "Job Object не завершил дочерний процесс")
        result = results.get("value")
        self.assertIsNotNone(result)
        self.assertIsNotNone(result.rc)
        self.assertLess(result.elapsed, 8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
