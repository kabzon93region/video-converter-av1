"""V04: контроллер задания — один активный job, события, отмена, ошибки."""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import support  # noqa: E402
from vo_core import jobs  # noqa: E402


def _spec(**overrides):
    base = dict(folder="C:/videos", encoder="libsvtav1", preset=7, crf=30, height_filter=720)
    base.update(overrides)
    return jobs.JobSpec(**base)


class JobControllerTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("jobs")
        self.controller = jobs.JobController("test")

    def tearDown(self):
        self.controller.cancel_and_wait(5)
        support.cleanup_work_dir(self.work)

    def _phases(self):
        return [event.phase for event in self.controller.poll()]

    def test_done_without_results(self):
        def worker(ctx):
            ctx.emit(jobs.PHASE_SCANNING, kind="empty")

        job_id = self.controller.start(_spec(), worker)
        self.assertTrue(self.controller.wait(5))
        events = self.controller.poll()
        self.assertTrue(events)
        self.assertEqual(events[0].job_id, job_id)
        self.assertTrue(any(event.phase == jobs.PHASE_DONE for event in events))
        self.assertFalse(self.controller.active)
        self.assertEqual(self.controller.phase, jobs.PHASE_DONE)

    def test_second_start_is_rejected_until_terminal(self):
        release = threading.Event()

        def worker(ctx):
            release.wait(5)

        first = self.controller.start(_spec(), worker)
        with self.assertRaises(jobs.JobBusy):
            self.controller.start(_spec(), worker)
        release.set()
        self.assertTrue(self.controller.wait(5))
        second = self.controller.start(_spec(), lambda ctx: None)
        self.assertTrue(self.controller.wait(5))
        self.assertNotEqual(first, second)  # id выдаётся новый
        self.assertTrue(any(event.job_id == second for event in self.controller.poll()))

    def test_exception_during_scan_becomes_error(self):
        def worker(ctx):
            ctx.emit(jobs.PHASE_SCANNING, kind="scan")
            raise RuntimeError("сломанный скан")

        self.controller.start(_spec(), worker)
        self.assertTrue(self.controller.wait(5))
        events = self.controller.poll()
        terminal = [event for event in events if event.phase == jobs.PHASE_ERROR]
        self.assertTrue(terminal)
        self.assertIn("сломанный скан", terminal[0].payload.get("error", ""))
        self.assertFalse(self.controller.active)

    def test_cancel_during_scan_is_cancelled_not_done(self):
        started = threading.Event()

        def worker(ctx):
            started.set()
            while not ctx.cancelled:
                time.sleep(0.01)
            ctx.emit(jobs.PHASE_DONE, kind="late-done")  # не должно превратиться в «готово»

        self.controller.start(_spec(), worker)
        self.assertTrue(started.wait(5))
        self.assertTrue(self.controller.request_cancel())
        self.assertTrue(self.controller.wait(5))
        phases = self._phases()
        self.assertIn(jobs.PHASE_CANCELLED, phases)
        self.assertNotIn(jobs.PHASE_DONE, phases)
        self.assertFalse(self.controller.active)
        self.assertEqual(self.controller.phase, jobs.PHASE_CANCELLED)

    def test_cancel_and_wait_releases_blocked_worker(self):
        started = threading.Event()

        def worker(ctx):
            started.set()
            ctx.cancel.wait(30)

        self.controller.start(_spec(), worker)
        self.assertTrue(started.wait(5))
        self.assertTrue(self.controller.cancel_and_wait(5))
        self.assertFalse(self.controller.active)

    def test_events_are_bound_to_job_id(self):
        def worker(ctx):
            ctx.emit(jobs.PHASE_ENCODING, kind="progress", percent=50)

        first = self.controller.start(_spec(), worker)
        self.assertTrue(self.controller.wait(5))
        first_events = self.controller.poll()
        self.assertTrue(all(event.job_id == first for event in first_events))

        second = self.controller.start(_spec(), lambda ctx: None)
        self.assertTrue(self.controller.wait(5))
        second_events = self.controller.poll()
        self.assertTrue(second_events)
        self.assertTrue(all(event.job_id == second for event in second_events))
        self.assertNotEqual(first, second)

    def test_cancel_requested_when_idle_returns_false(self):
        self.assertFalse(self.controller.request_cancel())
        self.assertFalse(self.controller.active)

    def test_pending_and_current_events_filter(self):
        release = threading.Event()

        def worker(ctx):
            release.wait(5)
            ctx.emit(jobs.PHASE_ENCODING, kind="progress", percent=10)

        job_id = self.controller.start(_spec(), worker)
        self.assertGreaterEqual(self.controller.pending, 1, "стартовое событие должно быть в очереди")
        first_batch = self.controller.poll()
        self.assertTrue(self.controller.current_events(first_batch))
        old_event = jobs.JobEvent("old-job-id", jobs.PHASE_ENCODING, {"kind": "stale"})
        self.assertFalse(self.controller.is_current(old_event))
        self.assertEqual(self.controller.current_events([old_event]), [])
        release.set()
        self.assertTrue(self.controller.wait(5))
        events = self.controller.poll()
        self.assertTrue(events)
        self.assertTrue(all(event.job_id == job_id for event in self.controller.current_events(events)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
