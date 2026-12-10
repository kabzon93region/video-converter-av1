"""V12: удаление исходника только через проверенный handle после publish."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for path in (PROJECT_ROOT, TESTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import support  # noqa: E402
from vo_core import batch, cleanup, storage  # noqa: E402


class SourceCleanupTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("source-cleanup")
        self.source = self.work / "clip.mp4"
        self.final = self.work / "clip_x264.mp4"
        self.source.write_bytes(b"s" * 123)
        self.final.write_bytes(b"r" * 80)

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_delete_verified_source_keeps_final(self):
        if os.name != "nt":
            self.skipTest("cleanup через Win32 handle только на Windows")
        with cleanup.SourceHandle.open(str(self.source)) as handle:
            self.assertEqual(handle.size, 123)
            result = handle.delete_after(str(self.final))
        self.assertTrue(result.deleted, result.reason)
        self.assertEqual(result.bytes_freed, 123)
        self.assertFalse(self.source.exists())
        self.assertTrue(self.final.exists())
        self.assertEqual(self.final.read_bytes(), b"r" * 80)

    def test_missing_or_empty_final_keeps_source(self):
        if os.name != "nt":
            self.skipTest("cleanup через Win32 handle только на Windows")
        with cleanup.SourceHandle.open(str(self.source)) as handle:
            missing = handle.delete_after(str(self.work / "missing.mp4"))
            self.assertFalse(missing.deleted)
            self.assertTrue(self.source.exists())
            self.final.write_bytes(b"")
            empty = handle.delete_after(str(self.final))
            self.assertFalse(empty.deleted)
            self.assertTrue(self.source.exists())

    def test_final_size_mismatch_keeps_source(self):
        if os.name != "nt":
            self.skipTest("cleanup через Win32 handle только на Windows")
        with cleanup.SourceHandle.open(str(self.source)) as handle:
            result = handle.delete_after(str(self.final), expected_size=81)
        self.assertFalse(result.deleted)
        self.assertTrue(self.source.exists())
        self.assertTrue(self.final.exists())

    def test_hardlink_is_rejected(self):
        if os.name != "nt":
            self.skipTest("cleanup через Win32 handle только на Windows")
        link = self.work / "hardlink.mp4"
        try:
            os.link(self.source, link)
        except OSError as ex:
            self.skipTest(f"hardlink недоступен: {ex}")
        with self.assertRaises(cleanup.CleanupError):
            cleanup.SourceHandle.open(str(self.source))
        self.assertTrue(self.source.exists())
        self.assertTrue(link.exists())

    def test_replaced_path_is_rejected(self):
        if os.name != "nt":
            self.skipTest("cleanup через Win32 handle только на Windows")
        moved = self.work / "moved.mp4"
        identity = cleanup.SourceIdentity.capture(str(self.source))
        os.replace(self.source, moved)
        self.source.write_bytes(b"n" * 321)
        with self.assertRaises(cleanup.CleanupError):
            cleanup.SourceHandle.open(str(self.source), expected=identity)
        self.assertTrue(self.source.exists(), "новый файл по пути нельзя удалять")
        self.assertTrue(moved.exists(), "старый исходник не должен исчезнуть")

    def test_failed_validation_never_allows_source_deletion(self):
        failed = storage.EncodeResult(False, reason="не прошла проверка результата: цветовой перенос")
        self.assertEqual(batch.source_deletion_decision(failed, 1000),
                         (False, "результат не проверен или не опубликован"))
        published_but_failed = storage.EncodeResult(
            False, published=True, size_bytes=400, status=storage.STATUS_CONVERTED)
        self.assertFalse(batch.source_deletion_decision(published_but_failed, 1000)[0])
        self.assertFalse(batch.source_deletion_decision(
            storage.EncodeResult(True, published=True, size_bytes=400,
                                 status=storage.STATUS_CONFLICT), 1000)[0])

    def test_larger_result_is_allowed_when_validation_passed(self):
        # AV1→HEVC может дать результат больше исходника: это не повод оставлять
        # исходник, если битрейт и остальные свойства проверены.
        larger = storage.EncodeResult(True, published=True, size_bytes=1000,
                                      status=storage.STATUS_CONVERTED)
        self.assertEqual(batch.source_deletion_decision(larger, 500), (True, ""))
        unknown = storage.EncodeResult(True, published=True, size_bytes=0,
                                       status=storage.STATUS_CONVERTED)
        self.assertFalse(batch.source_deletion_decision(unknown, 1000)[0])

    def test_verified_smaller_result_allows_deletion(self):
        smaller = storage.EncodeResult(True, published=True, size_bytes=400,
                                       status=storage.STATUS_CONVERTED)
        self.assertEqual(batch.source_deletion_decision(smaller, 1000), (True, ""))

    def test_summary_tracks_deleted_and_failed(self):
        summary = storage.JobSummary()
        summary.record("a.mp4", 1000, storage.EncodeResult(
            True, actual_path="a_x264.mp4", size_bytes=400))
        summary.record_deleted("a.mp4", 1000)
        summary.record_delete_failure("b.mp4", "hardlink")
        self.assertEqual(summary.deleted_bytes, 1000)
        self.assertEqual(len(summary.deleted_sources), 1)
        self.assertEqual(len(summary.delete_failures), 1)
        self.assertIn("удалено исходников 1", summary.summary_line())
        self.assertIn("не удалено 1", summary.summary_line())


if __name__ == "__main__":
    unittest.main()
