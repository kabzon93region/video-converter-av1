"""Linux GUI contracts without requiring Tk, NVIDIA or a desktop."""
import builtins
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from vo_ui import linux_window as gui


class LinuxWindowContractTest(unittest.TestCase):
    def test_headless_guard_has_help_without_importing_tk(self):
        stderr, stdout = io.StringIO(), io.StringIO()
        importer = builtins.__import__

        def no_tk(name, *args, **kwargs):
            self.assertFalse(name.startswith("tkinter"), "headless GUI imported Tk")
            return importer(name, *args, **kwargs)

        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}), \
                patch.object(sys, "platform", "linux"), patch.object(builtins, "__import__", no_tk):
            self.assertEqual(gui.main(["--help"]), 0)
            self.assertEqual(gui.main([]), 3)
            self.assertEqual(gui.main(["bad-arg"]), 2)
        self.assertIn("vo_cli --help", stderr.getvalue())
        self.assertIn("linux_window", stdout.getvalue())

    def test_args_pass_special_paths_without_shell_and_share_cli_options(self):
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "src spaces & $(bad) !.mp4")
            out = os.path.join(root, "out $(hi)")
            os.mkdir(out)
            report = os.path.join(root, "summary .json")
            gpu_uuid = "GPU-11111111-1111-1111-1111-111111111111"
            options = gui.Options(source, out, "hevc_nvenc", "p4", "45", gpu_uuid)
            plan = gui.cli_args("plan", options)
            self.assertEqual(plan[plan.index("--input") + 1], source)
            self.assertEqual(plan[plan.index("--output-dir") + 1], out)
            self.assertIn("--json", plan)
            self.assertNotIn("--gpu", plan)
            args = gui.cli_args("convert", options, report=report)
            self.assertIn("--jsonl", args)
            self.assertEqual(args[args.index("--gpu") + 1], gpu_uuid)
            self.assertEqual(args[args.index("--report") + 1], report)
            self.assertNotIn("--cleanup-source", args)
            self.assertNotIn("--quick", gui.cli_args("diagnose", options, sample=source))
            no_output = gui.Options(source, "", "libx265")
            quick = gui.cli_args("diagnose", no_output, sample=source)
            self.assertIn("--quick", quick)
            self.assertNotIn("--gpu", quick)
            with self.assertRaisesRegex(ValueError, "видеокарту"):
                gui.cli_args("convert", gui.Options(source, out, "hevc_nvenc"))

    def test_xdg_independent_paths_settings_and_unique_nonexistent_reports(self):
        with tempfile.TemporaryDirectory() as root:
            config, state = Path(root) / "config", Path(root) / "state"
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config), "XDG_STATE_HOME": str(state)}):
                self.assertEqual(gui.load_options(), gui.Options())
                options = gui.Options("Видео", "Выход", "hevc_nvenc", "p4", "45", "example-uuid")
                gui.save_options(options)
                self.assertEqual(gui.load_options(), options)
                self.assertEqual(gui.config_path().parent.parent, config)
                document = json.loads(gui.config_path().read_text(encoding="utf-8"))
                self.assertNotIn("delete", document)
                first, second = map(Path, (gui.new_report_path(), gui.new_report_path()))
                self.assertEqual(first.parent.parent.parent, state)
                self.assertNotEqual(first, second)
                self.assertFalse(first.exists())
                gui.config_path().write_text("{")
                self.assertEqual(gui.load_options(), gui.Options())

    @staticmethod
    def summary(**overrides):
        return {"schema_version": 1, "command": "convert", "event": "summary", "status": "ok",
                "exit_code": 0, "converted": 1, "skipped": 0, "failed": 0, "conflict": 0,
                "cancelled": 0, "job_id": "test", "seq": 2, **overrides}

    def test_exit_zero_alone_and_conflicts_are_not_success(self):
        good = self.summary()
        self.assertTrue(gui.CommandResult("convert", 0, good).successful)
        self.assertFalse(gui.CommandResult("convert", 0).successful)
        self.assertFalse(gui.CommandResult("convert", 4, good).successful)
        self.assertFalse(gui.CommandResult("convert", 0, self.summary(cancelled=1)).successful)
        self.assertFalse(gui.CommandResult("convert", 0, self.summary(conflict=1)).successful)
        self.assertFalse(gui.CommandResult("convert", 0, self.summary(failed=True)).successful)
        self.assertFalse(gui.CommandResult("convert", 0, self.summary(report_error="не сохранён")).successful)
        self.assertFalse(gui.CommandResult("convert", 0, self.summary(converted=None)).successful)
        self.assertFalse(gui.CommandResult("convert", 0, self.summary(exit_code=False)).successful)
        self.assertFalse(gui.CommandResult("convert", 4, self.summary(status="cancelled")).cancelled)
        damaged = {"command": "diagnose", "schema_version": 1, "ok": True, "status": "ok",
                   "frames": 0, "exit_code": 0}
        self.assertFalse(gui.CommandResult("diagnose", 0, damaged).successful)
        self.assertTrue(gui.CommandResult("convert", 130, self.summary(status="cancelled", exit_code=130)).cancelled)

    def test_response_increments_events_and_rejects_foreign_or_trailing_output(self):
        events = []
        response = gui._Response("convert", events.append)
        start = dict(command="convert", schema_version=1, seq=1, job_id="test", event="started")
        raw = (json.dumps(start) + "\n" + json.dumps(self.summary()) + "\n").encode()
        response.feed(raw[:17])
        response.feed(raw[17:])
        response.finish()
        self.assertEqual(events, [start])
        self.assertEqual(response.document, self.summary())
        self.assertFalse(response.error)
        response.feed(b"unexpected output\n")
        self.assertTrue(response.error)
        response = gui._Response("convert", events.append)
        response.feed((json.dumps(start) + "\n" + json.dumps(self.summary(job_id="other")) + "\n").encode())
        self.assertIn("другого задания", response.error)

    def test_mailbox_is_bounded_and_terminal_consumed_once(self):
        box = gui.Mailbox()
        for i in range(1000):
            box.progress({"seq": i})
        final = gui.CommandResult("convert", 0, self.summary())
        box.finish(final)
        events, result = box.poll()
        self.assertEqual(len(events), 32)
        self.assertEqual(events[-1]["seq"], 999)
        self.assertIs(result, final)
        self.assertEqual(box.poll(), ([], None))


