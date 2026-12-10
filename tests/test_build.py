"""V08: безопасная onedir-сборка и установщик без скрытых изменений системы."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class BuildScriptsTest(unittest.TestCase):
    def test_build_does_not_delete_or_install(self):
        text = (PROJECT_ROOT / "build.cmd").read_text(encoding="utf-8", errors="replace")
        for forbidden in ("setx", "pip install", "pip install --upgrade",
                          "rmdir /s /q dist", "del vo.spec", "--onefile"):
            self.assertNotIn(forbidden, text.lower(), forbidden)
        self.assertIn("dist\\vo-onedir", text)
        self.assertIn("PyInstaller", text)

    def test_installer_does_not_change_path(self):
        text = (PROJECT_ROOT / "install.cmd").read_text(encoding="utf-8", errors="replace")
        self.assertNotIn("setx", text.lower())
        self.assertNotIn("pip install --upgrade", text.lower())
        self.assertNotIn("pip cache purge", text.lower())
        self.assertIn("VO_FFMPEG_DIR", text)

    def test_installer_does_not_unpack_ffmpeg(self):
        path = PROJECT_ROOT / "install.cmd"
        raw = path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM перед @chcp ломает первую строку CMD")
        text = raw.decode("utf-8", errors="replace")
        for forbidden in ("Expand-Archive", "ffmpeg.zip", 'mkdir "C:\\ffmpeg"',
                          "C:\\ffmpeg"):
            self.assertNotIn(forbidden, text, f"install.cmd не должен распаковывать FFmpeg: {forbidden}")
        self.assertIn("FFmpeg не найден", text)
        self.assertIn("exit /b 1", text)

    def test_spec_is_onedir(self):
        text = (PROJECT_ROOT / "vo.spec").read_text(encoding="utf-8")
        self.assertIn("COLLECT(", text)
        self.assertIn("exclude_binaries=True", text)
        self.assertNotIn("--onefile", text)
        self.assertNotIn("runtime_tmpdir", text)

    def test_self_test_entrypoint_present(self):
        text = (PROJECT_ROOT / "vo.py").read_text(encoding="utf-8")
        self.assertIn('"--self-test"', text)
        self.assertIn("SELF-TEST OK", text)


if __name__ == "__main__":
    unittest.main()
