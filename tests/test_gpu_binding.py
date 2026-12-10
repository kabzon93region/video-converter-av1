"""L05: проверяем fail-closed привязку и пробы без физического GPU."""
from __future__ import annotations

import ctypes
import io
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from uuid import UUID

from vo_core import devices, diagnostics, encoders, process, storage, validation

A = "GPU-01234567-1234-4321-9abc-0123456789ab"
B = "GPU-fedcba98-4321-1234-abcd-abcdef012345"
MIG = "aaaaaaaa-1234-5678-9876-0123456789ab"
CARD_A = devices.GpuDevice(8, A, "00000000:08:00.0", "NVIDIA CMP 40HX", "580.01", 8192)
CARD_B = devices.GpuDevice(0, B, "00000000:01:00.0", "NVIDIA CMP 40HX", "580.01", 8192)


def _completed(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class DeviceTest(unittest.TestCase):
    def test_inventory_uses_absolute_argv_parses_and_preserves_indices(self):
        data = ('8, ' + A + ', 00000000:08:00.0, "CMP, 40HX", 580.01, 8192\n'
                '0, ' + B + ', 0000:01:00.0, NVIDIA CMP 40HX, 580.01, [N/A]\n')
        binary = os.path.abspath("nvidia-smi")
        with mock.patch.object(devices, "_nvidia_smi", return_value=binary), \
                mock.patch.object(devices, "_run_command", return_value=_completed(data)) as cmd:
            cards = devices.inventory(timeout=1.25)
        self.assertEqual([(p.index, p.uuid, p.memory_total_mib) for p in cards],
                         [(8, A, 8192), (0, B, None)])
        self.assertEqual(cards[0].name, "CMP, 40HX")
        self.assertEqual(cmd.call_args.args[0], (
            binary, "--query-gpu=index,uuid,pci.bus_id,name,driver_version,memory.total",
            "--format=csv,noheader,nounits"))
        self.assertEqual(cmd.call_args.kwargs["timeout"], 1.25)
        self.assertEqual(cmd.call_args.kwargs["env"], os.environ.copy())

    def test_inventory_invalid_duplicate_and_timeout_fail_closed(self):
        line = f"8, {A}, 0000:08:00.0, CMP 40HX, 580.01, 8192\n"
        with mock.patch.object(devices, "_nvidia_smi", return_value="/some/nvidia-smi"):
            for data in (line * 2, line.replace("580.01", ""), line.replace(A, "GPU-01")):
                with self.subTest(data=data), mock.patch.object(devices, "_run_command",
                                                                return_value=_completed(data)):
                    with self.assertRaises(devices.DeviceError) as caught:
                        devices.inventory()
                    self.assertEqual(caught.exception.code, "inventory_invalid")
            # Legacy subprocess.run is still used on non-Linux systems.
            with mock.patch.object(devices, "_is_linux", return_value=False), \
                    mock.patch.object(devices.subprocess, "run",
                                      side_effect=subprocess.TimeoutExpired([], 5.0)):
                with self.assertRaises(devices.DeviceError) as caught:
                    devices.inventory()
                self.assertEqual(caught.exception.code, "inventory_timeout")

    def test_driver_helper_cannot_return_duplicate_or_ambiguous_uuid(self):
        for response in ('["' + A[4:] + '","' + A[4:] + '"]', '[42]', '{}', 'not-json'):
            with self.subTest(response=response), mock.patch.object(
                    devices, "_run_command", return_value=_completed(response)) as run:
                with self.assertRaises(devices.DeviceError) as caught:
                    devices._cuda_visible_uuids({"CUDA_VISIBLE_DEVICES": A}, 1.0)
                self.assertEqual(caught.exception.code, "cuda_invalid")
                self.assertEqual(run.call_args.args[0][1], "-I")
                self.assertEqual(run.call_args.kwargs["env"], {"CUDA_VISIBLE_DEVICES": A})

    def test_cuda_v2_helper_preserves_uuid_bytes_and_ordinal_mapping(self):
        lib = mock.MagicMock()
        lib.cuInit.return_value = 0

        def set_int(pointer, value):
            ctypes.cast(pointer, ctypes.POINTER(ctypes.c_int)).contents.value = value
            return 0

        def set_uuid(pointer, handle):
            value = UUID({3: B[4:], 5: A[4:]}[handle])
            ctypes.cast(pointer, ctypes.POINTER(devices._CuUuid)).contents.bytes[:] = value.bytes
            return 0

        lib.cuDeviceGetCount.side_effect = lambda pointer: set_int(pointer, 2)
        lib.cuDeviceGet.side_effect = lambda pointer, ordinal: set_int(pointer, (3, 5)[ordinal])
        lib.cuDeviceGetUuid_v2.side_effect = set_uuid
        with mock.patch.object(devices.ctypes, "CDLL", return_value=lib) as load:
            self.assertEqual(devices._driver_uuids(), (B[4:], A[4:]))
        load.assert_called_once_with("libcuda.so.1")
        lib.cuDeviceGetUuid.assert_not_called()

    def test_older_cuda_abi_is_rejected_instead_of_returning_ambiguous_parent_uuid(self):
        lib = mock.Mock(spec=("cuInit", "cuDeviceGetCount", "cuDeviceGet", "cuDeviceGetUuid"))
        with mock.patch.object(devices.ctypes, "CDLL", return_value=lib), \
                mock.patch.object(devices.sys, "stderr", new_callable=io.StringIO) as err:
            self.assertEqual(devices._probe_main(), 1)
        self.assertIn("cuDeviceGetUuid_v2", err.getvalue())
        lib.cuDeviceGetUuid.assert_not_called()

    def test_binding_narrows_with_verified_physical_uuid_without_mutating_process_env(self):
        with mock.patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "1", "CUDA_DEVICE_ORDER": "PCI_BUS_ID"}), \
                mock.patch.object(devices, "_is_linux", return_value=True), \
                mock.patch.object(devices, "inventory", return_value=(CARD_B, CARD_A)), \
                mock.patch.object(devices, "_cuda_visible_uuids", side_effect=[(A[4:],), (A[4:],)]) as cuda:
            binding = devices.bind_gpu(A.lower(), timeout=1.0)
            self.assertEqual(binding.device, CARD_A)
            self.assertEqual(binding.uuid, A)
            self.assertEqual(binding.env, {"CUDA_VISIBLE_DEVICES": A})
            self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "1")
            original, narrowed = [call.args[0] for call in cuda.call_args_list]
            self.assertEqual(original["CUDA_VISIBLE_DEVICES"], "1")
            self.assertEqual(narrowed, {**original, "CUDA_VISIBLE_DEVICES": A})
            self.assertEqual(narrowed["CUDA_DEVICE_ORDER"], "PCI_BUS_ID")
            os.environ["CUDA_VISIBLE_DEVICES"] = B
            with self.assertRaises(devices.DeviceError) as caught:
                _ = binding.env
            self.assertEqual(caught.exception.code, "binding_stale")

    def test_inherited_visibility_cannot_be_widened_to_missing_or_mig_device(self):
        for visible in ((B[4:],), (MIG,), ()):
            with self.subTest(visible=visible), mock.patch.object(devices, "_is_linux", return_value=True), \
                    mock.patch.object(devices, "inventory", return_value=(CARD_A, CARD_B)), \
                    mock.patch.object(devices, "_cuda_visible_uuids", return_value=visible) as cuda:
                with self.assertRaises(devices.DeviceError) as caught:
                    devices.bind_gpu(A)
                self.assertEqual(caught.exception.code, "device_not_visible")
                cuda.assert_called_once()  # Даже не пробует расширить исходную маску.

    def test_narrowed_mask_requires_exactly_the_requested_uuid(self):
        for narrowed in ((B[4:],), (A[4:], B[4:]), ()):
            with self.subTest(narrowed=narrowed), mock.patch.object(devices, "_is_linux", return_value=True), \
                    mock.patch.object(devices, "inventory", return_value=(CARD_A, CARD_B)), \
                    mock.patch.object(devices, "_cuda_visible_uuids", side_effect=[(A[4:], B[4:]), narrowed]):
                with self.assertRaises(devices.DeviceError) as caught:
                    devices.bind_gpu(A)
                self.assertEqual(caught.exception.code, "binding_mismatch")

    def test_indices_mig_and_uuid_prefix_are_not_accepted(self):
        for value in ("0", "GPU-01234567", "MIG-" + A[4:]):
            with self.subTest(value=value), mock.patch.object(devices, "inventory") as inventory:
                with self.assertRaises(devices.DeviceError) as caught:
                    devices.bind_gpu(value)
                self.assertEqual(caught.exception.code, "invalid_uuid")
                inventory.assert_not_called()


