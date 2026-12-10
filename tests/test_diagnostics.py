"""V07: диагностика энкодеров — пробы, кэш, отчёт, отсутствие чужих файлов."""

from __future__ import annotations

import os
import shutil
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import support  # noqa: E402
from vo_core import diagnostics, encoders, process  # noqa: E402


def _tools():
    candidates = [os.environ.get("VO_FFMPEG_DIR"), "C:\\ffmpeg\\bin"]
    for candidate in candidates:
        if candidate and os.path.isdir(candidate):
            try:
                return encoders.discover_toolchain(explicit_dir=candidate)
            except encoders.ToolError:
                continue
    try:
        return encoders.discover_toolchain()
    except encoders.ToolError as ex:  # pragma: no cover
        raise unittest.SkipTest(f"FFmpeg/ffprobe недоступны: {ex}")


class FakeRunner:
    def __init__(self, *, create=True, rc=0, timed_out=False, cancelled=False):
        self.create = create
        self.rc = rc
        self.timed_out = timed_out
        self.cancelled = cancelled
        self.requests = []

    def run(self, request, cancel=None, on_progress=None):
        self.requests.append(request)
        if on_progress:
            on_progress(10, 25.0)
        if self.create and "-f" not in request.argv or (self.create and "null" not in request.argv):
            target = request.argv[-1]
            if target not in ("-", "NUL"):
                Path(target).write_bytes(b"diagnostic" * 100)
        return process.ProcessResult(
            rc=self.rc, normalized_rc=self.rc, cancelled=self.cancelled,
            timed_out=self.timed_out, frames=10, elapsed=1.0,
            stderr_tail="fake error" if self.rc else "",
        )


class DiagnosticsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = _tools()

    def setUp(self):
        self.work = support.new_work_dir("diagnostics")
        support.ensure_fixtures()
        self.source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.source)
        patcher = mock.patch.object(encoders, "verify_encoder_available", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_null_sink_has_no_file_and_reports_ok(self):
        runner = FakeRunner(create=False)
        result = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=runner,
            profile=diagnostics.DiagnosticProfile(sink="null", duration=1.0),
        )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.fps, 25.0)
        joined = " ".join(runner.requests[0].argv)
        self.assertIn("-f null -", joined)
        self.assertFalse(any(item.name.startswith(".vo-diag-") for item in self.work.iterdir()))

    def test_container_file_is_removed_and_foreign_file_untouched(self):
        foreign = self.work / ".vo-diag-foreign.mkv"
        foreign.write_bytes(b"KEEP")
        runner = FakeRunner(create=True)
        result = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=runner,
            output_dir=str(self.work),
            profile=diagnostics.DiagnosticProfile(sink="container", duration=1.0),
        )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(foreign.read_bytes(), b"KEEP", "чужой файл изменён/удалён")
        self.assertFalse(any(item.name.startswith(".vo-diag-") and item != foreign
                             for item in self.work.iterdir()))

    def test_timeout_and_error_are_not_success(self):
        timeout = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=FakeRunner(timed_out=True),
            profile=diagnostics.DiagnosticProfile(sink="null"),
        )
        self.assertEqual(timeout.status, "timeout")
        error = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=FakeRunner(rc=1),
            profile=diagnostics.DiagnosticProfile(sink="null"),
        )
        self.assertEqual(error.status, "error")
        self.assertIsNone(diagnostics.select_best([timeout, error]))

    def test_cache_hit_and_invalidation_by_profile_or_source(self):
        cache = diagnostics.DiagnosticsCache()
        profile = diagnostics.DiagnosticProfile(sink="null")
        runner = FakeRunner(create=False)
        first = diagnostics.run_probe(self.tools, "libx264", str(self.source),
                                      runner=runner, profile=profile, cache=cache)
        second = diagnostics.run_probe(self.tools, "libx264", str(self.source),
                                       runner=runner, profile=profile, cache=cache)
        self.assertFalse(first.cached)
        self.assertTrue(second.cached)
        changed = diagnostics.DiagnosticProfile(sink="null", duration=2.0)
        third = diagnostics.run_probe(self.tools, "libx264", str(self.source),
                                      runner=runner, profile=changed, cache=cache)
        self.assertFalse(third.cached, "смена профиля должна инвалидировать кэш")
        stat = os.stat(self.source)
        os.utime(str(self.source), (stat.st_atime, stat.st_mtime + 10))
        fourth = diagnostics.run_probe(self.tools, "libx264", str(self.source),
                                       runner=runner, profile=profile, cache=cache)
        self.assertFalse(fourth.cached, "изменение файла должно инвалидировать кэш")

    def test_error_and_cancel_are_not_cached(self):
        cache = diagnostics.DiagnosticsCache()
        profile = diagnostics.DiagnosticProfile(sink="null")
        cancel = threading.Event()
        cancel.set()
        cancelled = diagnostics.run_probe(
            self.tools, "libx264", str(self.source),
            runner=FakeRunner(create=False, cancelled=True),
            profile=profile, cache=cache, cancel=cancel,
        )
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(len(cache), 0)
        error = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=FakeRunner(rc=1),
            profile=profile, cache=cache,
        )
        self.assertEqual(error.status, "error")
        self.assertEqual(len(cache), 0)
        runner = FakeRunner(create=False)
        again = diagnostics.run_probe(self.tools, "libx264", str(self.source),
                                      runner=runner, profile=profile, cache=cache)
        self.assertEqual(again.status, "ok")
        self.assertEqual(len(runner.requests), 1, "после ошибки проба должна выполняться заново")

    def test_cache_key_includes_tools_versions_and_device(self):
        cache = diagnostics.DiagnosticsCache()
        profile = diagnostics.DiagnosticProfile(sink="null")
        key1 = cache.key(self.tools, "libx264", str(self.source), profile, "")
        key2 = cache.key(self.tools, "libx264", str(self.source), profile, "gpu-1")
        key3 = cache.key(encoders.Toolchain(self.tools.ffmpeg, self.tools.ffprobe,
                                            "v-different", self.tools.ffprobe_version),
                         "libx264", str(self.source), profile, "")
        self.assertNotEqual(key1, key2)
        self.assertNotEqual(key1, key3)

    def test_container_name_collision_does_not_delete_foreign_file(self):
        foreign_name = self.work / ".vo-diag-foreign0.mkv"
        foreign_name.write_bytes(b"KEEP")

        class FixedUuid4:
            def __init__(self, value):
                self.hex = value

        with mock.patch.object(diagnostics.uuid, "uuid4",
                               side_effect=lambda: FixedUuid4("foreign0")):
            result = diagnostics.run_probe(
                self.tools, "libx264", str(self.source), runner=FakeRunner(create=False),
                output_dir=str(self.work),
                profile=diagnostics.DiagnosticProfile(sink="container"),
            )
        self.assertEqual(result.status, "error")
        self.assertEqual(foreign_name.read_bytes(), b"KEEP", "чужой файл удалён")

    def test_cancel_is_forwarded_to_runner(self):
        seen = []

        class CancelRunner(FakeRunner):
            def run(self, request, cancel=None, on_progress=None):
                seen.append(cancel)
                return process.ProcessResult(cancelled=True, rc=None)

        token = threading.Event()
        result = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=CancelRunner(),
            profile=diagnostics.DiagnosticProfile(sink="null"), cancel=token,
        )
        self.assertEqual(result.status, "cancelled")
        self.assertIs(seen[0], token)

    def test_cache_returns_immutable_copy(self):
        cache = diagnostics.DiagnosticsCache()
        profile = diagnostics.DiagnosticProfile(sink="null")
        runner = FakeRunner(create=False)
        first = diagnostics.run_probe(self.tools, "libx264", str(self.source),
                                      runner=runner, profile=profile, cache=cache)
        first.status = "error"
        hit = diagnostics.run_probe(self.tools, "libx264", str(self.source),
                                    runner=runner, profile=profile, cache=cache)
        self.assertEqual(hit.status, "ok")
        self.assertTrue(hit.cached)

    def test_family_filter_and_best_explicit(self):
        items = [
            diagnostics.DiagnosticResult("libx264", "h264", "ok", fps=20),
            diagnostics.DiagnosticResult("hevc_nvenc", "hevc", "ok", fps=50),
            diagnostics.DiagnosticResult("av1_nvenc", "av1", "error"),
        ]
        self.assertEqual([i.encoder for i in diagnostics.family_filter(items, "hevc")],
                         ["hevc_nvenc"])
        self.assertEqual(diagnostics.select_best(items).encoder, "hevc_nvenc")
        self.assertIn("av1_nvenc", diagnostics.report_text(items))

    def test_unavailable_encoder_stays_in_report_but_not_best(self):
        with mock.patch.object(encoders, "verify_encoder_available",
                               side_effect=encoders.EncoderError("no hardware")):
            result = diagnostics.run_probe(
                self.tools, "hevc_mf", str(self.source), runner=FakeRunner(create=False),
                profile=diagnostics.DiagnosticProfile(sink="null"),
            )
        self.assertEqual(result.status, "unavailable")
        self.assertIsNone(diagnostics.select_best([result]))
        self.assertIn("hevc_mf", diagnostics.report_text([result]))

    def test_silent_probe_without_fps_is_timeout_not_success(self):
        class SilentRunner(FakeRunner):
            def run(self, request, cancel=None, on_progress=None):
                return process.ProcessResult(rc=0, normalized_rc=0, frames=0, elapsed=1.0)

        result = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=SilentRunner(),
            profile=diagnostics.DiagnosticProfile(sink="null"),
        )
        self.assertEqual(result.status, "timeout")
        self.assertFalse(result.ok)

    def test_zero_fps_without_elapsed_is_not_ranked(self):
        class ZeroElapsedRunner(FakeRunner):
            def run(self, request, cancel=None, on_progress=None):
                if on_progress:
                    on_progress(10, 0.0)
                return process.ProcessResult(rc=0, normalized_rc=0, frames=10,
                                             elapsed=0.0)

        result = diagnostics.run_probe(
            self.tools, "hevc_nvenc", str(self.source), runner=ZeroElapsedRunner(),
            profile=diagnostics.DiagnosticProfile(sink="null"),
        )
        self.assertEqual(result.status, "ok")
        self.assertIsNone(result.fps, "без elapsed нельзя выдумывать fps")
        self.assertIsNone(diagnostics.select_best([result]))

    def test_zero_reported_fps_with_frames_is_available(self):
        class ZeroFpsRunner(FakeRunner):
            def run(self, request, cancel=None, on_progress=None):
                # NVENC на этой сборке печатает fps=0.0, хотя кадры кодируются.
                if on_progress:
                    on_progress(50, 0.0)
                return process.ProcessResult(rc=0, normalized_rc=0, frames=50,
                                             elapsed=2.0)

        result = diagnostics.run_probe(
            self.tools, "hevc_nvenc", str(self.source), runner=ZeroFpsRunner(),
            profile=diagnostics.DiagnosticProfile(sink="null"),
        )
        self.assertEqual(result.status, "ok", result.detail)
        self.assertAlmostEqual(result.fps, 25.0)
        self.assertIn("fps рассчитан", result.detail)
        self.assertEqual(diagnostics.select_best([result]).encoder, "hevc_nvenc")

    def test_dialog_table_filter_and_explicit_apply(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            root = tk.Tk()
            root.withdraw()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")
        try:
            from vo_ui.codec_dialog import CodecDialog
            dialog = None
            items = [
                diagnostics.DiagnosticResult("libx264", "h264", "ok", fps=20),
                diagnostics.DiagnosticResult("hevc_nvenc", "hevc", "ok", fps=50),
                diagnostics.DiagnosticResult("av1_nvenc", "av1", "error"),
            ]
            applied = []
            dialog = CodecDialog(root, items, on_apply=applied.append,
                                 source_note="файл: clip.mp4", report_text="отчёт")
            dialog.update()
            self.assertEqual(len(dialog.tree.get_children()), 3)
            self.assertIn("отчёт", dialog.details.get("1.0", "end"))
            self.assertIsNotNone(dialog.source_label)
            self.assertIn("clip.mp4", dialog.source_label.cget("text"))
            self.assertIsNone(dialog.cancel_button,
                              "завершённый тест не должен показывать мёртвую отмену")
            dialog.filter_var.set("h264")
            dialog._refresh()
            self.assertEqual(dialog.tree.get_children(), ("libx264",))
            dialog._apply_best()
            self.assertEqual(applied, ["libx264"])
        finally:
            # Tk-переменные должны быть собраны до destroy root, иначе Tcl_AsyncDelete
            try:
                dialog.destroy()
            except Exception:
                pass
            del dialog
            import gc
            gc.collect()
            root.destroy()

    def test_real_cpu_null_and_container_probe(self):
        from vo_core import process as output_process
        runner = output_process.ProcessRunner("diag-real")
        self.addCleanup(runner.close)
        foreign = self.work / ".vo-diag-foreign.mkv"
        foreign.write_bytes(b"KEEP")
        null = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=runner,
            profile=diagnostics.DiagnosticProfile(sink="null", duration=0.5),
        )
        self.assertTrue(null.ok, null.detail)
        self.assertEqual(foreign.read_bytes(), b"KEEP")
        container = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=runner,
            output_dir=str(self.work),
            profile=diagnostics.DiagnosticProfile(sink="container", duration=0.5),
        )
        self.assertTrue(container.ok, container.detail)
        self.assertEqual(foreign.read_bytes(), b"KEEP")
        self.assertFalse(any(item.name.startswith(".vo-diag-") and item != foreign
                             for item in self.work.iterdir()))

    def test_unknown_fps_is_not_best(self):
        class NoFpsRunner(FakeRunner):
            def run(self, request, cancel=None, on_progress=None):
                if on_progress:
                    on_progress(10, None)
                return process.ProcessResult(rc=0, normalized_rc=0, frames=10, elapsed=1.0)

        result = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=NoFpsRunner(),
            profile=diagnostics.DiagnosticProfile(sink="null"),
        )
        self.assertEqual(result.status, "ok")
        self.assertIsNone(result.fps)
        self.assertIsNone(diagnostics.select_best([result]))
        self.assertIn("—", diagnostics.report_text([result]))

    def test_container_respects_output_dir_not_cwd(self):
        source_dir = self.work / "source"
        out_dir = self.work / "out"
        source_dir.mkdir()
        out_dir.mkdir()
        source = source_dir / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        foreign = source_dir / "test_video_libx264.mp4"
        foreign.write_bytes(b"KEEP")
        runner = FakeRunner(create=True)
        result = diagnostics.run_probe(
            self.tools, "libx264", str(source), runner=runner,
            output_dir=str(out_dir),
            profile=diagnostics.DiagnosticProfile(sink="container", duration=0.5),
        )
        self.assertTrue(result.ok, result.detail)
        target = Path(runner.requests[0].argv[-1])
        self.assertEqual(target.parent, out_dir, "контейнер записан не в output_dir")
        self.assertEqual(list(out_dir.iterdir()), [])
        self.assertEqual(foreign.read_bytes(), b"KEEP")

    def test_error_first_still_selects_visible_success(self):
        items = [
            diagnostics.DiagnosticResult("av1_nvenc", "av1", "error", detail="нет GPU"),
            diagnostics.DiagnosticResult("libx264", "h264", "ok", fps=20),
        ]
        self.assertEqual(diagnostics.select_best(items).encoder, "libx264")
        self.assertIn("av1_nvenc", diagnostics.report_text(items))

    def test_input_seek_is_forwarded(self):
        runner = FakeRunner(create=False)
        result = diagnostics.run_probe(
            self.tools, "libx264", str(self.source), runner=runner,
            profile=diagnostics.DiagnosticProfile(sink="null", input_seek=60),
        )
        self.assertTrue(result.ok, result.detail)
        self.assertIn("-ss", runner.requests[0].argv)
        index = runner.requests[0].argv.index("-ss")
        self.assertEqual(runner.requests[0].argv[index + 1], "60")

    def test_diag_scratch_name_is_recognized(self):
        from vo_core import storage
        self.assertTrue(storage.is_own_scratch(".vo-diag-0123456789.mkv"))
        self.assertFalse(storage.is_own_scratch("movie.mkv"))

    def test_unavailable_is_not_cached(self):
        cache = diagnostics.DiagnosticsCache()
        calls = [0]

        def unavailable(*args, **kwargs):
            calls[0] += 1
            raise encoders.EncoderError("no hardware")

        with mock.patch.object(encoders, "verify_encoder_available", side_effect=unavailable):
            profile = diagnostics.DiagnosticProfile(sink="null")
            first = diagnostics.run_probe(self.tools, "hevc_mf", str(self.source),
                                          runner=FakeRunner(create=False), profile=profile,
                                          cache=cache)
            second = diagnostics.run_probe(self.tools, "hevc_mf", str(self.source),
                                           runner=FakeRunner(create=False), profile=profile,
                                           cache=cache)
        self.assertEqual((first.status, second.status), ("unavailable", "unavailable"))
        self.assertEqual(calls[0], 2, "unavailable не должен залипать в кэше")
        self.assertEqual(len(cache), 0)

    def test_sample_scan_is_cancellable(self):
        source = (PROJECT_ROOT / "vo.py").read_text(encoding="utf-8")
        start = source.index("def get_test_reference_file")
        end = source.index("def codec_test_worker", start)
        segment = source[start:end]
        self.assertIn("choose_reference", segment)
        self.assertIn("cancel=cancel", segment)
        self.assertIn("ffprobe_path", segment)
        self.assertNotIn("get_video_len_and_frames(", segment)
        chooser = (PROJECT_ROOT / "vo_core" / "diagnostics.py").read_text(encoding="utf-8")
        cstart = chooser.index("def choose_reference")
        cend = chooser.index("def run_dual", cstart)
        self.assertIn("cancel", chooser[cstart:cend])
        self.assertIn("is_set", chooser[cstart:cend])

    def test_choose_reference_honors_cancel(self):
        folder = support.new_work_dir("diag-reference")
        try:
            for index in range(3):
                (folder / f"clip{index}.mp4").write_bytes(b"x" * 4000)
            cancel = threading.Event()
            calls = []

            def probe(path):
                calls.append(path)
                cancel.set()
                return type("Facts", (), {"width": 100, "height": 100,
                                          "duration": 1.0})()

            path, mp, seek, real = diagnostics.choose_reference(
                str(folder), probe_fn=probe, cancel=cancel, fallback="fallback")
            self.assertEqual((path, mp, seek, real), ("fallback", None, 0, False))
            self.assertEqual(len(calls), 1, "отмена должна прекратить обход после первой пробы")
        finally:
            support.cleanup_work_dir(folder)

    def test_dialog_reset_cache_clears_rows(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            root = tk.Tk()
            root.withdraw()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")
        dialog = None
        cleared = []
        try:
            from vo_ui.codec_dialog import CodecDialog
            dialog = CodecDialog(
                root,
                [diagnostics.DiagnosticResult("libx264", "h264", "ok", fps=20, cached=True)],
                on_clear_cache=lambda: cleared.append(True),
            )
            dialog.update()
            self.assertEqual(len(dialog.tree.get_children()), 1)
            dialog._clear_cache()
            self.assertEqual(cleared, [True])
            self.assertEqual(dialog.tree.get_children(), ())
            self.assertEqual(dialog.results, [])
            self.assertEqual(dialog.details.get("1.0", "end").strip(), "")
            self.assertEqual(str(dialog.apply_button.cget("state")), "disabled")
        finally:
            try:
                dialog.destroy()
            except Exception:
                pass
            del dialog
            import gc
            gc.collect()
            root.destroy()

    def test_dialog_cancel_button_only_while_running(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            root = tk.Tk()
            root.withdraw()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")
        dialog = None
        dialog_running = None
        try:
            from vo_ui.codec_dialog import CodecDialog
            dialog = CodecDialog(root, [diagnostics.DiagnosticResult(
                "libx264", "h264", "ok", fps=20)], on_cancel=lambda: None, running=False)
            dialog.update()
            self.assertIsNone(dialog.cancel_button,
                              "отмена не должна показываться без running=True")
            dialog_running = CodecDialog(root, [diagnostics.DiagnosticResult(
                "libx264", "h264", "ok", fps=20)], on_cancel=lambda: None, running=True)
            dialog_running.update()
            self.assertIsNotNone(dialog_running.cancel_button)
            self.assertEqual(str(dialog_running.cancel_button.cget("text")), "Отменить тест")
        finally:
            for item in (dialog_running, dialog):
                try:
                    item.destroy()
                except Exception:
                    pass
            del dialog_running
            del dialog
            import gc
            gc.collect()
            root.destroy()

    def test_run_dual_uses_container_and_seek(self):
        runner = FakeRunner(create=True)
        results, best = diagnostics.run_dual(
            self.tools, str(self.source), runner=runner,
            names=["libx264", "libx265"], output_dir=str(self.work),
            duration=0.5, seek=60,
        )
        self.assertIsNotNone(best)
        self.assertGreaterEqual(len(results), 2)
        sinks = [item.sink for item in results]
        self.assertIn("null", sinks)
        self.assertGreaterEqual(sinks.count("null"), 2)
        # Третий запрос — container-проба лучшего.
        self.assertGreaterEqual(len(runner.requests), 3)
        container_argv = runner.requests[-1].argv
        self.assertIn("-ss", container_argv)
        self.assertEqual(container_argv[container_argv.index("-ss") + 1], "60")
        self.assertNotIn("-f", container_argv[container_argv.index("-ss"):])

    def test_worker_uses_both_sinks_cache_and_explicit_apply(self):
        source = (PROJECT_ROOT / "vo.py").read_text(encoding="utf-8")
        start = source.index("def codec_test_worker")
        end = source.index("def test_conversion", start)
        segment = source[start:end]
        self.assertIn("run_dual", segment)
        self.assertIn("diagnostics_cache", segment)
        self.assertIn("output_dir=folder or SCRIPT_DIR", segment)
        self.assertIn("source_note", segment)
        self.assertIn("diagnostics_report", segment)
        self.assertIn("seek=", segment)
        self.assertNotIn("encoder_var.set(best", segment,
                         "лучший энкодер не должен применяться автоматически")

    def test_hevc_mf_in_registry(self):
        self.assertEqual(encoders.get_encoder("hevc_mf").family, "hevc")
        self.assertIn("hevc_mf", encoders.encoder_names())

    def test_matrix_cancel_stops_without_fake_success(self):
        cancel = threading.Event()
        cache = diagnostics.DiagnosticsCache()

        def on_result(result, index, total):
            if index == 1:
                cancel.set()

        with mock.patch.object(diagnostics, "run_probe", wraps=diagnostics.run_probe) as spy:
            results = diagnostics.run_matrix(
                self.tools, str(self.source), runner=FakeRunner(create=False),
                cancel=cancel, encoders_list=["libx264", "libx265"],
                profile=diagnostics.DiagnosticProfile(sink="null"),
                cache=cache, on_result=on_result,
            )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "ok")


if __name__ == "__main__":
    unittest.main()
