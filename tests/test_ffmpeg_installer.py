"""Установщик FFmpeg: без сети, на синтетическом zip и fake-версиях."""

from __future__ import annotations

import hashlib
import shutil
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import support  # noqa: E402
from vo_core import ffmpeg_installer as installer  # noqa: E402


class FfmpegInstallerTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("ffmpeg-installer")
        self.base = self.work / "appdata"
        self.target = self.base

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def _archive(self) -> Path:
        path = self.work / "ffmpeg-test.zip"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("ffmpeg-9.9-test/bin/ffmpeg.exe", b"fake-ffmpeg")
            zf.writestr("ffmpeg-9.9-test/bin/ffprobe.exe", b"fake-ffprobe")
            zf.writestr("ffmpeg-9.9-test/bin/avcodec-61.dll", b"fake-dll")
            zf.writestr("ffmpeg-9.9-test/README.txt", b"ignored")
        return path

    def _version(self, path: str) -> str:
        name = Path(path).name
        if name == "ffmpeg.exe":
            return "ffmpeg version 9.9-test Copyright test"
        if name == "ffprobe.exe":
            return "ffprobe version 9.9-test Copyright test"
        raise AssertionError(f"неожиданный exe: {path}")

    def _run_install(self, archive: Path, expected: str | None = None, **kwargs):
        digest = expected if expected is not None else hashlib.sha256(archive.read_bytes()).hexdigest()

        def fake_download(_url, dest, *, timeout=0, progress=None, cancel=None):
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(archive, dest)
            return dest.stat().st_size

        with mock.patch.object(installer, "fetch_latest_version", return_value="9.9-test"), \
                mock.patch.object(installer, "fetch_expected_sha256", return_value=digest), \
                mock.patch.object(installer, "_download", side_effect=fake_download):
            return installer.install_latest(
                install_root=self.base, version_runner=self._version, **kwargs)

    def test_installs_into_active_root_and_preserves_neighbors(self):
        old = self.target / "bin"
        old.mkdir(parents=True)
        (old / "ffmpeg.exe").write_bytes(b"old")
        (old / "ffprobe.exe").write_bytes(b"old")
        (self.base / "vo.exe").write_bytes(b"keep-root")
        events = []
        result = self._run_install(self._archive(), progress=lambda *args: events.append(args))
        self.assertTrue(result.updated)
        self.assertEqual(result.version, "9.9-test")
        self.assertIn(("latest", "9.9-test", 0, None), events)
        self.assertEqual((self.base / "vo.exe").read_bytes(), b"keep-root")
        self.assertEqual((self.target / "bin" / "ffmpeg.exe").read_bytes(), b"fake-ffmpeg")
        self.assertEqual((self.target / "bin" / "ffprobe.exe").read_bytes(), b"fake-ffprobe")
        self.assertEqual((self.target / "bin" / "avcodec-61.dll").read_bytes(), b"fake-dll")
        self.assertFalse((self.target / "bin" / "old").exists())
        self.assertFalse(list(self.base.glob(".ffmpeg-*")), "staging/backup не убраны")

    def test_checksum_mismatch_keeps_old_installation(self):
        old = self.target / "bin"
        old.mkdir(parents=True)
        (old / "ffmpeg.exe").write_bytes(b"old")
        (old / "ffprobe.exe").write_bytes(b"old")
        (self.base / "marker.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(installer.InstallError):
            self._run_install(self._archive(), expected="0" * 64)
        self.assertEqual((old / "ffmpeg.exe").read_bytes(), b"old")
        self.assertEqual((self.base / "marker.txt").read_text(encoding="utf-8"), "keep")
        self.assertFalse(list(self.base.glob(".ffmpeg-*")), "staging не убран после ошибки")

    def test_same_version_is_not_downloaded(self):
        old = self.target / "bin"
        old.mkdir(parents=True)
        (old / "ffmpeg.exe").write_bytes(b"old")
        (old / "ffprobe.exe").write_bytes(b"old")
        with mock.patch.object(installer, "fetch_latest_version", return_value="9.9-test"), \
                mock.patch.object(installer, "fetch_expected_sha256", return_value="0" * 64), \
                mock.patch.object(installer, "_run_version", return_value="ffmpeg version 9.9-test Copyright"), \
                mock.patch.object(installer, "_download") as download:
            result = installer.install_latest(install_root=self.base, version_runner=self._version)
        self.assertFalse(result.updated)
        download.assert_not_called()
        self.assertEqual((old / "ffmpeg.exe").read_bytes(), b"old")

    def test_cancel_before_download_leaves_target_untouched(self):
        old = self.target / "bin"
        old.mkdir(parents=True)
        (old / "ffmpeg.exe").write_bytes(b"old")
        (old / "ffprobe.exe").write_bytes(b"old")
        with self.assertRaises(installer.InstallCancelled):
            installer.install_latest(install_root=self.base, cancel=lambda: True)
        self.assertEqual((old / "ffmpeg.exe").read_bytes(), b"old")

    def test_active_root_is_parent_of_bin(self):
        self.assertEqual(
            installer.active_install_root(r"C:\ffmpeg\bin\ffmpeg.exe"),
            Path(r"C:\ffmpeg"))
        self.assertEqual(
            installer.active_install_root(r"C:\tools\ffmpeg.exe"),
            Path(r"C:\tools"))

    def test_sha256_parser_rejects_garbage(self):
        with self.assertRaises(installer.InstallError):
            installer._parse_sha256(b"not-a-sha")
        self.assertEqual(installer._parse_sha256(b"a" * 64 + b"  file.zip"), "a" * 64)


if __name__ == "__main__":
    unittest.main()
