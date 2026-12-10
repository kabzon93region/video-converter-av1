"""V01: единый план вывода и публикация без замены/удаления.

Проверяется: существующий чужой результат не перезаписывается и не удаляется,
исходник не изменяется, коллизии `a.mp4`/`a_av1.mp4`, регистр Windows, hardlink,
имена с `%`, `!`, `&` и кириллицей, блокировка UNC, уникальный scratch.
"""

from __future__ import annotations

import ast
import os
import shutil
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import support  # noqa: E402
from vo_core import storage  # noqa: E402

FORTY_EIGHT = (b"FORTY-EIGHT-BYTES-SENTINEL-" + b"x" * 48)[:48]


class OutputPlanTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("output-plan")

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def _source(self, name, payload=b"SOURCE-DATA"):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def test_foreign_result_blocks_and_is_unchanged(self):
        source = self._source("clip.mp4")
        foreign = self._source("clip_hevc.mp4", FORTY_EIGHT)
        source_before = source.read_bytes()

        plan = storage.plan_output(str(source), "_hevc")

        self.assertIs(plan.status, storage.PlanStatus.CONFLICT)
        self.assertEqual(plan.final, str(self.work / "clip_hevc.mp4"))
        self.assertEqual(source.read_bytes(), source_before)
        self.assertEqual(foreign.read_bytes(), FORTY_EIGHT)

        # Даже если бы кодирование уже произошло, публикация не тронет чужой файл.
        scratch = Path(storage.scratch_path(plan.final))
        scratch.write_bytes(b"ENCODED-RESULT")
        result = storage.publish_no_replace(str(scratch), plan.final)
        self.assertFalse(result.ok)
        self.assertTrue(result.conflict)
        self.assertEqual(foreign.read_bytes(), FORTY_EIGHT)
        self.assertTrue(scratch.exists(), "свой scratch не должен исчезать при конфликте")

    def test_a_mp4_and_a_av1_mp4_do_not_collide(self):
        plain = self._source("a.mp4", b"PLAIN")
        converted = self._source("a_av1.mp4", b"CONVERTED")

        plans = storage.plan_outputs([str(plain), str(converted)], "_av1")

        self.assertIs(plans[0].status, storage.PlanStatus.CONFLICT)
        self.assertIn("другим исходником", plans[0].reason)
        self.assertIs(plans[1].status, storage.PlanStatus.ALREADY_TARGET)
        self.assertEqual(plain.read_bytes(), b"PLAIN")
        self.assertEqual(converted.read_bytes(), b"CONVERTED")

        # Для HEVC оба файла дают одно имя: второй становится конфликтом.
        plans_hevc = storage.plan_outputs([str(plain), str(converted)], "_hevc")
        self.assertIs(plans_hevc[0].status, storage.PlanStatus.READY)
        self.assertIs(plans_hevc[1].status, storage.PlanStatus.CONFLICT)
        self.assertIn("уже назначен", plans_hevc[1].reason)
        self.assertEqual(plain.read_bytes(), b"PLAIN")
        self.assertEqual(converted.read_bytes(), b"CONVERTED")

    @unittest.skipUnless(os.name == "nt", "регистронезависимая семантика — только Windows")
    def test_case_insensitive_result_collision(self):
        source = self._source("Clip.MP4")
        foreign = self._source("clip_hevc.mp4", FORTY_EIGHT)

        plan = storage.plan_output(str(source), "_hevc")

        self.assertIs(plan.status, storage.PlanStatus.CONFLICT)
        self.assertEqual(foreign.read_bytes(), FORTY_EIGHT)

    def test_already_target_is_skipped_case_insensitively(self):
        source = self._source("clip_HEVC.MP4")

        plan = storage.plan_output(str(source), "_hevc")

        self.assertIs(plan.status, storage.PlanStatus.ALREADY_TARGET)
        self.assertEqual(os.path.normcase(plan.final), os.path.normcase(str(source)))

    def test_hardlink_result_is_conflict(self):
        source = self._source("linked.mp4", b"LINKED-SOURCE")
        hardlink = self.work / "linked_hevc.mp4"
        try:
            os.link(source, hardlink)
        except OSError as ex:  # ФС без hardlink (например, FAT32) — сценарий не применим
            self.skipTest(f"hardlink недоступен: {ex}")

        plan = storage.plan_output(str(source), "_hevc")

        self.assertIs(plan.status, storage.PlanStatus.CONFLICT)
        self.assertIn("жёстк", plan.reason)
        self.assertEqual(source.read_bytes(), b"LINKED-SOURCE")
        self.assertEqual(hardlink.read_bytes(), b"LINKED-SOURCE")

    def test_special_characters_and_cyrillic(self):
        name = "клип 100% ! & (черновик).mp4"
        source = self._source(name, b"SPECIAL")
        plan = storage.plan_output(str(source), "_hevc")
        self.assertIs(plan.status, storage.PlanStatus.READY)
        self.assertEqual(Path(plan.final).name, "клип 100% ! & (черновик)_hevc.mp4")

        scratch = Path(storage.scratch_path(plan.final))
        # Аргументы передаются списком, без shell: спецсимволы не интерпретируются.
        result = support.run_process(
            [
                sys.executable,
                str(TESTS_DIR / "fake_ffmpeg.py"),
                "-y",
                "-i",
                str(source),
                str(scratch),
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        scratch_bytes = scratch.read_bytes()
        published = storage.publish_no_replace(str(scratch), plan.final)
        self.assertTrue(published.ok, published.reason)
        self.assertEqual(Path(plan.final).read_bytes(), scratch_bytes)
        self.assertEqual(source.read_bytes(), b"SPECIAL")

    def test_publish_no_replace_blocks_unknown_semantics(self):
        scratch = self.work / ".vo-0123456789ab.mp4"
        scratch.write_bytes(b"RESULT")
        unc_final = r"\\server\share\out_hevc.mp4"
        self.assertTrue(storage.is_unc_path(unc_final))

        result = storage.publish_no_replace(str(scratch), unc_final)

        self.assertFalse(result.ok)
        self.assertTrue(result.blocked)
        self.assertIn("UNC", result.reason)
        self.assertTrue(scratch.exists())

    def test_publish_does_not_replace_existing_empty_file(self):
        scratch = Path(storage.scratch_path(str(self.work / "out_hevc.mp4")))
        scratch.write_bytes(b"NEW-RESULT")
        final = self.work / "out_hevc.mp4"
        final.write_bytes(b"")

        result = storage.publish_no_replace(str(scratch), str(final))

        self.assertFalse(result.ok)
        self.assertTrue(result.conflict)
        self.assertEqual(final.stat().st_size, 0)
        self.assertTrue(scratch.exists())

    def test_remote_and_unknown_destinations_are_blocked(self):
        final = str(self.work / "net_hevc.mp4")
        cases = {
            "remote": storage.DRIVE_REMOTE,
            "unknown": storage.DRIVE_UNKNOWN,
            "no_root": storage.DRIVE_NO_ROOT_DIR,
            "cdrom": storage.DRIVE_CDROM,
            "none": None,
        }
        for label, kind in cases.items():
            with self.subTest(case=label):
                scratch = Path(storage.scratch_path(final))
                scratch.write_bytes(b"RESULT")
                result = storage.publish_no_replace(
                    str(scratch), final, drive_type_getter=lambda _path, k=kind: k
                )
                self.assertFalse(result.ok, f"публикация разрешена для {label}")
                self.assertTrue(result.blocked)
                self.assertTrue(scratch.exists(), "scratch потерян при блокировке")
                self.assertFalse(Path(final).exists())

    def test_local_destination_is_allowed(self):
        final = str(self.work / "local_hevc.mp4")
        scratch = Path(storage.scratch_path(final))
        scratch.write_bytes(b"RESULT")
        result = storage.publish_no_replace(
            str(scratch), final, drive_type_getter=lambda _path: storage.DRIVE_FIXED
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(Path(final).read_bytes(), b"RESULT")

    @unittest.skipUnless(os.name == "nt", "тип тома определяется Windows API")
    def test_project_workspace_is_on_local_volume(self):
        self.assertIn(
            storage.get_drive_type(str(self.work)),
            (storage.DRIVE_FIXED, storage.DRIVE_REMOVABLE, storage.DRIVE_RAMDISK),
        )

    def test_plan_blocks_remote_destination_before_encoding(self):
        source = self._source("remote_src.mp4")
        plan = storage.plan_output(
            str(source), "_hevc", drive_type_getter=lambda _path: storage.DRIVE_REMOTE
        )
        self.assertIs(plan.status, storage.PlanStatus.BLOCKED)
        self.assertIn("сетевой", plan.reason)
        self.assertFalse((self.work / "remote_src_hevc.mp4").exists())

    def _make_junction(self, link: Path, target: Path):
        if os.name != "nt":
            self.skipTest("junction — Windows")
        result = support.run_process(["cmd", "/c", "mklink", "/J", str(link), str(target)])
        if result.returncode != 0:
            self.skipTest(f"не удалось создать junction: {result.stderr or result.stdout}")
        self.addCleanup(lambda: os.rmdir(str(link)) if link.exists() else None)

    def test_reparse_directory_is_blocked(self):
        target = self.work / "real_folder"
        target.mkdir()
        (target / "clip.mp4").write_bytes(b"REPARSE-SOURCE")
        link = self.work / "junction_folder"
        self._make_junction(link, target)

        source = link / "clip.mp4"
        plan = storage.plan_output(str(source), "_hevc")

        self.assertIs(plan.status, storage.PlanStatus.BLOCKED)
        self.assertIn("reparse", plan.reason)
        scratch = Path(storage.scratch_path(plan.final))
        scratch.write_bytes(b"RESULT")
        published = storage.publish_no_replace(str(scratch), plan.final)
        self.assertFalse(published.ok)
        self.assertTrue(published.blocked)
        self.assertFalse((target / "clip_hevc.mp4").exists())
        self.assertTrue(scratch.exists(), "scratch потерян при блокировке reparse-пути")

    def test_symlink_to_unc_is_blocked(self):
        if os.name != "nt":
            self.skipTest("символические ссылки на UNC — Windows")
        link = self.work / "unc_link"
        try:
            os.symlink(r"\\localhost\C$\Windows", str(link), target_is_directory=True)
        except OSError as ex:
            self.skipTest(f"нет прав на создание symlink: {ex}")
        self.addCleanup(lambda: os.rmdir(str(link)) if link.exists() else None)

        final = str(link / "out_hevc.mp4")
        reason = storage.check_destination_policy(final)
        self.assertIsNotNone(reason, "reparse-путь на UNC не заблокирован")
        self.assertTrue("reparse" in reason or "UNC" in reason, reason)

        scratch = self.work / ".vo-0123456789ab.mp4"
        scratch.write_bytes(b"RESULT")
        published = storage.publish_no_replace(str(scratch), final)
        self.assertFalse(published.ok)
        self.assertTrue(published.blocked)
        self.assertTrue(scratch.exists())

    def test_empty_or_missing_scratch_is_not_published(self):
        final = str(self.work / "out_hevc.mp4")
        missing = storage.publish_no_replace(str(self.work / "absent.mp4"), final)
        self.assertFalse(missing.ok)
        self.assertTrue(missing.blocked)
        self.assertIn("отсутствует", missing.reason)

        empty = self.work / ".vo-0123456789ac.mp4"
        empty.write_bytes(b"")
        result = storage.publish_no_replace(str(empty), final)
        self.assertFalse(result.ok)
        self.assertTrue(result.blocked)
        self.assertIn("пуст", result.reason)
        self.assertFalse(Path(final).exists())

    def test_late_foreign_final_is_not_replaced(self):
        source = self._source("late.mp4")
        plan = storage.plan_output(str(source), "_hevc")
        self.assertIs(plan.status, storage.PlanStatus.READY)
        scratch = Path(storage.scratch_path(plan.final))
        scratch.write_bytes(b"OUR-RESULT")
        sentinel = (b"LATE-FOREIGN-SENTINEL-" + b"x" * 48)[:48]
        Path(plan.final).write_bytes(sentinel)  # чужой файл появляется после планирования

        published = storage.publish_no_replace(str(scratch), plan.final)

        self.assertFalse(published.ok)
        self.assertTrue(published.conflict)
        self.assertEqual(Path(plan.final).read_bytes(), sentinel)
        self.assertEqual(scratch.read_bytes(), b"OUR-RESULT")

    def test_scratch_is_unique_same_dir_and_extension(self):
        final = str(self.work / "movie.MKV")
        first = storage.scratch_path(final)
        second = storage.scratch_path(final)

        self.assertNotEqual(first, second)
        self.assertEqual(os.path.dirname(first), os.path.dirname(final))
        self.assertEqual(os.path.splitext(first)[1], ".MKV")
        self.assertRegex(os.path.basename(first), storage.SCRATCH_RE)
        self.assertFalse(os.path.exists(first))

        foreign = self.work / "foreign.tmp"
        foreign.write_bytes(b"DO-NOT-DELETE")
        self.assertFalse(storage.is_own_scratch(str(foreign)))
        self.assertFalse(storage.discard_scratch(str(foreign)))
        self.assertTrue(foreign.exists())

        own = Path(first)
        own.write_bytes(b"OWN")
        self.assertTrue(storage.discard_scratch(str(own)))
        self.assertFalse(own.exists())

    def test_extension_and_case_are_preserved(self):
        source = self._source("Movie.MKV")
        plan = storage.plan_output(str(source), "_hevc")
        self.assertEqual(Path(plan.final).name, "Movie_hevc.MKV")

    def test_invalid_suffix_and_missing_source(self):
        source = self._source("valid.mp4")
        self.assertIs(
            storage.plan_output(str(source), "hevc").status, storage.PlanStatus.INVALID
        )
        missing = storage.plan_output(str(self.work / "missing.mp4"), "_hevc")
        self.assertIs(missing.status, storage.PlanStatus.INVALID)

    def test_planning_is_read_only(self):
        source = self._source("readonly.mp4", b"READONLY")
        stat_before = source.stat()
        storage.plan_outputs([str(source)], "_hevc")
        storage.plan_output(str(source), "_x264")
        stat_after = source.stat()
        self.assertEqual(stat_before.st_size, stat_after.st_size)
        self.assertEqual(stat_before.st_mtime_ns, stat_after.st_mtime_ns)


class RealFfmpegPublishTest(unittest.TestCase):
    """Интеграция с настоящим FFmpeg: публикация валидного файла без замены."""

    def setUp(self):
        self.work = support.new_work_dir("real-publish")

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_real_ffmpeg_publishes_without_touching_source(self):
        support.ensure_fixtures()
        ffmpeg = support.require_tool("ffmpeg")
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        source_hash = support.sha256_file(source)

        plan = storage.plan_output(str(source), "_x264")
        self.assertIs(plan.status, storage.PlanStatus.READY)
        scratch = storage.scratch_path(plan.final)
        result = support.run_process(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-n",
                "-i",
                str(source),
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "28",
                "-c:a",
                "copy",
                str(scratch),
            ],
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = support.media_summary(scratch)
        self.assertEqual(summary["codec"], "h264")

        published = storage.publish_no_replace(str(scratch), plan.final)

        self.assertTrue(published.ok, published.reason)
        self.assertTrue(Path(plan.final).is_file())
        self.assertEqual(support.media_summary(plan.final)["codec"], "h264")
        self.assertEqual(support.sha256_file(source), source_hash, "исходник изменился")
        self.assertFalse(Path(scratch).exists(), "scratch должен исчезнуть после переименования")


def _dotted_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted_name(node.value)}.{node.attr}"
    return ""


class VoPySafetyGuardTest(unittest.TestCase):
    """Структурные регрессии: в путях конвертации нет удаления исходников и Tk."""

    GUARDED_FUNCTIONS = {
        "convert_file", "conversion_worker",
        "get_test_reference_file", "stop_conversion",
    }
    TK_FREE_FUNCTIONS = {
        "convert_file", "conversion_worker", "preview_worker",
        "codec_test_worker", "get_test_reference_file",
    }
    FORBIDDEN_CALLS = {"remove", "unlink", "rmtree", "rmdir", "replace", "rename"}
    FORBIDDEN_TK_NAMES = {
        "root", "messagebox", "status_label", "folder_entry", "folder_button",
        "start_button", "stop_button", "test_button", "encoder_var", "preset_entry",
        "crf_entry", "height_entry", "lp_entry", "bitrate_entry", "timer_label",
        "files_count_label", "source_info_label", "fps_label", "total_frames_label",
        "estimated_time_label", "file_progress_bar", "overall_progress_bar",
        "disable_settings", "enable_settings", "update_file_progress",
        "update_overall_progress", "update_timer",
    }

    def _tree(self, relative="vo.py"):
        source = (PROJECT_ROOT / relative).read_text(encoding="utf-8")
        return source, ast.parse(source)

    def _owner(self, name):
        return self._tree("vo_core/batch.py" if name in {"convert_file", "conversion_worker"} else "vo.py")[1]

    def _function(self, tree, name):
        return next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == name
        )

    def test_vo_py_has_no_source_deletion_paths(self):
        source, _ = self._tree()
        for forbidden in (
            "should_delete_source",
            "failed_deletions",
            "delete_var",
            "os.remove(file_path)",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertFalse(forbidden in source, f"в vo.py остался путь удаления: {forbidden}")
        batch_source, _ = self._tree("vo_core/batch.py")
        self.assertIn("publish_no_replace", batch_source, "движок не публикует результат через storage")
        self.assertIn("scratch_path", batch_source, "движок не использует уникальный scratch")
        self.assertIn("output_batch.conversion_worker", source, "GUI не делегирует движку")
        self.assertNotIn("start_conversion_thread", source, "guard должен ссылаться на актуальное имя worker")

    def test_conversion_functions_do_not_call_file_deletion(self):
        _, tree = self._tree()
        offenders = []
        for name in self.GUARDED_FUNCTIONS:
            function = self._function(self._owner(name), name)
            for call in ast.walk(function):
                if not isinstance(call, ast.Call):
                    continue
                call_name = _dotted_name(call.func)
                if call_name.split(".")[-1] in self.FORBIDDEN_CALLS:
                    offenders.append(f"{name}:{call.lineno} вызывает {call_name}")
        self.assertEqual(offenders, [], "; ".join(offenders))

    def test_worker_functions_do_not_touch_tk(self):
        _, tree = self._tree()
        offenders = []
        for name in self.TK_FREE_FUNCTIONS:
            function = self._function(self._owner(name), name)
            for node in ast.walk(function):
                if isinstance(node, ast.Name) and node.id in self.FORBIDDEN_TK_NAMES:
                    offenders.append(f"{name}:{node.lineno} обращается к {node.id}")
                elif isinstance(node, ast.Attribute) and node.attr in self.FORBIDDEN_TK_NAMES:
                    offenders.append(f"{name}:{node.lineno} обращается к .{node.attr}")
        self.assertEqual(offenders, [], "; ".join(offenders))

    def test_codec_test_uses_controller_not_raw_thread(self):
        source, tree = self._tree()
        test_conversion = self._function(tree, "test_conversion")
        segment = ast.get_source_segment(source, test_conversion) or ""
        self.assertIn("JobController", segment)
        self.assertIn("ProcessRunner", segment)
        self.assertIn("codec_test_worker", segment)
        self.assertNotIn("threading.Thread", segment, "тест кодеков не должен запускать сырой поток")
        disable = self._function(tree, "disable_settings")
        disable_segment = ast.get_source_segment(source, disable) or ""
        self.assertIn('test_button.config(state="disabled"', disable_segment)
        drain = self._function(tree, "drain_job_events")
        drain_segment = ast.get_source_segment(source, drain) or ""
        self.assertIn("controller.pending", drain_segment, "terminal-событие может потеряться после диалога")
        self.assertIn("controller.is_current", drain_segment)
        batch_source, batch_tree = self._tree("vo_core/batch.py")
        worker = self._function(batch_tree, "conversion_worker")
        worker_segment = ast.get_source_segment(batch_source, worker) or ""
        self.assertIn("output_probe.prepare_queue", worker_segment)
        self.assertIn("convert_file(ctx, runner", worker_segment)

    def test_conversion_command_never_uses_overwrite_flag(self):
        source, tree = self._tree("vo_core/batch.py")
        convert = self._function(tree, "convert_file")
        convert_segment = ast.get_source_segment(source, convert) or ""
        self.assertIn("output_encoders.build_ffmpeg_command", convert_segment,
                      "команда должна строиться единым builder")
        self.assertNotIn('"ffmpeg"', convert_segment, "сырой PATH-вызов ffmpeg запрещён")
        encoders_source = (PROJECT_ROOT / "vo_core" / "encoders.py").read_text(encoding="utf-8")
        encoders_tree = ast.parse(encoders_source)
        builder = next(
            node for node in ast.walk(encoders_tree)
            if isinstance(node, ast.FunctionDef) and node.name == "build_ffmpeg_command"
        )
        constants = {
            node.value
            for node in ast.walk(builder)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        self.assertIn("-n", constants)
        self.assertNotIn("-y", constants, "рабочая команда не должна перезаписывать файл")
        self.assertNotIn("-vf", constants, "неявный resize/фильтры запрещены")
        self.assertNotIn("-pix_fmt", constants, "неявный downconvert запрещён")
        self.assertIn("if source_facts is None", convert_segment, "проба исходника должна переиспользоваться")
        self.assertIn("source_facts=source_facts", convert_segment, "ENOMEM-повтор не должен терять пробу")
        validate_calls = [
            node for node in ast.walk(convert)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "validate_output"
        ]
        self.assertEqual(len(validate_calls), 1, "должен быть один вызов validate_output")
        validate_kwargs = {kw.arg: kw.value for kw in validate_calls[0].keywords}
        self.assertIn("ffprobe_path", validate_kwargs,
                      "validate_output должен получать проверенный ffprobe")
        self.assertIn("ffprobe_path", ast.dump(validate_kwargs["ffprobe_path"]))
        self.assertIn("stream_policy_reason", convert_segment,
                      "политика потоков должна применяться до кодирования")
        self.assertIn("policy_error", convert_segment)


if __name__ == "__main__":
    unittest.main(verbosity=2)
