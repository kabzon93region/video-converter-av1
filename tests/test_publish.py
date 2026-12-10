"""V02: проверка результата перед публикацией и транзакционная публикация.

Проверяется: rc=0 с пустым/битым результатом не публикуется; несовпадение
кодека/геометрии/битности/потоков/глав/метаданных блокирует публикацию;
таймаут и ошибка ffprobe — отказ; поздний чужой файл не заменяется; два
независимых процесса через барьер публикуют ровно один файл; при чужом
sentinel не публикует никто; фактические пути (включая `_hevc` → H.264)
попадают в результат.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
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
from vo_core import process, storage, validation  # noqa: E402

PY = sys.executable
FAKE_FFPROBE = TESTS_DIR / "fake_ffprobe.py"

RACE_WORKER = r"""
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
from vo_core.storage import publish_no_replace
work, final, go, out = sys.argv[2:6]
deadline = time.time() + 30

def wait_between_precheck_and_rename():
    # Оба процесса уже прошли проверку отсутствия финала; тест управляет
    # моментом появления чужого файла и самим переименованием.
    open(out + ".precheck", "w", encoding="utf-8").write("precheck")
    while not os.path.exists(go):
        if time.time() > deadline:
            raise TimeoutError("barrier timeout")
        time.sleep(0.005)