@unittest.skipUnless(sys.platform == "linux", "POSIX pipe/signal contract")
class LinuxWindowProcessTest(unittest.TestCase):
    def test_drains_both_pipes_and_reports_process_result(self):
        code = ("import json, sys\n"
                "sys.stderr.write('x' * 200000 + 'tail')\n"
                "print(json.dumps(dict(command='doctor', schema_version=1, tools={'ffmpeg': '/foo'}, "
                "encoders={'libx265': True}, exit_code=0)))\n")
        result = gui.run_cli(["doctor", "--json"], threading.Event(), lambda _: None,
                             executable=(sys.executable, "-c", code))
        self.assertTrue(result.successful, result)
        self.assertLessEqual(len(result.stderr), gui.MAX_STDERR_BYTES)
        self.assertTrue(result.stderr.endswith("tail"))

    def test_sigint_is_delivered_for_graceful_cleanup(self):
        code = ("import json, sys, signal, time\n"
                "base = dict(command='convert', schema_version=1, job_id='test')\n"
                "def interrupt(*_):\n"
                " print(json.dumps(dict(base, seq=2, event='summary', status='cancelled', exit_code=130)), flush=True)\n"
                " sys.exit(130)\n"
                "signal.signal(signal.SIGINT, interrupt)\n"
                "print(json.dumps(dict(base, seq=1, event='started')), flush=True)\n"
                "while True: time.sleep(.1)\n")
        cancel = threading.Event()
        result = gui.run_cli(["convert"], cancel, lambda _: cancel.set(),
                             executable=(sys.executable, "-c", code))
        self.assertEqual(result.rc, 130, result)
        self.assertTrue(result.cancelled)
        self.assertFalse(result.forced)
        self.assertEqual(result.document["event"], "summary")

    def test_unresponsive_cli_is_not_reported_as_graceful_cancel(self):
        code = ("import json, signal, time\n"
                "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "print(json.dumps(dict(command='convert', schema_version=1, job_id='test', "
                "seq=1, event='started')), flush=True)\n"
                "while True: time.sleep(.1)\n")
        cancel = threading.Event()
        start = time.monotonic()
        with patch.object(gui, "STOP_GRACE", .15), patch.object(gui, "FORCE_GRACE", .15):
            result = gui.run_cli(["convert"], cancel, lambda _: cancel.set(),
                                 executable=(sys.executable, "-c", code))
        self.assertLess(time.monotonic() - start, 3.0)
        self.assertEqual(result.rc, -9)
        self.assertTrue(result.forced)
        self.assertFalse(result.cancelled)
        self.assertFalse(result.successful)


if __name__ == "__main__":
    unittest.main()
