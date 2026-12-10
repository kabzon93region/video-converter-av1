"""L01: no-replace, mount boundaries and ownership; no actual video needed."""

from __future__ import annotations

import errno
import multiprocessing
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vo_core import probe, storage, storage_linux


def _publisher(final, ready, start, results, payload):
    with storage.open_linux_destination(final, create=True) as destination:
        with destination.create_scratch() as scratch:
            scratch.write_bytes(payload)
            scratch.seal()

            def before_rename():
                ready.put(payload)
                if not start.wait(15):
                    raise TimeoutError("publication barrier")

            result = storage.publish_no_replace(scratch.path, final, before_rename=before_rename,
                                                owned_scratch=scratch)
            results.put((result.ok, result.conflict, result.reason))


class OutputDirectoryPlanTest(unittest.TestCase):
    def setUp(self):
        directory = os.environ.get("VO_TEST_LINUX_ROOT", str(Path.home()))
        self.temp = tempfile.TemporaryDirectory(prefix="vo-l01-plan-", dir=directory)
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.source = self.work / "in" / "season" / "clip_av1.mp4"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"source sentinel")
        self.output = self.work / "not-created"

    def test_output_root_mirrors_subdirs_and_does_not_create(self):
        source = str(self.source)
        output = str(self.output)
        plan, = storage.plan_outputs([source], "_hevc", source_root=str(self.work / "in"),
                                     output_dir=output)
        self.assertTrue(plan.ready, plan.reason)
        self.assertEqual(Path(plan.final), self.output / "season" / "clip_hevc.mp4")
        single = storage.plan_output(source, "_hevc", output_dir=output)
        self.assertTrue(single.ready, single.reason)
        self.assertEqual(Path(single.final), self.output / "clip_hevc.mp4")
        self.assertFalse(self.output.exists())
        self.assertEqual(self.source.read_bytes(), b"source sentinel")

    def test_wrong_root_equal_root_and_input_inside_output_are_invalid(self):
        for root, output in ((self.work / "wrong", self.output),
                             (self.work / "in", self.work / "in"),
                             (self.work, self.work / "in")):
            with self.subTest(root=root, output=output):
                plan = storage.plan_output(str(self.source), "_hevc", source_root=str(root),
                                           output_dir=str(output))
                self.assertIs(plan.status, storage.PlanStatus.INVALID)
        self.assertFalse(self.output.exists())


@unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux kernel")
class StorageLinuxTest(unittest.TestCase):
    def setUp(self):
        directory = os.environ.get("VO_TEST_LINUX_ROOT", str(Path.home()))
        self.temp = tempfile.TemporaryDirectory(prefix="vo-l01-", dir=directory)
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        policy = storage.check_destination_policy(str(self.work / "out.mp4"))
        self.assertIsNone(policy, f"Set VO_TEST_LINUX_ROOT to a private native Linux directory: {policy}")
        self.final = self.work / "out.mp4"

    def test_create_only_on_convert_and_pool_from_nearest_ancestor(self):
        out = self.work / "output"
        final = out / "tree" / "season" / "out.mp4"
        pool = storage.destination_pool(str(final.parent), output_dir=str(out))
        self.assertIsNotNone(pool)
        self.assertEqual(pool, storage.destination_pool(str(self.work)))
        self.assertGreater(storage.free_space_bytes(str(final.parent)), 0)
        self.assertIsNone(storage.check_destination_policy(str(final), output_dir=str(out)))
        self.assertFalse(out.exists())
        with self.assertRaises(FileNotFoundError):
            storage.open_linux_destination(str(final), output_dir=str(out))
        self.assertFalse(out.exists())
        with storage.open_linux_destination(str(final), output_dir=str(out), create=True) as dest:
            self.assertEqual(dest.pool_id, pool)
            self.assertGreater(dest.free_bytes(), 0)
        self.assertTrue(final.parent.is_dir())
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
        with storage.open_linux_destination(str(final), output_dir=str(out)) as dest:
            with self.assertRaises(storage.StorageError):
                dest.create_scratch()
        self.assertEqual(list(final.parent.iterdir()), [])

    def test_scratch_adjacent_on_destination_and_never_replaces(self):
        source = self.work / "original.mp4"
        source.write_bytes(b"original")
        self.final.write_bytes(b"foreign sentinel")
        with storage.open_linux_destination(str(self.final), create=True) as dest:
            with dest.create_scratch() as scratch:
                path = Path(scratch.path)
                self.assertEqual(path.parent.parent, self.final.parent)
                self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
                self.assertTrue(storage.is_scratch_directory(path.parent.name))
                self.assertFalse(path.exists(), "FFmpeg -n must see a new filename")
                path.write_bytes(b"encoded")
                self.assertTrue(storage.same_volume(scratch.path, str(self.final)))
                self.assertFalse(storage.publish_no_replace(scratch.path, str(self.final)).ok)
                self.assertEqual(scratch.seal(), 7)
                result = storage.publish_no_replace(scratch.path, str(self.final),
                                                    owned_scratch=scratch)
                self.assertTrue(result.conflict, result.reason)
                self.assertEqual(path.read_bytes(), b"encoded")
            self.assertFalse(path.parent.exists(), scratch.cleanup_error)
        self.assertEqual(self.final.read_bytes(), b"foreign sentinel")
        self.assertEqual(source.read_bytes(), b"original")

    def test_case_sensitive_outputs_stay_distinct(self):
        a = self.work / "Clip.mp4"
        b = self.work / "clip.mp4"
        a.write_bytes(b"A")
        b.write_bytes(b"B")
        plans = storage.plan_outputs([str(a), str(b)], "_hevc")
        self.assertTrue(all(item.ready for item in plans), plans)
        self.assertNotEqual(plans[0].final, plans[1].final)

    def test_symlink_and_swapped_parent_are_rejected(self):
        real = self.work / "real"
        real.mkdir()
        alias = self.work / "alias"
        alias.symlink_to(real, target_is_directory=True)
        self.assertIsNotNone(storage.check_destination_policy(str(alias / "new" / "out.mp4")))
        with self.assertRaises(storage.StorageError):
            storage.open_linux_destination(str(alias / "new" / "out.mp4"), create=True)
        self.assertFalse((real / "new").exists())
        with storage.open_linux_destination(str(real / "out.mp4"), create=True) as dest:
            with dest.create_scratch() as scratch:
                scratch.write_bytes(b"encoded")
                scratch.seal()
                moved = real.with_name("renamed")
                real.rename(moved)
                real.mkdir()
                sentinel = real / "out.mp4"
                sentinel.write_bytes(b"keep")
                result = storage.publish_no_replace(scratch.path, dest.final,
                                                    owned_scratch=scratch)
                self.assertTrue(result.blocked, result.reason)
            self.assertTrue(scratch.cleanup_error)
        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertFalse((moved / "out.mp4").exists())

    def test_child_io_stays_in_original_scratch_during_temporary_parent_swap(self):
        parent = self.work / "target"
        moved = self.work / "moved"
        replacement = self.work / "replacement"
        parent.mkdir()
        final = parent / "out.mp4"
        with storage.open_linux_destination(str(final), create=True) as dest:
            with dest.create_scratch() as scratch:
                display_path = Path(scratch.path)
                relative = display_path.relative_to(parent)
                foreign = replacement / relative
                foreign.parent.mkdir(parents=True)
                # Give the writer a valid target before the path changes.
                writer, writer_fds = scratch.writer_target()
                parent.rename(moved)
                replacement.rename(parent)
                try:
                    subprocess.run(
                        (sys.executable, "-B", "-c",
                         'import sys; open(sys.argv[1], "xb").write(b"original encoded bytes")', writer),
                        pass_fds=writer_fds, check=True, timeout=10,
                    )
                    self.assertFalse(display_path.exists(), "writer reached replacement directory")
                    self.assertEqual((moved / relative).read_bytes(), b"original encoded bytes")
                finally:
                    parent.rename(replacement)
                    moved.rename(parent)

                scratch.seal()
                reader, reader_fds = scratch.reader_target()
                foreign.write_bytes(b"unrelated bytes")
                parent.rename(moved)
                replacement.rename(parent)
                try:
                    self.assertEqual(display_path.read_bytes(), b"unrelated bytes")
                    result = subprocess.run(
                        (sys.executable, "-B", "-c",
                         'import sys; sys.stdout.buffer.write(open(sys.argv[1], "rb").read())', reader),
                        pass_fds=reader_fds, check=True, timeout=10, stdout=subprocess.PIPE,
                    )
                    self.assertEqual(result.stdout, b"original encoded bytes")
                    self.assertTrue(storage.publish_no_replace(display_path, final,
                                                               owned_scratch=scratch).blocked)
                finally:
                    parent.rename(replacement)
                    moved.rename(parent)
                published = storage.publish_no_replace(display_path, final, owned_scratch=scratch)
                self.assertTrue(published.ok, published.reason)
        self.assertEqual(final.read_bytes(), b"original encoded bytes")
        self.assertEqual(foreign.read_bytes(), b"unrelated bytes")

    def test_unsealed_replacement_is_not_removed_without_ownership_proof(self):
        with storage.open_linux_destination(str(self.final), create=True) as dest:
            with dest.create_scratch() as scratch:
                candidate = Path(scratch.path)
                candidate.write_bytes(b"interrupted worker")
                detached = candidate.with_name("detached")
                candidate.rename(detached)
                candidate.write_bytes(b"unrelated same-uid file")
                # Failed/cancelled encoding never seals output for publication.
            self.assertTrue(scratch.cleanup_error)
            self.assertEqual(detached.read_bytes(), b"interrupted worker")
            self.assertEqual(candidate.read_bytes(), b"unrelated same-uid file")
        self.assertFalse(self.final.exists())

    def test_queue_does_not_read_existing_results_under_aliased_input_root(self):
        source = self.work / "source"
        output = source / "output"
        output.mkdir(parents=True)
        media = source / "fresh.mp4"
        media.write_bytes(b"source sentinel")  # Small enough to skip actual ffprobe.
        existing = output / "old_hevc.mp4"
        existing.write_bytes(b"existing result")
        alias = self.work / "input-alias"
        alias.symlink_to(source, target_is_directory=True)

        prep = probe.prepare_queue(str(alias), "_hevc", output_dir=str(output))

        self.assertFalse(prep.config_error, prep.config_error)
        self.assertEqual(prep.total_found, 1)
        plan, = prep.plans
        self.assertEqual(Path(plan.source).resolve(), media)
        self.assertEqual(Path(plan.final), output / "fresh_hevc.mp4")
        self.assertEqual(existing.read_bytes(), b"existing result")
        self.assertFalse((output / "output").exists())

    def test_writable_by_other_users_is_blocked(self):
        shared = self.work / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        result = storage.check_destination_policy(str(shared / "out.mp4"))
        self.assertIn("другим пользователем", result)

    def test_nested_mount_and_network_filesystem_fail_closed(self):
        root = self.work / "root"
        nested = root / "nested"
        nested.mkdir(parents=True)
        original_fd_mount = storage_linux._fd_mount_id

        def mount_id(fd):
            actual = original_fd_mount(fd)
            if os.readlink(f"/proc/self/fd/{fd}") == str(nested):
                return actual + 100_000
            return actual

        with mock.patch.object(storage_linux, "_fd_mount_id", side_effect=mount_id):
            reason = storage.check_destination_policy(str(nested / "out.mp4"), output_dir=str(root))
            self.assertIn("mount/bind", reason)
            with self.assertRaises(storage.StorageError):
                storage.open_linux_destination(str(nested / "new" / "out.mp4"),
                                               output_dir=str(root), create=True)
        self.assertFalse((nested / "new").exists())
        with mock.patch.object(storage_linux, "_mount_record", return_value=("nfs", "rw", "rw")):
            reason = storage.check_destination_policy(str(self.final))
            self.assertIn("nfs", reason)
            self.assertIsNone(storage.destination_pool(str(self.work)))

    def test_scratch_replacement_and_name_only_cleanup_never_touch_foreign(self):
        lookalike = self.work / ".vo-abcdefabcdef.mp4"
        lookalike.write_bytes(b"not owned")
        self.assertFalse(storage.discard_scratch(str(lookalike)))
        self.assertEqual(lookalike.read_bytes(), b"not owned")
        with storage.open_linux_destination(str(self.final), create=True) as dest:
            with dest.create_scratch() as scratch:
                own = Path(scratch.path)
                own.write_bytes(b"encoded")
                scratch.seal()
                own.rename(own.with_name("detached"))
                own.write_bytes(b"foreign same path")
                result = storage.publish_no_replace(scratch.path, str(self.final),
                                                    owned_scratch=scratch)
                self.assertTrue(result.blocked, result.reason)
            self.assertTrue(scratch.cleanup_error)
            self.assertEqual(own.read_bytes(), b"foreign same path")
            self.assertFalse(self.final.exists())

    def test_publish_rejects_unsealed_and_symlink_scratch(self):
        foreign = self.work / "foreign"
        foreign.write_bytes(b"even through symlink")
        with storage.open_linux_destination(str(self.final), create=True) as dest:
            with dest.create_scratch() as scratch:
                Path(scratch.path).symlink_to(foreign)
                with self.assertRaises(storage.StorageError):
                    scratch.seal()
                result = storage.publish_no_replace(scratch.path, str(self.final),
                                                    owned_scratch=scratch)
                self.assertTrue(result.blocked, result.reason)
            self.assertTrue(scratch.cleanup_error)
        self.assertEqual(foreign.read_bytes(), b"even through symlink")
        self.assertFalse(self.final.exists())

    def test_no_fallback_for_missing_noreplace_support_or_cross_mount(self):
        for code in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL, errno.EXDEV):
            with self.subTest(code=code):
                with storage.open_linux_destination(str(self.final), create=True) as dest:
                    with dest.create_scratch() as scratch:
                        scratch.write_bytes(b"encoded")
                        scratch.seal()
                        with mock.patch.object(storage_linux, "_rename_no_replace",
                                               side_effect=OSError(code, os.strerror(code))):
                            result = storage.publish_no_replace(scratch.path, str(self.final),
                                                                owned_scratch=scratch)
                        self.assertTrue(result.blocked, result.reason)
                        self.assertFalse(self.final.exists())

    def test_cancel_before_gate_grant_keeps_existing_files(self):
        gate = storage.PublishGate()
        with storage.open_linux_destination(str(self.final), create=True) as dest:
            with dest.create_scratch() as scratch:
                scratch.write_bytes(b"encoded")
                scratch.seal()
                self.assertTrue(gate.request_cancel())
                self.assertFalse(gate.acquire_publish())
            self.assertFalse(Path(scratch.path).exists())
        self.assertFalse(self.final.exists())

    def test_report_uses_same_policy_and_preserves_foreign_file(self):
        final = self.work / "report-dir" / "summary.json"
        published = storage.publish_report_no_replace(str(final), '{"проверено": true}')
        self.assertTrue(published.ok, published.reason)
        self.assertEqual(final.read_text(encoding="utf-8"), '{"проверено": true}')
        conflict = storage.publish_report_no_replace(str(final), b"new bytes")
        self.assertTrue(conflict.conflict, conflict.reason)
        self.assertEqual(final.read_text(encoding="utf-8"), '{"проверено": true}')
        self.assertEqual(list(final.parent.iterdir()), [final])

    def _race(self, sentinel):
        ctx = multiprocessing.get_context("spawn")
        ready, results, start = ctx.Queue(), ctx.Queue(), ctx.Event()
        workers = [ctx.Process(target=_publisher, args=(str(self.final), ready, start, results, data))
                   for data in (b"first", b"second")]
        try:
            for child in workers:
                child.start()
            self.assertEqual({ready.get(timeout=15), ready.get(timeout=15)}, {b"first", b"second"})
            if sentinel:
                self.final.write_bytes(b"external file")
            start.set()
            outcomes = [results.get(timeout=15), results.get(timeout=15)]
            for child in workers:
                child.join(15)
                self.assertEqual(child.exitcode, 0)
            return outcomes
        finally:
            start.set()
            for child in workers:
                if child.is_alive():
                    child.terminate()
                    child.join(5)
            ready.close()
            results.close()

    def test_two_processes_leave_exactly_one_result(self):
        outcomes = self._race(False)
        self.assertEqual(sum(ok for ok, _, _ in outcomes), 1, outcomes)
        self.assertEqual(sum(conflict for _, conflict, _ in outcomes), 1, outcomes)
        self.assertIn(self.final.read_bytes(), (b"first", b"second"))

    def test_two_processes_preserve_late_sentinel(self):
        outcomes = self._race(True)
        self.assertTrue(all(conflict for _, conflict, _ in outcomes), outcomes)
        self.assertEqual(self.final.read_bytes(), b"external file")


if __name__ == "__main__":
    unittest.main()
