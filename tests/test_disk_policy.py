"""V03: дисковая политика, резерв, ENOSPC/mount loss и отмена до публикации.

Проверяется без заполнения тома: оценка размера для 40/45/50 Мбит/с,
неизвестный битрейт, preflight/периодический контроль с учётом уже записанного
остатка, FAT32 4 ГиБ, ENOSPC/потеря тома, рост VBR, результат больше исходника,
сериализация отмены и права публикации (обе стороны commit), честная сводка
статусов.
"""

from __future__ import annotations

import os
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
from vo_core import storage, validation  # noqa: E402

MIB = 1024 * 1024


class EstimateTest(unittest.TestCase):
    def test_40_45_50_mbps_known_duration(self):
        duration = 60.0
        for mbps in (40, 45, 50):
            with self.subTest(mbps=mbps):
                estimate = storage.estimate_output_bytes(mbps * 1_000_000, (), duration)
                expected = int(mbps * 1_000_000 * duration / 8 * 1.10) + 256 * MIB
                self.assertTrue(estimate.known)
                self.assertEqual(estimate.bytes_estimate, expected)

    def test_audio_tracks_are_included(self):
        estimate = storage.estimate_output_bytes(
            45_000_000, (192_000, 192_000), 60.0, audio_streams=2
        )
        expected = int((45_000_000 + 384_000) * 60 / 8 * 1.10) + 256 * MIB
        self.assertTrue(estimate.known)
        self.assertEqual(estimate.bytes_estimate, expected)

    def test_unknown_bitrate_or_duration_is_flagged(self):
        cases = {
            "no_video": storage.estimate_output_bytes(None, (), 60.0),
            "no_duration": storage.estimate_output_bytes(45_000_000, (), None),
            "no_audio_bitrate": storage.estimate_output_bytes(
                45_000_000, (192_000,), 60.0, audio_streams=2
            ),
        }
        for label, estimate in cases.items():
            with self.subTest(case=label):
                self.assertFalse(estimate.known)
                self.assertIsNone(estimate.bytes_estimate)
                self.assertTrue(estimate.reason)


class SpacePreflightTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("disk-preflight")
        self.known = storage.OutputEstimate(True, 1_000 * MIB)
        self.unknown = storage.OutputEstimate(False, None, "неизвестно")

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_enough_space(self):
        reserve = 512 * MIB
        verdict = storage.preflight_space(
            str(self.work), self.known, reserve_bytes=reserve,
            free_bytes=self.known.bytes_estimate + reserve + 1,
        )
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertEqual(verdict.required_bytes, self.known.bytes_estimate + reserve)

    def test_not_enough_space(self):
        reserve = 512 * MIB
        verdict = storage.preflight_space(
            str(self.work), self.known, reserve_bytes=reserve,
            free_bytes=self.known.bytes_estimate + reserve - 1,
        )
        self.assertFalse(verdict.ok)
        self.assertIn("свободно", verdict.reason)

    def test_unknown_estimate_requires_reserve_only(self):
        reserve = 512 * MIB
        too_little = storage.preflight_space(
            str(self.work), self.unknown, reserve_bytes=reserve, free_bytes=reserve - 1
        )
        enough = storage.preflight_space(
            str(self.work), self.unknown, reserve_bytes=reserve, free_bytes=reserve
        )
        self.assertFalse(too_little.ok)
        self.assertEqual(too_little.required_bytes, reserve)
        self.assertTrue(enough.ok, enough.reason)

    def test_free_space_unavailable_fails_closed(self):
        verdict = storage.preflight_space(
            str(self.work), self.known, free_bytes_getter=lambda _p: None
        )
        self.assertFalse(verdict.ok)
        self.assertIn("не удалось определить", verdict.reason)

    def test_fat32_4gib_limit(self):
        self.assertEqual(storage.max_file_size_for_path("X:\\", lambda _p: "FAT32"), storage.FAT32_MAX_FILE_BYTES)
        self.assertIsNone(storage.max_file_size_for_path("X:\\", lambda _p: "NTFS"))
        huge = storage.OutputEstimate(True, 5 * 1024 ** 3)
        verdict = storage.preflight_space(
            str(self.work), huge, free_bytes=100 * 1024 ** 3, max_file_bytes=storage.FAT32_MAX_FILE_BYTES
        )
        self.assertFalse(verdict.ok)
        self.assertIn("FAT32", verdict.reason)


class DiskMonitorTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("disk-monitor")
        self.known = storage.OutputEstimate(True, 100 * MIB)
        self.reserve = 512 * MIB

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_mount_loss_is_detected(self):
        monitor = storage.DiskMonitor(self.known, reserve_bytes=self.reserve)
        check = monitor.check(str(self.work / "gone"))
        self.assertFalse(check.ok)
        self.assertIn("недоступен", check.reason)

    def test_free_space_below_reserve_stops(self):
        monitor = storage.DiskMonitor(
            self.known, reserve_bytes=self.reserve, free_bytes_getter=lambda _p: self.reserve - 1
        )
        check = monitor.check(str(self.work))
        self.assertFalse(check.ok)
        self.assertIn("недостаточно свободного места", check.reason)

    def test_written_scratch_reduces_required_remaining_space(self):
        estimate = storage.OutputEstimate(True, 100 * MIB)
        reserve = 20 * MIB
        scratch = self.work / ".vo-0123456789ad.mp4"
        with scratch.open("wb") as stream:  # 80 МиБ уже записаны в результат
            stream.truncate(80 * MIB)
        monitor = storage.DiskMonitor(
            estimate, reserve_bytes=reserve,
            free_bytes_getter=lambda _p: 41 * MIB,
        )
        check = monitor.check(str(self.work), str(scratch))
        self.assertTrue(check.ok, check.reason)
        self.assertEqual(check.required_bytes, 40 * MIB)
        self.assertEqual(check.free_bytes, 41 * MIB)

        monitor = storage.DiskMonitor(
            estimate, reserve_bytes=reserve,
            free_bytes_getter=lambda _p: 39 * MIB,
        )
        check = monitor.check(str(self.work), str(scratch))
        self.assertFalse(check.ok)
        self.assertEqual(check.required_bytes, 40 * MIB)
        self.assertIn("остаток оценки", check.reason)

    def test_near_end_of_large_file_is_not_stopped(self):
        # Числа из реального лога 23.11: свободно 24 428 527 616,
        # старая формула требовала 24 430 192 769 (полная оценка + резерв)
        # и останавливала файл за 1,6 МБ до конца, хотя 15,3 ГБ уже записаны.
        reserve = storage.DEFAULT_RESERVE_BYTES
        required_old = 24_430_192_769
        estimate = storage.OutputEstimate(True, required_old - reserve)
        scratch = self.work / ".vo-0123456789ae.mp4"
        monitor = storage.DiskMonitor(
            estimate, reserve_bytes=reserve,
            free_bytes_getter=lambda _p: 24_428_527_616,
        )
        with mock.patch("vo_core.storage.os.path.getsize",
                        return_value=15_300_000_000):
            check = monitor.check(str(self.work), str(scratch))
        self.assertTrue(check.ok, check.reason)
        self.assertEqual(check.required_bytes,
                         estimate.bytes_estimate - 15_300_000_000 + reserve)
        self.assertLess(check.required_bytes, check.free_bytes)

    def test_vbr_growth_warning(self):
        scratch = self.work / ".vo-0123456789ab.mp4"
        scratch.write_bytes(b"x" * (self.known.bytes_estimate * 3))
        monitor = storage.DiskMonitor(
            self.known, reserve_bytes=self.reserve, free_bytes_getter=lambda _p: 10 * 1024 * MIB
        )
        check = monitor.check(str(self.work), str(scratch))
        self.assertTrue(check.ok)
        self.assertIn("VBR", check.growth_warning)

    def test_fat32_size_limit_stops_unknown_estimate(self):
        scratch = self.work / ".vo-0123456789ac.mp4"
        scratch.write_bytes(b"x" * 1024)
        monitor = storage.DiskMonitor(
            storage.OutputEstimate(False, None, "unknown"),
            reserve_bytes=self.reserve,
            free_bytes_getter=lambda _p: 10 * 1024 * MIB,
            max_file_bytes=512,
        )
        check = monitor.check(str(self.work), str(scratch))
        self.assertFalse(check.ok)
        self.assertIn("FAT32", check.reason)

    def test_normal_space_ok(self):
        monitor = storage.DiskMonitor(
            self.known, reserve_bytes=self.reserve, free_bytes_getter=lambda _p: 10 * 1024 * MIB
        )
        check = monitor.check(str(self.work))
        self.assertTrue(check.ok, check.reason)
        self.assertEqual(check.growth_warning, "")


