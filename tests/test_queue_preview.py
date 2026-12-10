"""V05: предпросмотр очереди теми же расчётами, конфликты и диск."""

from __future__ import annotations

import os
import shutil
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
from vo_core import probe, storage  # noqa: E402


class QueuePreviewTest(unittest.TestCase):
    def setUp(self):
        support.ensure_fixtures()
        self.work = support.new_work_dir("queue-preview")
        for name in ("a.mp4", "b.mp4", "c_x264.mp4"):
            shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.work / name)
        (self.work / "b_x264.mp4").write_bytes(b"F" * 48)  # чужой существующий результат
        self.cache = probe.ProbeCache()

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_prepare_and_preview_statuses(self):
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache)
        self.assertEqual(prep.total_found, 4)
        self.assertEqual(len(prep.selected_plans), 1)
        self.assertEqual(len(prep.summary.conflicts), 1)
        self.assertEqual(len(prep.summary.skipped), 2)
        self.assertEqual(prep.summary.failed, [])

        preview = probe.build_preview(str(self.work), prep.plans, list(prep.infos.values()),
                                      skip_reasons=prep.skip_reasons)
        self.assertEqual(preview.total_found, 4)
        self.assertEqual(preview.ready, 1)
        self.assertEqual(preview.conflicts, 1)
        self.assertEqual(preview.skipped, 2)
        self.assertTrue(preview.disk_ok)
        ready = [entry for entry in preview.entries if entry.status == "ready"][0]
        self.assertEqual(ready.source, str(self.work / "a.mp4"))
        self.assertTrue(ready.final.endswith("a_x264.mp4"))
        self.assertEqual((ready.width, ready.height), (160, 120))
        self.assertIn("Файлов найдено: 4", preview.counts_line())
        self.assertIn("a_x264.mp4", preview.as_text())

    def test_conflict_does_not_block_ready_files(self):
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache)
        selected = {plan.source for plan in prep.selected_plans}
        self.assertNotIn(str(self.work / "b.mp4"), selected)
        self.assertIn(str(self.work / "a.mp4"), selected)
        # Предпросмотр не кодирует и не создаёт результатов/scratch.
        self.assertFalse((self.work / "a_x264.mp4").exists())
        self.assertEqual([p.name for p in self.work.iterdir() if p.name.startswith(".vo-")], [])

    def test_corrupt_file_is_failed_in_preview(self):
        (self.work / "d.mp4").write_bytes(b"NOT-A-MEDIA" * 400)
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache)
        self.assertIn(str(self.work / "d.mp4"), prep.summary.failed)
        preview = probe.build_preview(str(self.work), prep.plans, list(prep.infos.values()),
                                      skip_reasons=prep.skip_reasons)
        self.assertEqual(preview.failed, 1)
        corrupt = [entry for entry in preview.entries if entry.status == "invalid"]
        self.assertTrue(corrupt)
        self.assertIn("проба", corrupt[0].reason)

    def test_disk_failure_is_shown(self):
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache)
        preview = probe.build_preview(
            str(self.work), prep.plans, list(prep.infos.values()),
            skip_reasons=prep.skip_reasons, free_space_getter=lambda _path: 0,
        )
        self.assertFalse(preview.disk_ok)
        self.assertIn("свободно", preview.disk_reason)
        self.assertEqual(preview.ready, 0)
        self.assertEqual(preview.blocked, 1)
        blocked = [entry for entry in preview.entries if entry.status == "blocked"]
        self.assertTrue(blocked)
        self.assertIn("диск", preview.as_text().lower())
        self.assertIn("[БЛОК]", preview.as_text())

    def test_codec_and_bitrate_filters_mark_skipped(self):
        folder = support.new_work_dir("preview-filters")
        try:
            for name in ("one.mp4", "two.mp4"):
                shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", folder / name)

            def fake_probe(_path):
                return probe.validation.MediaFacts(
                    format_name="mov", duration=60.0, video_codec="h264",
                    width=1920, height=1080, video_bitrate_bps=5_000_000,
                )

            codec = probe.prepare_queue(str(folder), "_x264", height_filter=1,
                                        codec_filter="hevc", probe_fn=fake_probe)
            self.assertEqual(codec.selected_plans, [])
            self.assertEqual(len(codec.summary.skipped), 2)

            min_only = probe.prepare_queue(str(folder), "_x264", height_filter=1,
                                           min_bitrate=10, probe_fn=fake_probe)
            self.assertEqual(min_only.selected_plans, [])
            max_only = probe.prepare_queue(str(folder), "_x264", height_filter=1,
                                           max_bitrate=2, probe_fn=fake_probe)
            self.assertEqual(max_only.selected_plans, [])
            inside = probe.prepare_queue(str(folder), "_x264", height_filter=1,
                                         min_bitrate=1, max_bitrate=10, probe_fn=fake_probe)
            self.assertEqual(len(inside.selected_plans), 2)
        finally:
            support.cleanup_work_dir(folder)

    def test_tiny_file_is_skipped_without_probe(self):
        folder = support.new_work_dir("preview-tiny")
        calls = []
        try:
            (folder / "tiny.mp4").write_bytes(b"x" * 100)

            def fake_probe(path):
                calls.append(path)
                return probe.validation.MediaFacts(
                    format_name="mov", duration=1.0, video_codec="h264",
                    width=100, height=100, video_bitrate_bps=5_000_000,
                )

            prep = probe.prepare_queue(str(folder), "_x264", height_filter=1, probe_fn=fake_probe)
            self.assertEqual(calls, [], "дешёвый фильтр размера должен срабатывать до пробы")
            self.assertEqual(len(prep.summary.skipped), 1)
        finally:
            support.cleanup_work_dir(folder)

    def test_total_estimate_blocks_volume(self):
        plans = []
        infos = []
        for index in range(10):
            source = str(self.work / f"big{index}.mp4")
            plans.append(storage.OutputPlan(source, source.replace(".mp4", "_x264.mp4"),
                                            storage.PlanStatus.READY, "", "_x264", ""))
            infos.append(probe.ProbeInfo(
                path=source, ok=True,
                facts=probe.validation.MediaFacts(
                    format_name="mov", duration=600.0, video_codec="h264",
                    width=1920, height=1080, video_bitrate_bps=10_000_000,
                ),
                fps=25.0, total_frames=15000,
            ))
        preview = probe.build_preview(
            str(self.work), plans, infos, target_bitrate_mbps=20,
            free_space_getter=lambda _path: 15 * 1024 ** 3,
        )
        self.assertEqual(preview.ready, 0)
        self.assertEqual(preview.blocked, 10)
        self.assertFalse(preview.disk_ok)
        self.assertIn("суммарная", preview.disk_reason)

    def test_bitrate_filter_validation(self):
        too_wide = probe.prepare_queue(str(self.work), "_x264", min_bitrate=10, max_bitrate=5, cache=self.cache)
        self.assertTrue(too_wide.config_error)
        self.assertIn("больше максимального", too_wide.config_error)
        negative = probe.prepare_queue(str(self.work), "_x264", min_bitrate=-1, cache=self.cache)
        self.assertTrue(negative.config_error)
        equal = probe.prepare_queue(str(self.work), "_x264", min_bitrate=5, max_bitrate=5, cache=self.cache)
        self.assertFalse(equal.config_error)

    def test_already_target_shown_as_skipped(self):
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache)
        preview = probe.build_preview(str(self.work), prep.plans, list(prep.infos.values()),
                                      skip_reasons=prep.skip_reasons)
        already = [entry for entry in preview.entries
                   if entry.source.endswith("c_x264.mp4")][0]
        self.assertEqual(already.status, "skipped")
        self.assertNotIn("already_target", preview.as_text())

    def test_100_records_one_probe_each(self):
        folder = support.new_work_dir("preview-100")
        calls = []
        try:
            for index in range(100):
                path = folder / f"f{index:03d}.mp4"
                path.write_bytes(b"x" * 4000)

            def fake_probe(path):
                calls.append(path)
                return probe.validation.MediaFacts(
                    format_name="mov", duration=1.0, video_codec="h264",
                    width=100, height=100, video_bitrate_bps=5_000_000,
                )

            cache = probe.ProbeCache()
            prep = probe.prepare_queue(str(folder), "_x264", height_filter=1,
                                       cache=cache, probe_fn=fake_probe)
            self.assertEqual(len(prep.selected_plans), 100)
            self.assertEqual(len(calls), 100)
            self.assertEqual(len(cache), 100)
        finally:
            support.cleanup_work_dir(folder)

    def test_cancel_after_last_probe_is_not_failure(self):
        cancel = threading.Event()
        folder = support.new_work_dir("preview-cancel-last")
        try:
            path = folder / "one.mp4"
            path.write_bytes(b"x" * 4000)

            def fake_probe(_path):
                cancel.set()  # отмена пришла во время/сразу после пробы
                return probe.validation.MediaFacts(
                    format_name="mov", duration=1.0, video_codec="h264",
                    width=100, height=100, video_bitrate_bps=5_000_000,
                )

            prep = probe.prepare_queue(str(folder), "_x264", height_filter=1,
                                       cancel=cancel, probe_fn=fake_probe)
            self.assertTrue(prep.cancelled)
            self.assertEqual(prep.summary.failed, [], "отмена не должна выглядеть ошибкой файла")
            self.assertEqual(prep.selected_plans, [])
        finally:
            support.cleanup_work_dir(folder)

    def test_empty_cache_object_is_reused(self):
        folder = support.new_work_dir("preview-cache")
        calls = []
        cache = probe.ProbeCache()
        try:
            path = folder / "one.mp4"
            path.write_bytes(b"x" * 4000)

            def fake_probe(_path):
                calls.append(_path)
                return probe.validation.MediaFacts(
                    format_name="mov", duration=1.0, video_codec="h264",
                    width=100, height=100, video_bitrate_bps=5_000_000,
                )

            probe.prepare_queue(str(folder), "_x264", height_filter=1, cache=cache, probe_fn=fake_probe)
            self.assertEqual(len(cache), 1)
            probe.prepare_queue(str(folder), "_x264", height_filter=1, cache=cache, probe_fn=fake_probe)
            self.assertEqual(len(calls), 1, "пустой переданный кэш не должен подменяться новым")
        finally:
            support.cleanup_work_dir(folder)

    def test_target_bitrate_estimate_known(self):
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache)
        preview = probe.build_preview(
            str(self.work), prep.plans, list(prep.infos.values()),
            skip_reasons=prep.skip_reasons, target_bitrate_mbps=45,
            free_space_getter=lambda _path: 10 * 1024 ** 3,
        )
        ready = [entry for entry in preview.entries if entry.status == "ready"][0]
        self.assertTrue(ready.estimate_known)
        self.assertGreater(ready.estimate_bytes, 0)

    def test_height_filter_marks_skipped_not_failed(self):
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=5000, cache=self.cache)
        preview = probe.build_preview(str(self.work), prep.plans, list(prep.infos.values()),
                                      skip_reasons=prep.skip_reasons)
        self.assertEqual(preview.ready, 0)
        self.assertEqual(preview.failed, 0)
        self.assertGreaterEqual(preview.skipped, 1)

    def test_preview_applies_stream_policy(self):
        source = str(self.work / "rotated.mp4")
        plan = storage.OutputPlan(source, source.replace(".mp4", "_x264.mp4"),
                                  storage.PlanStatus.READY, "", "_x264", "")
        info = probe.ProbeInfo(
            path=source, ok=True,
            facts=probe.validation.MediaFacts(
                format_name="mov", duration=1.0, video_codec="h264",
                width=100, height=100, bit_depth=8,
                audio_streams=1, audio_codecs=("aac",), rotation=90,
            ),
        )
        preview = probe.build_preview(str(self.work), [plan], [info], encoder="libx264")
        self.assertEqual(preview.ready, 0)
        self.assertEqual(preview.blocked, 1)
        self.assertIn("повёрнут", preview.entries[0].reason)

    def test_missing_folder_is_empty(self):
        prep = probe.prepare_queue(str(self.work / "nope"), "_x264", cache=self.cache)
        self.assertEqual(prep.total_found, 0)
        preview = probe.build_preview(str(self.work / "nope"), prep.plans, [])
        self.assertEqual(preview.ready, 0)
        self.assertIn("Файлов найдено: 0", preview.counts_line())

    def test_cancel_during_tree_walk_stops_scanning(self):
        class CountingCancel:
            def __init__(self, limit):
                self.calls = 0
                self.limit = limit
                self.set = False

            def is_set(self):
                self.calls += 1
                if self.calls >= self.limit:
                    self.set = True
                return self.set

        folder = support.new_work_dir("preview-cancel-walk")
        probed = []
        try:
            for index in range(30):
                (folder / f"clip{index:02d}.mp4").write_bytes(b"x" * 4000)
            cancel = CountingCancel(limit=5)  # отмена приходит уже во время os.walk
            prep = probe.prepare_queue(str(folder), "_x264", height_filter=1,
                                       cancel=cancel, probe_fn=lambda path: probed.append(path))
            self.assertTrue(prep.cancelled)
            self.assertLess(prep.total_found, 30, "обход не остановился по отмене")
            self.assertEqual(probed, [], "после отмены обхода пробы не должны запускаться")
            self.assertEqual(prep.summary.failed, [])
        finally:
            support.cleanup_work_dir(folder)

    def test_plan_outputs_stops_on_cancel(self):
        class CountingCancel:
            def __init__(self, limit):
                self.calls = 0
                self.limit = limit

            def is_set(self):
                self.calls += 1
                return self.calls >= self.limit

        sources = sorted(str(path) for path in self.work.glob("*.mp4"))
        plans = storage.plan_outputs(sources, "_x264", cancel=CountingCancel(limit=2))
        self.assertLess(len(plans), len(sources), "планирование не остановилось по отмене")

    def test_build_preview_stops_on_cancel(self):
        class CountingCancel:
            def __init__(self, limit):
                self.calls = 0
                self.limit = limit

            def is_set(self):
                self.calls += 1
                return self.calls >= self.limit

        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache)
        preview = probe.build_preview(
            str(self.work), prep.plans, list(prep.infos.values()),
            skip_reasons=prep.skip_reasons, cancel=CountingCancel(limit=2),
        )
        self.assertTrue(preview.cancelled)
        self.assertLess(len(preview.entries), len(prep.plans))

    def test_scratch_leftovers_are_collected_not_scanned(self):
        leftover = self.work / ".vo-0123456789ab.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", leftover)
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache)
        self.assertIn(str(leftover), prep.scratch_leftovers)
        self.assertNotIn(str(leftover), {plan.source for plan in prep.plans})

    def test_cancel_before_scan_stops_without_fake_states(self):
        cancel = threading.Event()
        cancel.set()
        prep = probe.prepare_queue(str(self.work), "_x264", height_filter=1, cache=self.cache, cancel=cancel)
        self.assertTrue(prep.cancelled)
        self.assertEqual(prep.selected_plans, [])
        self.assertEqual(prep.checked, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