class FakeRunner:
    def __init__(self, *, frames=36, fps=24.0, rc=0, elapsed=1.5, stopped_reason="", cancel=None):
        self.frames = frames
        self.fps = fps
        self.rc = rc
        self.elapsed = elapsed
        self.stopped_reason = stopped_reason
        self.cancel = cancel
        self.requests = []

    def run(self, request, *, on_progress=None, **_kwargs):
        self.requests.append(request)
        if request.argv[-1] != "-":
            Path(request.argv[-1]).write_bytes(b"test mock container bytes")
        if on_progress:
            on_progress(self.frames, self.fps)
        if self.cancel is not None:
            self.cancel.set()
        return process.ProcessResult(rc=self.rc, normalized_rc=self.rc, frames=self.frames,
                                     elapsed=self.elapsed, stopped_reason=self.stopped_reason)


class ProbeTest(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        self.source = self.root / "source.mp4"
        self.source.write_bytes(b"source mock bytes")
        binary = self.root / "ffmpeg"
        binary.touch()
        self.tools = encoders.Toolchain(str(binary), str(self.root / "ffprobe"), "test ffmpeg", "test ffprobe")
        self.binding = devices.GpuBinding(CARD_A, devices._gpu_env_stamp(os.environ))
        self.fakebox = self.root / "scratch" / "part.mp4"
        self.facts = validation.MediaFacts(
            format_name="mov,mp4", video_codec="av1", width=7680, height=3840,
            pix_fmt="yuv420p10le", bit_depth=10, duration=123, audio_streams=1,
            audio_codecs=("aac",),
        )
        patcher = mock.patch.object(encoders, "verify_encoder_available")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _probe(self, runner, *, profile=None, binding=True, **kwargs):
        return diagnostics.run_probe(self.tools, "hevc_nvenc", str(self.source), runner=runner,
                                     profile=profile or diagnostics.profile_for("hevc_nvenc", sink="null"),
                                     gpu_binding=self.binding if binding else None, **kwargs)

    def test_null_probe_pins_child_uuid_requires_frames_and_has_no_output_or_audio(self):
        with mock.patch("sys.platform", "linux"), mock.patch.object(storage, "open_linux_destination") as dst:
            runner = FakeRunner()
            result = self._probe(runner)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.device_uuid, A)
        self.assertEqual(result.frames, 36)
        request, = runner.requests
        self.assertEqual(request.env, {"CUDA_VISIBLE_DEVICES": A})
        self.assertEqual(request.argv[request.argv.index("-gpu") + 1], "0")
        self.assertEqual(request.argv[request.argv.index("-c:v") + 1], "hevc_nvenc")
        self.assertEqual(request.argv[-3:], ("-f", "null", "-"))
        self.assertNotIn("0:a?", request.argv)
        self.assertNotIn("-hwaccel", request.argv)
        dst.assert_not_called()

    def test_unbound_linux_status_and_failure_do_not_fallback_or_lose_uuid(self):
        with mock.patch("sys.platform", "linux"):
            runner = FakeRunner()
            blocked = self._probe(runner, binding=False)
            self.assertEqual(blocked.status, "unavailable")
            self.assertEqual(runner.requests, [])
            with self.assertRaisesRegex(encoders.EncoderError, "UUID"):
                encoders.build_ffmpeg_command(self.tools, str(self.source), str(self.fakebox),
                                              encoder="hevc_nvenc", preset="p4", crf=28)
            for runner in (FakeRunner(frames=0, fps=75), FakeRunner(rc=1),
                           FakeRunner(stopped_reason="disk failure")):
                with self.subTest(runner=runner):
                    result = self._probe(runner)
                    self.assertFalse(result.ok)
                    self.assertEqual(result.device_uuid, A)
                    self.assertEqual(len(runner.requests), 1)
                    self.assertIn("hevc_nvenc", runner.requests[0].argv)
                    self.assertNotIn("libx265", runner.requests[0].argv)

    def test_explicit_slow_gpu_is_still_available(self):
        with mock.patch("sys.platform", "linux"):
            report = self._probe(FakeRunner(frames=3, fps=0.3, elapsed=10))
        self.assertTrue(report.ok, report.detail)
        self.assertIn("скорость низкая", report.detail)

    def test_cancel_after_frame_is_not_success(self):
        cancel = threading.Event()
        with mock.patch("sys.platform", "linux"):
            result = self._probe(FakeRunner(cancel=cancel), cancel=cancel)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.device_uuid, A)

    def test_cache_varies_with_physical_uuid_and_bitrate(self):
        runner = FakeRunner()
        cache = diagnostics.DiagnosticsCache()
        profile = diagnostics.DiagnosticProfile(sink="null", bitrate_mbps=17)
        with mock.patch("sys.platform", "linux"):
            self.assertFalse(self._probe(runner, profile=profile, cache=cache).cached)
            self.assertTrue(self._probe(runner, profile=profile, cache=cache).cached)
            self.assertFalse(self._probe(runner, profile=diagnostics.DiagnosticProfile(
                sink="null", bitrate_mbps=25), cache=cache).cached)
            self.binding = devices.GpuBinding(CARD_B, devices._gpu_env_stamp(os.environ))
            other = self._probe(runner, profile=profile, cache=cache)
        self.assertFalse(other.cached)
        self.assertEqual(other.device_uuid, B)
        self.assertEqual(len(runner.requests), 3)

    def _container_probe(self, *, accepted, cpu=False):
        sentinel = self.root / ".vo-diag.mp4"
        sentinel.write_bytes(b"NEVER REPLACE")
        scratch = mock.MagicMock()
        scratch.path = str(self.fakebox)
        scratch.writer_target.return_value = (str(self.fakebox), ())
        scratch.reader_target.return_value = (str(self.fakebox), ())
        scratch.observe_writer.return_value = 6
        scratch.cleanup_error = ""
        scratch.seal.side_effect = lambda: self.fakebox.stat().st_size
        dest = mock.MagicMock()
        dest.free_bytes.return_value = storage.DEFAULT_RESERVE_BYTES + 1024 * 1024 * 1024

        @contextmanager
        def owned_scratch():
            self.fakebox.parent.mkdir()
            try:
                yield scratch
            finally:
                if self.fakebox.is_file():
                    self.fakebox.unlink()
                self.fakebox.parent.rmdir()

        dest.create_scratch.side_effect = owned_scratch
        runner = FakeRunner()
        profile = diagnostics.DiagnosticProfile(sink="container", duration=5, input_seek=120)

        def verify(path, expected, **kwargs):
            self.assertEqual(Path(path), self.fakebox)
            self.assertTrue(self.fakebox.is_file(), "образец удалён до проверки")
            self.assertEqual(scratch.seal.call_count, 1)
            self.assertEqual((expected.codec, expected.width, expected.height, expected.bit_depth, expected.duration),
                             ("hevc", 7680, 3840, 10, 3))
            self.assertTrue(kwargs["decode_check"])
            return validation.ValidationResult(accepted, [], "битность результата 8 вместо 10" if not accepted else "")

        with mock.patch("sys.platform", "linux"), \
                mock.patch.object(storage, "open_linux_destination") as open_dest, \
                mock.patch.object(validation, "probe_media_file", return_value=self.facts), \
                mock.patch.object(validation, "validate_output", side_effect=verify) as validate:
            open_dest.return_value.__enter__.return_value = dest
            if cpu:
                result = diagnostics.run_probe(self.tools, "libx265", str(self.source), runner=runner,
                                               profile=profile, output_dir=str(self.root), verify_container=True)
            else:
                result = self._probe(runner, profile=profile, output_dir=str(self.root))
        validate.assert_called_once()
        open_dest.assert_called_once_with(str(sentinel), output_dir=str(self.root), create=True)
        self.assertEqual(sentinel.read_bytes(), b"NEVER REPLACE")
        self.assertFalse(self.fakebox.exists())
        self.assertEqual(scratch.seal.call_count, 2 if accepted else 1)
        request, = runner.requests
        self.assertEqual(request.argv[request.argv.index("-fs") + 1], str(diagnostics.DIAG_MAX_OUTPUT_BYTES))
        self.assertIn("0:a?", request.argv)
        return result

    def test_valid_container_reads_then_removes_only_owned_linux_scratch(self):
        report = self._container_probe(accepted=True)
        self.assertTrue(report.ok, report.detail)
        self.assertEqual(report.device_uuid, A)

    def test_invalid_container_never_reports_pass_even_when_ffmpeg_has_frames(self):
        report = self._container_probe(accepted=False)
        self.assertFalse(report.ok)
        self.assertEqual(report.device_uuid, A)
        self.assertIn("битность", report.detail)

    def test_cpu_can_request_strict_container_validation(self):
        report = self._container_probe(accepted=False, cpu=True)
        self.assertFalse(report.ok)
        self.assertIn("битность", report.detail)

    @unittest.skipUnless(sys.platform.startswith("linux"), "реальные POSIX-пути scratch")
    def test_native_linux_owned_scratch_keeps_existing_file_untouched(self):
        sentinel = self.root / ".vo-diag.mp4"
        sentinel.write_bytes(b"NEVER REPLACE")
        try:
            with storage.open_linux_destination(str(sentinel), output_dir=str(self.root), create=True):
                pass
        except (OSError, storage.StorageError) as ex:
            self.skipTest(f"для native storage-теста нужен управляемый локальный TMPDIR: {ex}")
        runner = FakeRunner()
        with mock.patch.object(validation, "probe_media_file", return_value=self.facts), \
                mock.patch.object(validation, "validate_output", return_value=validation.ValidationResult(True)):
            result = self._probe(runner, profile=diagnostics.DiagnosticProfile(sink="container", duration=1),
                                 output_dir=str(self.root))
        self.assertTrue(result.ok, result.detail)
        output = Path(runner.requests[0].argv[-1])
        self.assertEqual(output.parent.parent, Path('/proc/self/fd'))
        self.assertEqual(runner.requests[0].pass_fds, (int(output.parent.name),))
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name.startswith('.vo-')),
                         [sentinel.name])
        self.assertEqual(sentinel.read_bytes(), b"NEVER REPLACE")

    def test_windows_nvenc_keeps_default_selection_without_linux_context(self):
        runner = FakeRunner()
        with mock.patch("sys.platform", "win32"):
            result = self._probe(runner, binding=False)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.device_uuid, "")
        request, = runner.requests
        self.assertIsNone(request.env)
        self.assertNotIn("-gpu", request.argv)
        self.assertNotIn("-fs", request.argv)


if __name__ == "__main__":
    unittest.main()