result = publish_no_replace(work, final, before_rename=wait_between_precheck_and_rename)
open(out, "w", encoding="utf-8").write(json.dumps({
    "ok": result.ok, "reason": result.reason, "blocked": result.blocked,
}, ensure_ascii=False))
"""


def _facts(**overrides):
    base = dict(
        format_name="matroska,webm",
        duration=10.0,
        video_codec="hevc",
        width=1920,
        height=1080,
        pix_fmt="yuv420p10le",
        bit_depth=10,
        sample_aspect_ratio="1:1",
        display_aspect_ratio="16:9",
        audio_streams=2,
        subtitle_streams=1,
        chapters=3,
        color_transfer="smpte2084",
        color_primaries="bt2020",
        color_space="bt2020nc",
        side_data_types=("Spherical Mapping", "Stereo 3D"),
    )
    base.update(overrides)
    return validation.MediaFacts(**base)


def _expected(**overrides):
    base = dict(
        codec="hevc",
        width=1920,
        height=1080,
        bit_depth=10,
        duration=10.0,
        sample_aspect_ratio="1:1",
        display_aspect_ratio="16:9",
        audio_streams=2,
        subtitle_streams=1,
        chapters=3,
        color_transfer="smpte2084",
        color_primaries="bt2020",
        color_space="bt2020nc",
        side_data_types=("Spherical Mapping", "Stereo 3D"),
    )
    base.update(overrides)
    return validation.ExpectedMedia(**base)


class ValidationRulesTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("validation")
        self.file = self.work / "out.mkv"
        self.file.write_bytes(b"x" * 128)

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_matching_facts_pass(self):
        result = validation.validate_facts(str(self.file), _facts(), _expected())
        self.assertTrue(result.ok, result.reason)
        self.assertGreaterEqual(len(result.checks), 8)

    def test_mismatches_are_rejected(self):
        cases = {
            "codec": ({"video_codec": "h264"}, {}),
            "width": ({"width": 1280}, {}),
            "height": ({"height": 720}, {}),
            "bit_depth": ({"bit_depth": 8, "pix_fmt": "yuv420p"}, {}),
            "duration": ({"duration": 15.0}, {}),
            "audio": ({"audio_streams": 1}, {}),
            "subtitles": ({"subtitle_streams": 0}, {}),
            "chapters": ({"chapters": 0}, {}),
            "sar": ({"sample_aspect_ratio": "4:3"}, {}),
            "hdr": ({"color_transfer": "bt709"}, {}),
            "vr": ({"side_data_types": ()}, {}),
        }
        for label, (fact_overrides, exp_overrides) in cases.items():
            with self.subTest(case=label):
                result = validation.validate_facts(
                    str(self.file), _facts(**fact_overrides), _expected(**exp_overrides)
                )
                self.assertFalse(result.ok, f"{label}: проверка не отклонила несовпадение")
                self.assertTrue(result.reason)

    def test_video_bitrate_within_ten_percent_passes(self):
        expected = _expected(video_bitrate_bps=45_000_000)
        for actual in (41_000_000, 49_000_000):
            with self.subTest(actual=actual):
                result = validation.validate_facts(
                    str(self.file), _facts(video_bitrate_bps=actual), expected)
                self.assertTrue(result.ok, result.reason)

    def test_video_bitrate_outside_tolerance_is_rejected(self):
        expected = _expected(video_bitrate_bps=45_000_000)
        for actual in (39_000_000, 52_000_000):
            with self.subTest(actual=actual):
                result = validation.validate_facts(
                    str(self.file), _facts(video_bitrate_bps=actual), expected)
                self.assertFalse(result.ok)
                self.assertIn("видеобитрейт", result.reason)

    def test_video_bitrate_falls_back_to_container_minus_audio(self):
        expected = _expected(video_bitrate_bps=45_000_000)
        facts = _facts(video_bitrate_bps=None, container_bitrate_bps=45_256_000,
                       audio_streams=2, audio_bitrates_bps=(128_000, 128_000))
        result = validation.validate_facts(str(self.file), facts, expected)
        self.assertTrue(result.ok, result.reason)

    def test_unknown_video_bitrate_is_rejected_when_target_is_set(self):
        expected = _expected(video_bitrate_bps=45_000_000)
        facts = _facts(video_bitrate_bps=None, container_bitrate_bps=None)
        result = validation.validate_facts(str(self.file), facts, expected)
        self.assertFalse(result.ok)
        self.assertIn("видеобитрейт", result.reason)

    def test_unknown_duration_is_rejected(self):
        result = validation.validate_facts(str(self.file), _facts(duration=None), _expected())
        self.assertFalse(result.ok)
        self.assertIn("длительность", result.reason)

    def test_unknown_sar_or_dar_is_rejected(self):
        for label, value in (("none", None), ("na", "N/A")):
            with self.subTest(value=label):
                result = validation.validate_facts(
                    str(self.file),
                    _facts(sample_aspect_ratio=value, display_aspect_ratio=value),
                    _expected(sample_aspect_ratio="32:27", display_aspect_ratio="16:9"),
                )
                self.assertFalse(result.ok, "неизвестный SAR/DAR не должен давать PASS")
                self.assertIn("SAR", result.reason)
                self.assertIn("DAR", result.reason)

    def test_expected_from_source_requires_significant_facts(self):
        for label, source in (
            ("empty", validation.MediaFacts()),
            ("no_duration", validation.MediaFacts(format_name="mov", video_codec="h264", width=10, height=10)),
            ("no_video", validation.MediaFacts(format_name="mov", duration=1.0)),
            ("no_geometry", validation.MediaFacts(format_name="mov", duration=1.0, video_codec="h264")),
        ):
            with self.subTest(case=label):
                with self.assertRaises(validation.ProbeError):
                    validation.expected_from_source(source, "libx264")

    def test_bit_depth_parser(self):
        cases = {
            "yuv420p": 8,
            "yuv420p10le": 10,
            "yuv422p10be": 10,
            "p010le": 10,
            "yuv444p12le": 12,
            "gray10le": 10,
            "nv12": 8,
            "": None,
            None: None,
        }
        for pix_fmt, expected in cases.items():
            self.assertEqual(validation.bit_depth_from_pix_fmt(pix_fmt), expected, pix_fmt)

    def test_codec_family_mapping(self):
        self.assertEqual(validation.codec_family_for_encoder("libx264"), "h264")
        self.assertEqual(validation.codec_family_for_encoder("h264_nvenc"), "h264")
        self.assertEqual(validation.codec_family_for_encoder("h264_qsv"), "h264")
        self.assertEqual(validation.codec_family_for_encoder("libx265"), "hevc")
        self.assertEqual(validation.codec_family_for_encoder("hevc_nvenc"), "hevc")
        self.assertEqual(validation.codec_family_for_encoder("libsvtav1"), "av1")
        self.assertEqual(validation.codec_family_for_encoder("av1_qsv"), "av1")
        self.assertIsNone(validation.codec_family_for_encoder("unknown"))

    def test_upper_case_rotate_tag_is_detected(self):
        data = {
            "format": {"format_name": "matroska,webm", "duration": "1.0"},
            "streams": [{
                "codec_type": "video", "codec_name": "hevc",
                "width": 100, "height": 100, "pix_fmt": "yuv420p",
                "tags": {"ROTATE": "90"},
            }],
        }
        self.assertEqual(validation.media_facts_from_probe(data).rotation, 90)

    def test_unknown_expected_bit_depth_is_rejected(self):
        result = validation.validate_facts(
            str(self.file), _facts(bit_depth=8, pix_fmt="yuv420p"),
            _expected(bit_depth=None),
        )
        self.assertFalse(result.ok)
        self.assertIn("битность", result.reason)

    def test_v210_is_10bit(self):
        self.assertEqual(validation.bit_depth_from_pix_fmt("v210"), 10)
        self.assertEqual(validation.bit_depth_from_pix_fmt("yuv420p10le"), 10)
        self.assertEqual(validation.bit_depth_from_pix_fmt("yuv420p"), 8)
        self.assertEqual(validation.bit_depth_from_pix_fmt("rgb48le"), 16)
        self.assertEqual(validation.bit_depth_from_pix_fmt("rgba64be"), 16)
        self.assertEqual(validation.bit_depth_from_pix_fmt("gbrpf32le"), 32)
        self.assertEqual(validation.bit_depth_from_pix_fmt("nv20le"), 10)
        self.assertEqual(validation.bit_depth_from_pix_fmt("p216le"), 16)
        self.assertIsNone(validation.bit_depth_from_pix_fmt("xyz"))

    def test_empty_file_rejected_before_probe(self):
        empty = self.work / "empty.mp4"
        empty.write_bytes(b"")
        result = validation.validate_output(str(empty), _expected())
        self.assertFalse(result.ok)
        self.assertIn("пуст", result.reason)

    def test_corrupt_file_rejected_by_real_probe(self):
        corrupt = self.work / "corrupt.mp4"
        corrupt.write_bytes(b"NOT-A-MEDIA-FILE" * 32)
        result = validation.validate_output(str(corrupt), _expected())
        self.assertFalse(result.ok)
        self.assertIn("не открывается", result.reason)

    def test_probe_timeout_is_rejected(self):
        target = self.work / "slow.mp4"
        target.write_bytes(b"x" * 128)
        with mock.patch.dict(os.environ, {"FAKE_FFPROBE_MODE": "sleep", "FAKE_FFPROBE_SLEEP": "5"}):
            result = validation.validate_output(
                str(target), _expected(), ffprobe_path=[PY, str(FAKE_FFPROBE)], timeout=0.3
            )
        self.assertFalse(result.ok)
        self.assertIn("превысила время", result.reason)

    def test_probe_runs_under_process_runner(self):
        target = self.work / "probe.mp4"
        target.write_bytes(b"x" * 128)
        runner = process.ProcessRunner("probe-test")
        self.addCleanup(runner.close)
        with mock.patch.dict(os.environ, {"FAKE_FFPROBE_MODE": "facts"}):
            facts = validation.probe_media_file(
                str(target), ffprobe_path=[PY, str(FAKE_FFPROBE)], runner=runner
            )
        self.assertEqual(facts.video_codec, "h264")
        self.assertEqual(facts.width, 10)

    def test_probe_runner_is_really_used(self):
        target = self.work / "probe.mp4"
        target.write_bytes(b"x" * 128)

        class ExplodingRunner:
            def run(self, *args, **kwargs):
                raise AssertionError("ffprobe не должен обходить ProcessRunner")

        with self.assertRaises(AssertionError):
            validation.probe_media_file(str(target), runner=ExplodingRunner())

    def test_invalid_probe_json_is_rejected(self):
        target = self.work / "badjson.mp4"
        target.write_bytes(b"x" * 128)
        with mock.patch.dict(os.environ, {"FAKE_FFPROBE_MODE": "invalid"}):
            result = validation.validate_output(
                str(target), _expected(), ffprobe_path=[PY, str(FAKE_FFPROBE)], timeout=10
            )
        self.assertFalse(result.ok)
        self.assertIn("не открывается", result.reason)


class RealValidationTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("real-validation")

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_validate_real_encoded_output_and_decode_ends(self):
        support.ensure_fixtures()
        ffmpeg = support.require_tool("ffmpeg")
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        target = self.work / "encoded.mp4"
        completed = support.run_process(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-n", "-i", str(source),
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-c:a", "copy", str(target),
            ],
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        source_facts = validation.probe_media_file(str(source))
        expected = validation.expected_from_source(source_facts, "libx264")
        self.assertEqual(expected.codec, "h264")

        result = validation.validate_output(str(target), expected, decode_check=True)

        self.assertTrue(result.ok, result.reason)
        self.assertEqual(len(result.failures), 0)

    def test_explicit_missing_ffprobe_does_not_fallback(self):
        support.ensure_fixtures()
        target = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", target)
        expected = validation.expected_from_source(
            validation.probe_media_file(str(target)), "libx264")
        missing = str(self.work / "definitely-missing-ffprobe.exe")
        result = validation.validate_output(str(target), expected, ffprobe_path=missing)
        self.assertFalse(result.ok, "отсутствующий явный ffprobe не должен подменяться PATH")
        self.assertIn("ffprobe", result.reason.lower())

    def test_wrong_expected_geometry_is_rejected(self):
        support.ensure_fixtures()
        target = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", target)
        expected = validation.ExpectedMedia(codec="h264", width=1920, height=1080)
        result = validation.validate_output(str(target), expected)
        self.assertFalse(result.ok)
        self.assertIn("геометрия", result.reason)


class PublishBarrierTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("publish-barrier")

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def _start(self, name, final, go):
        scratch = self.work / f"{name}.mp4"
        scratch.write_bytes(name.encode("ascii") * 8)
        out = self.work / f"{name}.json"
        process = subprocess.Popen(
            [PY, "-c", RACE_WORKER, str(PROJECT_ROOT), str(scratch), str(final), str(go), str(out)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **support.SUBPROCESS_KWARGS,
        )
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        return process, scratch, out

    def _wait(self, paths, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(path.exists() for path in paths):
                return True
            time.sleep(0.01)
        return False

    def _precheck(self, entry):
        return Path(str(entry[2]) + ".precheck")

    def test_exactly_one_publishes_after_precheck_barrier(self):
        final = self.work / "out_hevc.mp4"
        go = self.work / "go"
        first = self._start("alpha", final, go)
        second = self._start("beta", final, go)
        self.assertTrue(
            self._wait([self._precheck(first), self._precheck(second)]),
            "процессы не прошли precheck до rename",
        )
        go.write_bytes(b"go")
        self.assertTrue(self._wait([first[2], second[2]]), "процессы не завершили публикацию")
        first[0].communicate(timeout=30)
        second[0].communicate(timeout=30)

        results = [json.loads(first[2].read_text(encoding="utf-8")), json.loads(second[2].read_text(encoding="utf-8"))]
        self.assertEqual(sum(1 for item in results if item["ok"]), 1, results)
        self.assertTrue(final.is_file())
        self.assertIn(final.read_bytes(), {b"alpha" * 8, b"beta" * 8})
        remaining = [scratch for _, scratch, _ in (first, second) if scratch.exists()]
        self.assertEqual(len(remaining), 1)

    def test_foreign_sentinel_blocks_everyone(self):
        sentinel = (b"FOREIGN-SENTINEL-" + b"y" * 64)[:64]
        final = self.work / "out_hevc.mp4"
        final.write_bytes(sentinel)
        go = self.work / "go"
        first = self._start("gamma", final, go)
        second = self._start("delta", final, go)
        self.assertTrue(self._wait([first[2], second[2]]))
        first[0].communicate(timeout=30)
        second[0].communicate(timeout=30)

        results = [json.loads(first[2].read_text(encoding="utf-8")), json.loads(second[2].read_text(encoding="utf-8"))]
        self.assertEqual([item["ok"] for item in results], [False, False])
        self.assertTrue(all(item["blocked"] is False for item in results))
        self.assertEqual(final.read_bytes(), sentinel)
        self.assertTrue(first[1].exists() and second[1].exists())

    def test_late_sentinel_between_precheck_and_rename_blocks_both(self):
        final = self.work / "out_hevc.mp4"
        go = self.work / "go"
        first = self._start("late1", final, go)
        second = self._start("late2", final, go)
        self.assertTrue(
            self._wait([self._precheck(first), self._precheck(second)]),
            "процессы не дошли до окна между precheck и rename",
        )
        sentinel = b"LATE-SENTINEL-" + b"z" * 48
        final.write_bytes(sentinel)  # чужой файл появляется после precheck у обоих
        go.write_bytes(b"go")
        self.assertTrue(self._wait([first[2], second[2]]))
        first[0].communicate(timeout=30)
        second[0].communicate(timeout=30)

        results = [json.loads(first[2].read_text(encoding="utf-8")), json.loads(second[2].read_text(encoding="utf-8"))]
        self.assertEqual([item["ok"] for item in results], [False, False], results)
        self.assertEqual(final.read_bytes(), sentinel)
        self.assertTrue(first[1].exists() and second[1].exists())


class PublishReportingTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("publish-report")

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_actual_path_for_hevc_to_h264(self):
        source = self.work / "clip_hevc.mp4"
        source.write_bytes(b"HEVC-SOURCE")
        plan = storage.plan_output(str(source), "_x264")
        self.assertIs(plan.status, storage.PlanStatus.READY)
        self.assertEqual(Path(plan.final).name, "clip_x264.mp4")
        scratch = Path(storage.scratch_path(plan.final))
        scratch.write_bytes(b"ENCODED")
        published = storage.publish_no_replace(str(scratch), plan.final)
        self.assertTrue(published.ok, published.reason)
        self.assertEqual(Path(published.final).name, "clip_x264.mp4")
        self.assertEqual(source.read_bytes(), b"HEVC-SOURCE")

    def test_leftovers_are_reported_not_deleted(self):
        own = self.work / ".vo-0123456789ab.mp4"
        own.write_bytes(b"OWN")
        foreign = self.work / "clip.part"
        foreign.write_bytes(b"FOREIGN")
        leftovers = storage.find_scratch_leftovers(str(self.work))
        self.assertEqual(leftovers, [str(own)])
        self.assertTrue(own.exists())
        self.assertTrue(foreign.exists())
        self.assertFalse(storage.discard_scratch(str(foreign)))
        self.assertTrue(foreign.exists())

    def test_extended_local_path_is_not_falsely_blocked(self):
        if os.name != "nt":
            self.skipTest("расширенные пути — Windows")
        extended = r"\\?\C:\temp\video-organizer-out.mp4"
        self.assertIsNone(storage.check_destination_policy(extended))

    def test_reparse_helper_is_fail_closed(self):
        with mock.patch("vo_core.storage.os.lstat", side_effect=PermissionError("denied")):
            self.assertTrue(storage.is_reparse_point(str(self.work)))
        self.assertFalse(storage.is_reparse_point(str(self.work / "absent")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
