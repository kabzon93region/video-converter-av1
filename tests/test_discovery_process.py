"""L02 regressions: tool and NVIDIA discovery share Linux process ownership."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from vo_core import devices, encoders, process

UUID = "GPU-01234567-89ab-cdef-0123-456789abcdef"
_FORK_AND_EXIT = """
import json, os, signal, time
read_end, write_end = os.pipe()
child = os.fork()
if child == 0:
    os.close(read_end)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(write_end, b'!')
    os.close(write_end)
    time.sleep(4)
    os._exit(0)
os.close(write_end)
assert os.read(read_end, 1) == b'!'
os.close(read_end)
print(json.dumps([os.getpid(), child]), flush=True)
"""


class ForwardingTest(unittest.TestCase):
    def test_discovery_cancellation_does_not_try_another_tool(self):
        cancel = threading.Event()
        runner = mock.Mock()
        runner.run.return_value = process.ProcessResult(cancelled=True)
        with mock.patch.object(encoders.sys, "platform", "linux"), \
                mock.patch.object(encoders, "_candidate_tool", side_effect=os.path.join):
            with self.assertRaises(encoders.ToolCancelled):
                encoders.discover_toolchain(os.path.abspath("first-bin"), [os.path.abspath("second-bin")],
                                            runner=runner, cancel=cancel)
        runner.run.assert_called_once()
        request = runner.run.call_args.args[0]
        self.assertEqual(request.argv[-1], "-version")
        self.assertEqual(request.deadline_seconds, 10.0)
        self.assertTrue(request.capture_stdout)
        self.assertIs(runner.run.call_args.kwargs["cancel"], cancel)

    def test_encoder_listing_and_help_share_the_supplied_owner(self):
        cancel = threading.Event()
        runner = mock.Mock()
        runner.run.side_effect = [
            process.ProcessResult(rc=0, normalized_rc=0, stdout_text=" V..... libx265 H.265\n"),
            process.ProcessResult(rc=0, normalized_rc=0, stdout_text="Encoder libx265 [H.265]"),
        ]
        toolchain = encoders.Toolchain("/tools/ffmpeg", "/tools/ffprobe", "fixture", "fixture")
        with mock.patch.object(encoders.sys, "platform", "linux"):
            encoders.verify_encoder_available(toolchain, "libx265", runner=runner, cancel=cancel)
        first, second = runner.run.call_args_list
        self.assertEqual(first.args[0].argv[-1], "-encoders")
        self.assertEqual(second.args[0].argv[-1], "encoder=libx265")
        for call in (first, second):
            self.assertEqual(call.args[0].deadline_seconds, 10.0)
            self.assertIs(call.kwargs["cancel"], cancel)

    def test_bind_gpu_uses_owner_for_inventory_and_both_visibility_checks(self):
        cancel = threading.Event()
        runner = mock.Mock()
        line = f"0, {UUID}, 0000:01:00.0, CMP 40HX, 580.01, 8192\n"
        visible = json.dumps([UUID[4:]])
        runner.run.side_effect = [process.ProcessResult(rc=0, normalized_rc=0, stdout_text=answer)
                                  for answer in (line, visible, visible)]
        with mock.patch.object(devices, "_is_linux", return_value=True), \
                mock.patch.object(devices, "_nvidia_smi", return_value="/tools/nvidia-smi"), \
                mock.patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "0"}):
            binding = devices.bind_gpu(UUID, timeout=0.7, runner=runner, cancel=cancel)
            self.assertEqual(binding.env, {"CUDA_VISIBLE_DEVICES": UUID})
            self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "0")
        runs = runner.run.call_args_list
        self.assertEqual(len(runs), 3)
        self.assertEqual([call.args[0].env["CUDA_VISIBLE_DEVICES"] for call in runs], ["0", "0", UUID])
        for call in runs:
            self.assertEqual(call.args[0].deadline_seconds, 0.7)
            self.assertIs(call.kwargs["cancel"], cancel)

    def test_binding_stops_before_cuda_when_cancelled_in_inventory(self):
        runner = mock.Mock()
        runner.run.return_value = process.ProcessResult(cancelled=True)
        with mock.patch.object(devices, "_is_linux", return_value=True), \
                mock.patch.object(devices, "_nvidia_smi", return_value="/tools/nvidia-smi"):
            with self.assertRaises(devices.DeviceError) as caught:
                devices.bind_gpu(UUID, runner=runner, cancel=threading.Event())
        self.assertEqual(caught.exception.code, "inventory_cancelled")
        runner.run.assert_called_once()

    def test_incomplete_linux_output_cannot_verify_tools_or_devices(self):
        for result in (
            process.ProcessResult(rc=0, normalized_rc=0, stdout_truncated=True),
            process.ProcessResult(rc=0, normalized_rc=0, stopped_reason="supervisor failure"),
        ):
            with self.subTest(result=result):
                runner = mock.Mock()
                runner.run.return_value = result
                with mock.patch.object(encoders.sys, "platform", "linux"):
                    with self.assertRaises(encoders.ToolError):
                        encoders.available_encoder_names("/tools/ffmpeg", runner=runner)
                with mock.patch.object(devices, "_is_linux", return_value=True), \
                        mock.patch.object(devices, "_nvidia_smi", return_value="/tools/nvidia-smi"):
                    with self.assertRaises(devices.DeviceError):
                        devices.inventory(runner=runner)

    def test_non_linux_tool_discovery_keeps_subprocess_kwargs(self):
        completed = subprocess.CompletedProcess([], 0, " V..... libx265 H.265\n", "")
        with mock.patch.object(encoders.sys, "platform", "win32"), \
                mock.patch.object(encoders.subprocess, "run", return_value=completed) as run:
            self.assertEqual(encoders.available_encoder_names("C:/ffmpeg.exe", timeout=1.3), {"libx265"})
        run.assert_called_once_with(["C:/ffmpeg.exe", "-hide_banner", "-encoders"],
                                    capture_output=True, text=True, timeout=1.3,
                                    **encoders.SUBPROCESS_KWARGS)


@unittest.skipUnless(sys.platform.startswith("linux"), "requires a Linux kernel")
class LinuxDiscoveryTest(unittest.TestCase):
    def test_standalone_wrappers_reap_parent_with_fork_inherited_pipes(self):
        class RecordingRunner(process.ProcessRunner):
            def run(self, *args, **kwargs):
                self.answer = super().run(*args, **kwargs)
                return self.answer

        argv = [sys.executable, "-c", _FORK_AND_EXIT]
        cases = (
            (encoders.ToolError, lambda: encoders._capture_tool(argv, 2.0)),
            (devices.DeviceError, lambda: devices._run_command(
                argv, env=os.environ.copy(), timeout=2.0, kind="audit")),
        )
        for error, action in cases:
            with self.subTest(error=error):
                real = RecordingRunner()
                with mock.patch.object(process, "ProcessRunner", return_value=real) as ctor:
                    with self.assertRaises(error):
                        action()
                ctor.assert_called_once()
                self.assertTrue(real.answer.timed_out, real.answer)
                self.assertIn("pipe:", real.answer.stopped_reason)
                leader, child = json.loads(real.answer.stdout_text)
                with self.assertRaises(ChildProcessError):
                    os.waitpid(leader, os.WNOHANG)
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    try:
                        stat = Path(f"/proc/{child}/stat").read_text(encoding="utf-8")
                    except FileNotFoundError:
                        break
                    if stat.rsplit(")", 1)[1].split()[0] in {"Z", "X"}:
                        break
                    time.sleep(0.01)
                else:
                    self.fail(f"child {child} was not terminated by group cleanup")


if __name__ == "__main__":
    unittest.main()
