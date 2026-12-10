"""CLI contract tests using fast substitutes for the server, CUDA and FFmpeg."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from vo_cli import cli
from vo_cli._io import OutputWriter, SignalLatch, json_line
from vo_core import diagnostics, encoders, jobs, probe, storage


HERE = Path(__file__).resolve().parent
UUID = 'GPU-01234567-89ab-cdef-0123-456789abcdef'
OTHER_UUID = 'GPU-01234567-89ab-cdef-0123-456789abcdee'


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix='cli-fixture-', dir=HERE)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'sample.mp4'
        self.source.write_bytes(b'only a mocked source')
        self.dest = self.root / 'new-output'
        self.tools = encoders.Toolchain(str(self.root / 'ffmpeg'), str(self.root / 'ffprobe'), 'ffmpeg v', 'ffprobe v')
        self.setup_tools = self.start_patch(patch.object(cli, '_toolchain', return_value=self.tools))
        if sys.platform == 'win32':
            self.start_patch(patch.object(cli.process, 'ProcessRunner', return_value=MagicMock()))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        rc = cli.main(list(argv), stdout=out, stderr=err)
        return rc, [json.loads(row) for row in out.getvalue().splitlines()], err.getvalue()

    def batch_args(self, command):
        return (command, '--input', str(self.source), '--output-dir', str(self.dest), '--min-height', '0')

    def test_plan_does_not_write_or_start_worker(self):
        preview = probe.QueuePreview(str(self.source), disk_ok=False, disk_reason='blocked')
        with (patch.object(cli.probe, 'prepare_queue', return_value=probe.QueuePreparation(str(self.source), 1)) as prepare,
              patch.object(cli.probe, 'build_preview', return_value=preview),
              patch.object(cli, '_load_worker') as load_worker):
            code, rows, _ = self.run_cli(*self.batch_args('plan'), '--json')
        self.assertEqual(code, 4)
        self.assertEqual(rows[0]['schema_version'], 1)
        self.assertFalse(rows[0]['disk_ok'])
        self.assertEqual(prepare.call_args.kwargs['output_dir'], str(self.dest))
        self.assertFalse(self.dest.exists())
        load_worker.assert_not_called()

    def test_profiles_and_device_flags_fail_before_work(self):
        for args in [('--gpu', UUID), ('--jobs', '2'), ('--encoder', 'hevc_nvenc'),
                     ('--encoder', 'hevc_nvenc', '--gpu', UUID, '--gpu', UUID, '--jobs', '2'),
                     ('--bitrate', '45', '--crf', '23'), ('--min-bitrate', '15', '--max-bitrate', '10')]:
            with self.subTest(args=args):
                code, rows, error = self.run_cli(*self.batch_args('convert'), '--jsonl', *args)
                self.assertEqual((code, rows), (2, []))
                self.assertTrue(error)
        self.setup_tools.assert_not_called()

    def test_doctor_distinguishes_encoder_and_gpu_inventory(self):
        with (patch.object(encoders, 'available_encoder_names', return_value={'libx265', 'hevc_nvenc'}),
              patch.object(cli, '_inventory', side_effect=cli.CliError(3, 'no nvidia-smi'))):
            code, rows, _ = self.run_cli('doctor', '--json')
            self.assertEqual((code, rows[0]['nvidia']['available']), (0, False))
            self.assertTrue(rows[0]['encoders']['hevc_nvenc'])
            code, rows, _ = self.run_cli('doctor', '--json', '--encoder', 'hevc_nvenc')
            self.assertEqual((code, rows[0]['exit_code']), (3, 3))

    def test_container_probe_requests_validation_and_gpu_identity(self):
        self.dest.mkdir()
        binding = SimpleNamespace(uuid=UUID, device=SimpleNamespace(driver_version='driver'))
        result = diagnostics.DiagnosticResult('hevc_nvenc', 'hevc', 'ok', frames=6, device_uuid=UUID)
        with (patch.object(cli, '_bind_gpu', return_value=binding),
              patch.object(storage, 'check_destination_policy', return_value=None),
              patch.object(diagnostics, 'run_probe', return_value=result) as run_probe):
            args = ('diagnose', '--input', str(self.source), '--encoder', 'hevc_nvenc', '--gpu', UUID, '--json')
            code, rows, _ = self.run_cli(*args, '--output-dir', str(self.dest))
            self.assertEqual((code, rows[0]['ok'], rows[0]['gpu_uuid']), (0, True, UUID))
            self.assertTrue(run_probe.call_args.kwargs['verify_container'])
            self.assertIs(run_probe.call_args.kwargs['gpu_binding'], binding)
            result.device_uuid = OTHER_UUID
            code, rows, _ = self.run_cli(*args, '--quick')
            self.assertEqual((code, rows[0]['ok']), (4, False))
            self.assertIsNone(run_probe.call_args.kwargs['output_dir'])
            self.assertEqual(run_probe.call_args.kwargs['profile'].sink, 'null')
            result.device_uuid, result.frames = UUID, 0
            code, rows, _ = self.run_cli(*args, '--quick')
            self.assertEqual((code, rows[0]['ok']), (4, False))

    def worker(self, ctx, _runner, *, tools, gate, bindings, preflight):
        self.assertIs(tools, self.tools)
        self.assertEqual((ctx.spec.output_dir, ctx.spec.cleanup_source), (str(self.dest), False))
        self.assertEqual(bindings, ())
        source = str(self.source)
        final = str(self.dest / 'sample_hevc.mp4')
        ctx.emit(jobs.PHASE_ENCODING, kind='file_start', source=source, gpu_uuid=None)
        for frames in range(12):
            ctx.emit(jobs.PHASE_ENCODING, kind='metrics', source=source, frames=frames, fps=float('nan'))
        ctx.emit(jobs.PHASE_ENCODING, kind='file_finished', source=source, file=final, result='converted')
        return storage.JobSummary(converted=[final])

    def test_jsonl_event_contract_and_independent_report(self):
        with (patch.object(cli, '_load_worker', return_value=self.worker),
              patch.object(storage, 'publish_report_no_replace', return_value=storage.PublishResult(True, None)) as write):
            code, rows, stderr = self.run_cli(*self.batch_args('convert'), '--jsonl', '--report', str(self.root / 'summary.json'))
        self.assertEqual((code, stderr), (0, ''))
        self.assertEqual([row['event'] for row in rows], ['started', 'file_started', 'progress', 'file_finished', 'summary'])
        self.assertEqual([row['seq'] for row in rows], sorted({row['seq'] for row in rows}))
        self.assertEqual(len({row['job_id'] for row in rows}), 1)
        self.assertTrue(all(row['schema_version'] == 1 for row in rows))
        self.assertEqual((rows[2]['role'], rows[2]['fps'], rows[3]['status']), ('source', None, 'converted'))
        self.assertEqual((rows[-1]['converted'], rows[-1]['failed'], rows[-1]['exit_code']), (1, 0, 0))
        self.assertEqual(json.loads(write.call_args.args[1]), rows[-1])
        self.assertEqual(write.call_args.kwargs['output_dir'], str(self.root))

    def test_environment_error_is_exit_3_and_has_structured_terminal(self):
        self.setup_tools.side_effect = cli.CliError(3, 'FFmpeg missing')
        with patch.object(cli, '_load_worker', return_value=MagicMock()) as load_worker:
            code, rows, _ = self.run_cli(*self.batch_args('convert'), '--jsonl')
        self.assertEqual((code, rows[-1]['exit_code'], rows[-1]['status']), (3, 3, 'error'))
        self.assertIn('FFmpeg missing', rows[-1]['error'])
        load_worker.return_value.assert_not_called()

    def test_report_failure_does_not_change_conversion_counts(self):
        report = self.root / 'existing.json'
        report.write_bytes(b'sentinel')
        with (patch.object(cli, '_load_worker', return_value=self.worker),
              patch.object(storage, 'publish_report_no_replace',
                           return_value=storage.PublishResult(False, str(report), 'exists'))):
            code, rows, _ = self.run_cli(*self.batch_args('convert'), '--jsonl', '--report', str(report))
        self.assertEqual((code, rows[-1]['exit_code'], rows[-1]['converted']), (4, 4, 1))
        self.assertEqual(rows[-1]['report_error'], 'exists')
        self.assertEqual(report.read_bytes(), b'sentinel')

    def test_signal_cancels_gate_and_worker_before_report(self):
        latch = SignalLatch()
        observations = []

        def worker(ctx, _runner, *, gate, **_kwargs):
            latch.capture(signal.SIGTERM, None)
            if not ctx.cancel.wait(2):
                raise RuntimeError('test worker did not receive cancellation')
            observations.append(gate.cancel_requested)
            return storage.JobSummary(cancelled=[str(self.source)])

        with (patch.object(cli, 'SignalLatch', return_value=latch),
              patch.object(cli, '_load_worker', return_value=worker),
              patch.object(storage, 'publish_report_no_replace', return_value=storage.PublishResult(True, None)) as write):
            code, rows, _ = self.run_cli(*self.batch_args('convert'), '--jsonl', '--report', str(self.root / 'run.json'))
        self.assertEqual(observations, [True])
        self.assertEqual((code, rows[-1]['status'], rows[-1]['cancelled']), (143, 'cancelled', 1))
        self.assertEqual(json.loads(write.call_args.args[1]), rows[-1])


class OutputTests(unittest.TestCase):
    def test_first_signal_and_finite_json(self):
        latch = SignalLatch()
        latch.capture(signal.SIGTERM, None)
        latch.capture(signal.SIGINT, None)
        self.assertEqual(latch.signum, signal.SIGTERM)
        bad_filename = 'clip-\udcff.mp4'
        self.assertEqual(json.loads(json_line({'name': bad_filename}))['name'], bad_filename)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'POSIX pipe nonblocking I/O')
    def test_reader_closed_or_blocked(self):
        for close_reader in (True, False):
            with self.subTest(close_reader=close_reader):
                rfd, wfd = os.pipe()
                if close_reader:
                    os.close(rfd)
                    rfd = None
                clock_value = [0.0]
                try:
                    with os.fdopen(wfd, 'w', encoding='utf-8') as output:
                        writer = OutputWriter(output, clock=lambda: clock_value[0], stall_seconds=1)
                        try:
                            writer.enqueue(b'x' * 128 * 1024)
                            clock_value[0] = 2.0
                            writer.pump()
                            self.assertIsNotNone(writer.error)
                            self.assertFalse(writer.pending)
                        finally:
                            writer.close()
                finally:
                    if rfd is not None:
                        os.close(rfd)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'POSIX pipe nonblocking I/O')
    def test_broken_stdout_stops_worker_and_writes_report(self):
        rfd, wfd = os.pipe()
        registered = threading.Event()

        def worker(ctx, _runner, **_kwargs):
            os.close(rfd)
            ctx.emit(jobs.PHASE_ENCODING, kind='file_start', source='sample.mp4')
            if ctx.cancel.wait(2):
                registered.set()
            return storage.JobSummary(cancelled=['sample.mp4'])

        with TemporaryDirectory(prefix='cli-pipe-fixture-', dir=HERE) as tmp:
            root = Path(tmp)
            source = root / 'sample.mp4'
            source.touch()
            report = root / 'report.json'
            with (os.fdopen(wfd, 'w', encoding='utf-8') as out,
                  patch.object(cli, '_toolchain', return_value=MagicMock()),
                  patch.object(cli, '_load_worker', return_value=worker),
                  patch.object(storage, 'publish_report_no_replace', return_value=storage.PublishResult(True, None)) as write):
                rc = cli.main(['convert', '--input', str(source), '--output-dir', str(root / 'dest'),
                               '--jsonl', '--report', str(report)], stdout=out, stderr=io.StringIO())
        self.assertEqual(rc, 4)
        self.assertTrue(registered.is_set())
        self.assertEqual(json.loads(write.call_args.args[1])['exit_code'], 4)


    @unittest.skipUnless(sys.platform.startswith('linux'), 'POSIX pipe and signal delivery')
    def test_full_stderr_does_not_block_runner_cancel_or_report(self):
        # Start a fresh CLI via its real entry point (Loguru setup is standalone-only).
        child = r'''
import runpy, sys
from pathlib import Path
from unittest.mock import patch
from loguru import logger
from vo_cli import cli
from vo_core import encoders, process, storage

source, report, ready = sys.argv[1:4]

def worker(ctx, runner, **kwargs):
    target = "import time; print('frame=1\\nfps=1.0\\nprogress=continue', flush=True); time.sleep(7)"
    def on_progress(*_):
        logger.info("ffmpeg has emitted first frame")
        Path(ready).touch()
    result = runner.run(process.ProcessRequest((sys.executable, "-c", target), deadline_seconds=8),
                        cancel=ctx.cancel, on_progress=on_progress)
    if not result.cancelled or not kwargs['gate'].cancel_requested:
        raise RuntimeError('missing cancellation of the real runner')
    return storage.JobSummary(cancelled=[source])

def report_writer(final, data, **kwargs):
    Path(final).write_bytes(data)
    return storage.PublishResult(True, final)

sys.argv = ["vo_cli", "convert", "--input", source, "--output-dir", str(Path(source).parent / 'dest'),
            "--report", report, "--jsonl"]
with patch.object(cli, '_toolchain', return_value=encoders.Toolchain('', '', '', '')), \
     patch.object(cli, '_load_worker', return_value=worker), \
     patch.object(storage, 'publish_report_no_replace', side_effect=report_writer):
    runpy.run_module('vo_cli', run_name='__main__', alter_sys=True)
'''
        rfd, wfd = os.pipe()
        proc = None
        try:
            os.set_blocking(wfd, False)
            while True:
                try:
                    os.write(wfd, b'x' * 4096)
                except BlockingIOError:
                    break
            os.set_blocking(wfd, True)
            with TemporaryDirectory(prefix='cli-stderr-fixture-', dir=HERE) as tmp:
                root = Path(tmp)
                source, report, ready = (root / name for name in ('clip.mp4', 'report.json', 'ready'))
                source.touch()
                proc = subprocess.Popen([sys.executable, '-c', child, str(source), str(report), str(ready)],
                                        stdout=subprocess.PIPE, stderr=wfd)
                end = time.monotonic() + 4
                while not ready.exists() and proc.poll() is None and time.monotonic() < end:
                    time.sleep(0.01)
                self.assertTrue(ready.exists(), 'полный stderr заблокировал callback ProcessRunner')
                proc.send_signal(signal.SIGTERM)
                output, _ = proc.communicate(timeout=4)
                self.assertEqual(proc.returncode, 143, output)
                summary = json.loads(report.read_bytes())
                self.assertEqual(summary, json.loads(output.splitlines()[-1]))
                self.assertEqual((summary['status'], summary['cancelled']), ('cancelled', 1))
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate(timeout=4)
            os.close(wfd)
            os.close(rfd)


if __name__ == '__main__':
    unittest.main()
