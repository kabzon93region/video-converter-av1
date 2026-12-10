"""Scheduler regressions without GPU or media dependencies."""
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from vo_core import scheduler, storage


def item(n, estimate=200):
    return scheduler.WorkItem(storage.OutputPlan(source=f'/inputs/{n}.mp4', final=f'/outputs/{n}.mp4',
                                                  status=storage.PlanStatus.READY),
                              storage.OutputEstimate(estimate is not None, estimate))


def ok(item):
    return storage.EncodeResult(True, actual_path=item.plan.final, status=storage.STATUS_CONVERTED)


class MultiGpuTest(unittest.TestCase):
    def setUp(self):
        self.patches = [patch.object(storage, 'destination_pool', return_value='test-pool'),
                        patch.object(storage, 'free_space_bytes', return_value=2000)]
        for one in self.patches:
            one.start()
            self.addCleanup(one.stop)
        self.budget = scheduler.DiskBudget('/outputs', reserve_bytes=100)
        self.gpus = [SimpleNamespace(uuid=f'GPU-{n}') for n in range(3)]

    def test_three_slots_process_different_files_and_do_not_repeat(self):
        barrier = threading.Barrier(3, timeout=3)
        started, finished = {}, {}
        owner = threading.get_ident()

        def start(item, gpu):
            self.assertEqual(threading.get_ident(), owner)
            self.assertNotIn(item.plan.source, started)
            started[item.plan.source] = gpu.uuid

        def run(item, gpu):
            self.assertNotEqual(threading.get_ident(), owner)
            barrier.wait()
            return ok(item)

        def finish(item, gpu, result):
            self.assertEqual(threading.get_ident(), owner)
            self.assertNotIn(item.plan.source, finished)
            finished[item.plan.source] = (gpu.uuid, result.ok)

        scheduler.dispatch([item(n) for n in range(6)], self.gpus, self.budget,
                           cancelled=lambda: False, start=start, run=run, finish=finish)
        self.assertEqual(set(started.values()), {gpu.uuid for gpu in self.gpus})
        self.assertEqual(finished, {source: (uuid, True) for source, uuid in started.items()})
        self.assertEqual(len(finished), 6)

    def test_unknown_size_waits_and_alone_blocks_other_work(self):
        one, two, three = item(1), item(2, None), item(3)
        self.assertEqual(self.budget.acquire(one), 'ready')
        self.assertEqual(self.budget.acquire(two), 'wait')
        self.budget.release(one.plan.source)
        self.assertEqual(self.budget.acquire(two), 'ready')
        self.assertEqual(self.budget.acquire(three), 'wait')

    def test_budget_is_shared_and_counts_only_bytes_not_written(self):
        one, two = item(1, 500), item(2, 500)
        storage.free_space_bytes.return_value = 1000
        self.assertEqual(self.budget.acquire(one), 'ready')
        self.assertEqual(self.budget.acquire(two), 'wait')
        dest = SimpleNamespace(pool_id='test-pool', free_bytes=lambda: 600)
        with patch('vo_core.scheduler.os.path.getsize', return_value=300):
            self.assertTrue(self.budget.observe(one.plan.source, dest, '/outputs/scratch'))
            storage.free_space_bytes.return_value = 800
            self.assertEqual(self.budget.acquire(two), 'ready')
            self.assertFalse(self.budget.observe(one.plan.source, dest, '/outputs/scratch'))
            self.assertTrue(self.budget.blocked)

    def test_failed_slot_is_not_reused_and_cancel_marks_pending(self):
        failed_slot = self.gpus[0]
        started, outcomes = [], []
        stop = threading.Event()

        def start(item, gpu):
            started.append((item.plan.source, gpu.uuid))

        def run(item, gpu):
            return storage.EncodeResult(False, reason='GPU failed') if gpu == failed_slot else ok(item)

        def finish(item, gpu, outcome):
            outcomes.append(outcome.status)
            if len(outcomes) == 2:
                stop.set()

        scheduler.dispatch([item(n) for n in range(8)], self.gpus[:2], self.budget,
                           cancelled=stop.is_set, start=start, run=run, finish=finish)
        self.assertEqual(sum(uuid == failed_slot.uuid for _, uuid in started), 1)
        self.assertEqual(len(outcomes), 8)
        self.assertIn(storage.STATUS_FAILED, outcomes)
        self.assertIn(storage.STATUS_CANCELLED, outcomes)

    def test_destination_change_blocks_remaining_pool(self):
        one = item(1)
        self.assertEqual(self.budget.acquire(one), 'ready')
        dest = SimpleNamespace(pool_id='wrong-pool', free_bytes=lambda: 2000)
        self.assertFalse(self.budget.observe(one.plan.source, dest, '/outputs/scratch'))
        self.assertEqual(self.budget.acquire(item(2)), 'blocked')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux-only scheduler integration')
    def test_batch_uses_real_per_gpu_runners_and_same_worker(self):
        from vo_core import batch, encoders, jobs, process

        plans = [item(n).plan for n in range(3)]
        picks = []
        lock = threading.Lock()
        facts = SimpleNamespace(height=3840, video_bitrate_bps=10_000_000, video_codec='av1',
                                audio_bitrates_bps=(), duration=1.0, audio_streams=0)
        infos = {plan.source: SimpleNamespace(facts=facts, size=50, width=7680, height=3840,
                                              video_codec='av1', video_bitrate_bps=10_000_000,
                                              ok=True, path=plan.source) for plan in plans}
        prep = SimpleNamespace(summary=storage.JobSummary(), config_error='', scratch_leftovers=[],
                               total_found=3, plans=plans, selected_plans=plans, infos=infos,
                               cancelled=False, planned_total=3)
        spec = jobs.JobSpec(folder='/inputs', encoder='hevc_nvenc', preset='p4', crf=24, bitrate=45,
                            height_filter=0, output_dir='/outputs')
        events = []
        ctx = jobs.JobContext('batch-test', spec, threading.Event(), lambda phase, e: events.append(e))
        gate = storage.PublishGate()
        barrier = threading.Barrier(3, timeout=3)

        def fake_convert(ctx, runner, source, *_args, **kwargs):
            self.assertIsInstance(runner, process.ProcessRunner)
            self.assertIs(kwargs['gate'], gate)
            child = runner.run(process.ProcessRequest(
                argv=(sys.executable, '-c', 'print("frame=1")'), deadline_seconds=2))
            self.assertTrue(child.ok)
            barrier.wait()
            with lock:
                picks.append((source, kwargs['gpu_binding'].uuid, runner, kwargs['publish_lock']))
            return storage.EncodeResult(True, actual_path=kwargs['plan'].final,
                                        status=storage.STATUS_CONVERTED)

        # Allow three estimated files in the mocked output pool.
        storage.free_space_bytes.return_value = 4 * 1024**3
        owner = process.ProcessRunner('batch-test')
        try:
            with patch.object(batch.output_probe, 'prepare_queue', return_value=prep), \
                    patch.object(batch, 'convert_file', side_effect=fake_convert):
                summary = batch.conversion_worker(
                    ctx, owner, tools=encoders.Toolchain('f', 'p', '', ''), gate=gate,
                    bindings=self.gpus)
        finally:
            owner.close()
        self.assertEqual(len(summary.converted), 3)
        self.assertEqual({x[0] for x in picks}, set(infos))
        self.assertEqual(len({x[1] for x in picks}), 3)
        self.assertEqual(len({x[2] for x in picks}), 3)
        self.assertEqual(len({x[3] for x in picks}), 1)
        self.assertEqual(events[-1]['converted'], 3)
