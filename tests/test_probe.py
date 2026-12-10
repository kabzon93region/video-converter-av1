"""V05: кэш проб по идентичности, ошибки без кэширования, кадры/fps."""

from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import support  # noqa: E402
from vo_core import probe, validation  # noqa: E402


def _facts(**overrides):
    base = dict(
        format_name="mov,mp4", duration=10.0, video_codec="h264",
        width=1920, height=1080, pix_fmt="yuv420p", bit_depth=8,
        audio_streams=1, audio_bitrates_bps=(128000,),
        video_bitrate_bps=45_000_000, avg_frame_rate="30000/1001",
    )
    base.update(overrides)
    return validation.MediaFacts(**base)


class ProbeCacheTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("probe-cache")
        self.file = self.work / "clip.mp4"
        self.file.write_bytes(b"x" * 1024)
        self.calls = 0

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def _probe(self, facts=None, error=None):
        def fn(path):
            self.calls += 1
            if error:
                raise error
            return facts if facts is not None else _facts()
        return fn

    def test_cache_hit_by_identity(self):
        cache = probe.ProbeCache()
        first = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        second = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        self.assertTrue(first.ok)
        self.assertFalse(first.cached)
        self.assertTrue(second.cached)
        self.assertEqual(self.calls, 1)
        self.assertEqual(second.fps, 29.97)
        self.assertEqual(second.total_frames, 300)

    def test_cache_zero_capacity_disables_storage_without_crash(self):
        cache = probe.ProbeCache(max_entries=0)
        first = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        second = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        self.assertTrue(first.ok and second.ok)
        self.assertEqual(len(cache), 0)
        self.assertFalse(second.cached)
        self.assertEqual(self.calls, 2, "кэш с нулевой ёмкостью не должен падать/хранить")

    def test_cache_evicts_oldest_entry(self):
        other = self.work / "other.mp4"
        other.write_bytes(b"y" * 1024)
        cache = probe.ProbeCache(max_entries=1)
        probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        probe.probe_file(str(other), cache=cache, probe_fn=self._probe())
        again = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        self.assertEqual(len(cache), 1)
        self.assertFalse(again.cached, "старейшая запись должна вытесняться")
        self.assertEqual(self.calls, 3)

    def test_mtime_change_invalidates_cache(self):
        cache = probe.ProbeCache()
        probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        stat = os.stat(str(self.file))
        os.utime(str(self.file), (stat.st_atime, stat.st_mtime + 10))
        again = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        self.assertFalse(again.cached, "изменение mtime не инвалидировало кэш")
        self.assertEqual(self.calls, 2)

    def test_size_change_invalidates_cache(self):
        cache = probe.ProbeCache()
        probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        stat = os.stat(str(self.file))
        self.file.write_bytes(b"z" * 4096)
        os.utime(str(self.file), (stat.st_atime, stat.st_mtime + 10))
        again = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe())
        self.assertFalse(again.cached, "изменение размера не инвалидировало кэш")
        self.assertEqual(self.calls, 2)

    def test_probe_timeout_returns_failure_and_is_not_cached(self):
        cache = probe.ProbeCache()
        for _ in range(2):
            info = probe.probe_file(
                str(self.file), cache=cache,
                probe_fn=lambda _p: (_ for _ in ()).throw(validation.ProbeTimeout("timeout")),
            )
            self.assertFalse(info.ok)
            self.assertIn("проба не удалась", info.reason)
        self.assertEqual(len(cache), 0)

    def test_probe_timeout_is_forwarded(self):
        from unittest import mock

        with mock.patch("vo_core.validation.probe_media_file", return_value=_facts()) as mocked:
            probe.probe_file(str(self.file), timeout=1.25)
        self.assertEqual(mocked.call_args.kwargs.get("timeout"), 1.25)

    def test_vfr_uses_r_frame_rate_when_avg_missing(self):
        info = probe.probe_file(
            str(self.file),
            probe_fn=lambda _p: _facts(avg_frame_rate="0/0", r_frame_rate="30000/1001"),
        )
        self.assertTrue(info.ok)
        self.assertAlmostEqual(info.fps, 29.97, places=2)

    def test_cover_art_is_not_main_video_stream(self):
        data = {
            "format": {"format_name": "mov,mp4", "duration": "10.0"},
            "streams": [
                {"codec_type": "video", "codec_name": "mjpeg", "width": 600, "height": 800,
                 "disposition": {"attached_pic": 1}},
                {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                 "disposition": {"attached_pic": 0}},
            ],
        }
        facts = validation.media_facts_from_probe(data)
        self.assertEqual(facts.video_codec, "h264")
        self.assertEqual((facts.width, facts.height), (1920, 1080))

    def test_errors_are_not_cached(self):
        cache = probe.ProbeCache()
        for _ in range(2):
            info = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe(error=RuntimeError("boom")))
            self.assertFalse(info.ok)
            self.assertIn("проба не удалась", info.reason)
        self.assertEqual(self.calls, 2)
        self.assertEqual(len(cache), 0)

    def test_incomplete_facts_are_not_cached(self):
        cache = probe.ProbeCache()
        info = probe.probe_file(str(self.file), cache=cache, probe_fn=self._probe(validation.MediaFacts()))
        self.assertFalse(info.ok)
        self.assertIn("недостаточно данных", info.reason)
        self.assertEqual(len(cache), 0)

    def test_empty_file_rejected_without_probe(self):
        empty = self.work / "empty.mp4"
        empty.write_bytes(b"")
        info = probe.probe_file(str(empty), probe_fn=self._probe())
        self.assertFalse(info.ok)
        self.assertIn("пуст", info.reason)
        self.assertEqual(self.calls, 0)

    def test_probe_many_stops_on_cancel(self):
        cancel = threading.Event()
        files = []
        for index in range(3):
            path = self.work / f"clip{index}.mp4"
            path.write_bytes(b"x" * (100 + index))
            files.append(str(path))

        def on_progress(done, total, info):
            if done == 1:
                cancel.set()

        infos = probe.probe_many(files, on_progress=on_progress, cancel=cancel,
                                 cache=probe.ProbeCache(), probe_fn=self._probe())
        self.assertEqual(len(infos), 1)

    def test_probe_many_forwards_ffprobe_path(self):
        from unittest import mock
        captured = []

        def fake(path, **kwargs):
            captured.append(kwargs.get("ffprobe_path"))
            return probe.ProbeInfo(path=str(path), ok=True, facts=_facts())

        with mock.patch.object(probe, "probe_file", side_effect=fake):
            probe.probe_many([str(self.file)], ffprobe_path="C:\\ffmpeg\\bin\\ffprobe.exe")
        self.assertEqual(captured, ["C:\\ffmpeg\\bin\\ffprobe.exe"])

    def test_prepare_queue_forwards_ffprobe_path(self):
        from unittest import mock
        folder = support.new_work_dir("probe-ffprobe-path")
        try:
            (folder / "clip.mp4").write_bytes(b"x" * 4000)
            captured = []

            def fake(path, **kwargs):
                captured.append(kwargs.get("ffprobe_path"))
                return probe.ProbeInfo(path=str(path), ok=True, facts=_facts())

            with mock.patch.object(probe, "probe_file", side_effect=fake):
                prep = probe.prepare_queue(str(folder), "_x264", height_filter=1,
                                           ffprobe_path="C:\\ffmpeg\\bin\\ffprobe.exe")
            self.assertEqual(captured, ["C:\\ffmpeg\\bin\\ffprobe.exe"])
            self.assertEqual(len(prep.selected_plans), 1)
        finally:
            support.cleanup_work_dir(folder)

    def test_frame_rate_parser(self):
        self.assertAlmostEqual(probe.parse_frame_rate("30000/1001"), 29.97, places=2)
        self.assertEqual(probe.parse_frame_rate("25/1"), 25.0)
        self.assertIsNone(probe.parse_frame_rate("0/0"))
        self.assertIsNone(probe.parse_frame_rate(None))
        self.assertIsNone(probe.parse_frame_rate("abc"))

    def test_real_fixture_probe(self):
        support.ensure_fixtures()
        cache = probe.ProbeCache()
        info = probe.probe_file(str(support.FIXTURES_DIR / "tiny_h264.mp4"), cache=cache)
        self.assertTrue(info.ok, info.reason)
        self.assertEqual(info.video_codec, "h264")
        self.assertEqual((info.width, info.height), (160, 120))
        self.assertIsNotNone(info.duration)
        cached = probe.probe_file(str(support.FIXTURES_DIR / "tiny_h264.mp4"), cache=cache)
        self.assertTrue(cached.cached)


if __name__ == "__main__":
    unittest.main(verbosity=2)