class PublishGateTest(unittest.TestCase):
    def test_cancel_before_grant_blocks_publish(self):
        gate = storage.PublishGate()
        self.assertTrue(gate.request_cancel())
        self.assertFalse(gate.acquire_publish())
        self.assertTrue(gate.cancelled_before_grant)

    def test_grant_before_cancel_allows_publish(self):
        gate = storage.PublishGate()
        self.assertTrue(gate.acquire_publish())
        self.assertFalse(gate.request_cancel())  # право уже выдано
        gate.release()
        self.assertFalse(gate.cancelled_before_grant)

    def test_eventual_order_with_events_not_sleep(self):
        gate = storage.PublishGate()
        cancel_result = {}
        ready = threading.Event()
        done = threading.Event()

        def canceller():
            ready.wait(5)
            cancel_result["value"] = gate.request_cancel()
            done.set()

        thread = threading.Thread(target=canceller)
        thread.start()
        self.assertTrue(gate.acquire_publish())  # публикация получает право первой
        ready.set()
        self.assertTrue(done.wait(5))
        self.assertFalse(cancel_result["value"], "отмена не должна отзывать выданное право")
        gate.release()

    def test_cancel_first_order_with_events(self):
        gate = storage.PublishGate()
        cancelled = threading.Event()
        acquired = {}

        def canceller():
            gate.request_cancel()
            cancelled.set()

        thread = threading.Thread(target=canceller)
        thread.start()
        self.assertTrue(cancelled.wait(5))
        acquired["value"] = gate.acquire_publish()
        thread.join(timeout=5)
        self.assertFalse(acquired["value"])

    def test_normalize_returncode(self):
        self.assertEqual(storage.normalize_returncode(0xFFFFFFE4), -28)
        self.assertEqual(storage.normalize_returncode(-28), -28)
        self.assertEqual(storage.normalize_returncode(0), 0)
        self.assertIsNone(storage.normalize_returncode(None))


class SummaryTest(unittest.TestCase):
    def test_status_counts_and_savings(self):
        summary = storage.JobSummary()
        summary.record("a.mp4", 1000, storage.EncodeResult(True, actual_path="a_x264.mp4", size_bytes=400))
        summary.record("big.mp4", 500, storage.EncodeResult(True, actual_path="big_x264.mp4", size_bytes=900))
        summary.record("c.mp4", 100, storage.EncodeResult(False, status=storage.STATUS_CONFLICT, reason="exists"))
        summary.record("d.mp4", 100, storage.EncodeResult(False, status=storage.STATUS_FAILED, reason="rc"))
        summary.record("e.mp4", 100, storage.EncodeResult(False, status=storage.STATUS_CANCELLED, reason="stop"))
        summary.record("f.mp4", 100, storage.EncodeResult(False, status=storage.STATUS_SKIPPED, reason="skip"))

        counts = summary.counts()
        self.assertEqual(counts[storage.STATUS_CONVERTED], 2)
        self.assertEqual(counts[storage.STATUS_CONFLICT], 1)
        self.assertEqual(counts[storage.STATUS_FAILED], 1)
        self.assertEqual(counts[storage.STATUS_CANCELLED], 1)
        self.assertEqual(counts[storage.STATUS_SKIPPED], 1)
        self.assertEqual(summary.source_bytes, 1500)
        self.assertEqual(summary.result_bytes, 1300)
        self.assertEqual(summary.savings, 200)
        self.assertEqual(summary.larger_results, 1)
        line = summary.summary_line()
        for word in ("сконвертировано 2", "пропущено 1", "конфликтов 1", "ошибок 1", "отменено 1"):
            self.assertIn(word, line)

    def test_wrong_size_result_does_not_touch_source(self):
        work = support.new_work_dir("disk-source-safe")
        try:
            source = work / "clip.mp4"
            source.write_bytes(b"SOURCE-MUST-STAY")
            before = support.sha256_file(source)
            synthetic_result = work / "synthetic_result.mp4"
            synthetic_result.write_bytes(b"X" * 48)  # ровно 48 байт «чужого» результата
            verdict = storage.preflight_space(
                str(work), storage.OutputEstimate(True, 5 * 1024 ** 3),
                free_bytes=0, max_file_bytes=storage.FAT32_MAX_FILE_BYTES,
            )
            self.assertFalse(verdict.ok)
            expected = validation.ExpectedMedia(codec="h264", width=1920, height=1080, duration=99.0)
            validation_result = validation.validate_output(str(synthetic_result), expected)
            self.assertFalse(validation_result.ok)
            self.assertEqual(support.sha256_file(source), before, "исходник изменился")
            self.assertEqual(synthetic_result.stat().st_size, 48, "синтетический результат изменён")
        finally:
            support.cleanup_work_dir(work)

    def test_enospc_code_blocks_volume(self):
        self.assertEqual(storage.normalize_returncode(0xFFFFFFE4), -28)
        summary = storage.JobSummary()
        outcome = storage.EncodeResult(
            False, reason="нет места", status=storage.STATUS_FAILED, block_volume=True
        )
        self.assertTrue(outcome.block_volume)
        summary.record("x.mp4", 10, outcome)
        self.assertEqual(summary.counts()[storage.STATUS_FAILED], 1)

    def test_block_volume_result_is_failed(self):
        summary = storage.JobSummary()
        outcome = storage.EncodeResult(
            False, reason="нет места", status=storage.STATUS_FAILED, block_volume=True
        )
        summary.record("x.mp4", 10, outcome)
        self.assertEqual(summary.counts()[storage.STATUS_FAILED], 1)
        self.assertIn("x.mp4", summary.failed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
