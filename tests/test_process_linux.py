"""L02: POSIX process ownership, bounded cleanup, and validation integration."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from vo_core import process, validation  # noqa: E402


HELPER = str(Path(__file__).resolve())


def _helper(mode: str) -> None:
    if mode == "identity":
        print(json.dumps([os.getpid(), os.getpgrp(), os.getsid(0)]), flush=True)
    elif mode == "signal":
        os.kill(os.getpid(), signal.SIGUSR2)
    elif mode == "flood":
        sys.stdout.write("x" * 200_000 + "\nfps=7.0\nframe=5")
        sys.stdout.flush()
        sys.stderr.write("e" * 200_000 + "tail")
        sys.stderr.flush()
    elif mode == "exit-zero-on-term":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        print("frame=1", flush=True)
        time.sleep(8)
    elif mode in {"leader-exits", "cancel-tree", "escaped-pipe"}:
        reader, writer = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(reader)
            if mode == "escaped-pipe":
                os.setsid()

            def on_term(*_):
                os.write(2, b"grandchild received TERM\n")

            signal.signal(signal.SIGTERM, on_term)
            os.write(writer, b"1")
            os.close(writer)
            time.sleep(6 if mode != "escaped-pipe" else 2.5)
            os._exit(0)
        os.close(writer)
        try:
            if os.read(reader, 1) != b"1":
                raise RuntimeError("grandchild did not initialize")
        finally:
            os.close(reader)
        print(json.dumps({"leader": os.getpid(), "grandchild": child}), flush=True)
        print("frame=1", flush=True)
        if mode == "cancel-tree":
            time.sleep(8)
    elif mode == "silent":
        time.sleep(8)
    elif mode == "probe":
        print(json.dumps({"format": {"native_pid": os.getpid()}, "streams": []}), flush=True)
    else:
        raise ValueError(mode)


def _request(mode: str, **overrides) -> process.ProcessRequest:
    options = {"deadline_seconds": 4, "stop_grace_seconds": 0.15, "tick_interval": 0.025}
    options.update(overrides)
    return process.ProcessRequest((sys.executable, HELPER, "--helper", mode), **options)


class ValidationRunnerForwardingTest(unittest.TestCase):
    def test_decode_passes_cancel_and_timeout_to_supplied_runner(self):
        cancel = threading.Event()
        runner = mock.Mock()
        runner.run.return_value = process.ProcessResult(cancelled=True)
        ok, _ = validation.decode_start_end("sample.mp4", "ffmpeg", 1.25,
                                            runner=runner, cancel=cancel)
        self.assertFalse(ok)
        runner.run.assert_called_once()
        request, = runner.run.call_args.args
        self.assertEqual(request.argv[0], "ffmpeg")
        self.assertEqual(request.deadline_seconds, 1.25)
        self.assertIs(runner.run.call_args.kwargs["cancel"], cancel)

    def test_ffprobe_rejects_zero_rc_after_a_supervisor_failure(self):
        runner = mock.Mock()
        runner.run.return_value = process.ProcessResult(
            rc=0, normalized_rc=0, stdout_text='{"streams":[]}',
            stopped_reason="ошибка завершения POSIX процесса",
        )
        with self.assertRaises(validation.ProbeError):
            validation.run_ffprobe("sample.mp4", "ffprobe", runner=runner)

    def test_does_not_signal_group_if_leader_is_no_longer_ours(self):
        child = SimpleNamespace(pid=12345, wait=mock.Mock())
        state = process._PosixSupervision(
            child, mock.Mock(spec=[]), _request("identity"), process.ProcessResult(),
            time.monotonic(), None, None,
        )
        state._pump_until = mock.Mock()
        with (
            mock.patch.multiple(os, create=True, P_PID=1, WEXITED=4, WNOHANG=1, WNOWAIT=8),
            mock.patch.object(os, "waitid", create=True, side_effect=ChildProcessError),
            mock.patch.object(os, "killpg", create=True) as signal_group,
        ):
            state._finish(stopped=True)
        signal_group.assert_not_called()
        child.wait.assert_not_called()
        self.assertFalse(state.anchor_owned)
        self.assertTrue(state.result.job_error)


@unittest.skipUnless(sys.platform.startswith("linux"), "requires a Linux kernel")
class PosixProcessRunnerTest(unittest.TestCase):
    def setUp(self):
        self.runner = process.ProcessRunner("vo-tests-linux")
        self.addCleanup(self.runner.close)

    def assert_leader_reaped(self, pid):
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        self.assertIsNone(self.runner.current_pid)

    def assert_not_running(self, pid):
        # A grandchild may still be a zombie until its new parent reaps it.
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            except FileNotFoundError:
                return
            if stat.rsplit(")", 1)[1].split()[0] in {"Z", "X"}:
                return
            time.sleep(0.025)
        self.fail(f"descendant {pid} is still running")

    def test_child_is_session_leader_and_reaped(self):
        result = self.runner.run(_request("identity", capture_stdout=True))
        self.assertTrue(result.ok, result.stopped_reason)
        pid, pgid, sid = json.loads(result.stdout_text)
        self.assertEqual((pid, pid), (pgid, sid))
        self.assertNotEqual(pgid, os.getpgrp())
        self.assert_leader_reaped(pid)

    def test_exited_leader_does_not_leave_a_grandchild_holding_pipes(self):
        result = self.runner.run(_request("leader-exits", capture_stdout=True))
        self.assertFalse(result.ok)
        self.assertEqual(result.rc, 0)  # Leader already exited successfully.
        self.assertTrue(result.timed_out)
        self.assertIn("pipe:", result.stopped_reason)
        self.assertIn("grandchild received TERM", result.stderr_tail)
        ids = json.loads(result.stdout_text.splitlines()[0])
        self.assertLess(result.elapsed, 4)
        self.assert_leader_reaped(ids["leader"])
        self.assert_not_running(ids["grandchild"])

    def test_pipes_open_outside_owned_group_are_abandoned_within_bound(self):
        result = self.runner.run(_request("escaped-pipe", capture_stdout=True))
        self.assertTrue(result.timed_out)
        self.assertEqual(result.rc, 0)
        self.assertIn("pipe:", result.stopped_reason)
        self.assertNotIn("grandchild received TERM", result.stderr_tail)
        ids = json.loads(result.stdout_text.splitlines()[0])
        self.assert_leader_reaped(ids["leader"])
        self.assertLess(result.elapsed, 2.4)  # Escaped helper exits on its own at 2.5 s.

    def test_cancel_escalates_group_and_does_not_touch_unrelated_session(self):
        unrelated = subprocess.Popen((sys.executable, HELPER, "--helper", "silent"),
                                     start_new_session=True)
        try:
            cancel = threading.Event()
            pid = []

            def on_progress(frames, fps):
                if frames == 1:
                    pid.append(self.runner.current_pid)
                    cancel.set()

            result = self.runner.run(_request("cancel-tree"), cancel=cancel,
                                     on_progress=on_progress)
            self.assertTrue(result.cancelled)
            self.assertEqual(result.rc, -signal.SIGTERM)
            self.assertIn("grandchild received TERM", result.stderr_tail)
            self.assertIsNone(unrelated.poll())
            self.assert_leader_reaped(pid[0])
        finally:
            unrelated.terminate()
            unrelated.wait(timeout=3)

    def test_terminated_child_rc_is_raw_posix_signal_not_ffmpeg_error(self):
        result = self.runner.run(_request("signal"))
        self.assertFalse(result.ok)
        self.assertFalse(result.cancelled or result.timed_out)
        self.assertEqual(result.rc, -signal.SIGUSR2)
        self.assertEqual(result.normalized_rc, result.rc)

    def test_deadline_and_watchdog_for_silent_child(self):
        for kind, limits in (
            ("deadline", {"deadline_seconds": 0.2}),
            ("watchdog", {"no_progress_timeout": 0.2}),
        ):
            with self.subTest(kind=kind):
                result = self.runner.run(_request("silent", **limits))
                self.assertTrue(result.timed_out)
                self.assertTrue(result.stopped_reason.startswith(kind + ":"))
                self.assertEqual(result.rc, -signal.SIGTERM)
                self.assertLess(result.elapsed, 3)

    def test_successful_term_handler_under_external_stop_is_not_success(self):
        frames = []
        result = self.runner.run(
            _request("exit-zero-on-term"), on_progress=lambda count, _: frames.append(count),
            on_tick=lambda: "disk: full" if frames else None,
        )
        self.assertEqual(result.rc, 0)
        self.assertEqual(result.stopped_reason, "disk: full")
        self.assertFalse(result.ok)

    def test_flood_limits_and_progress_after_oversized_line(self):
        for capture in (False, True):
            with self.subTest(capture=capture):
                result = self.runner.run(_request(
                    "flood", capture_stdout=capture, stdout_limit_bytes=4096,
                    stderr_limit_bytes=4096,
                ))
                self.assertTrue(result.ok, result.stopped_reason)
                self.assertTrue(result.stderr_truncated)
                self.assertEqual(len(result.stderr_tail), 4096)
                self.assertTrue(result.stderr_tail.endswith("tail"))
                self.assertEqual(result.stdout_truncated, capture)
                if capture:
                    self.assertEqual(len(result.stdout_text), 4096)
                else:
                    self.assertEqual(result.frames, 5)

    def test_ffprobe_uses_bounded_runner_standalone_or_shared(self):
        prefix = (sys.executable, HELPER, "--helper")
        facts = validation.run_ffprobe("sample.mp4", (*prefix, "probe"), timeout=3)
        self.assert_leader_reaped(facts["format"]["native_pid"])
        with self.assertRaises(validation.ProbeTimeout):
            validation.run_ffprobe("sample.mp4", (*prefix, "silent"), timeout=0.2,
                                   runner=self.runner)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaisesRegex(validation.ProbeError, "отменён"):
            validation.run_ffprobe("sample.mp4", (*prefix, "silent"), timeout=3,
                                   runner=self.runner, cancel=cancel)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--helper"]:
        _helper(sys.argv[2])
    else:
        unittest.main(verbosity=2)
