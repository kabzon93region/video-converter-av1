"""V11: релизный smoke и проверка кандидата (без реальной медиатеки).

Измерения на GPU/VR/UNC — NOT RUN; здесь только воспроизводимость сборки,
self-test и отсутствие _MEI при ограниченном TMP.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for path in (PROJECT_ROOT, TESTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import support  # noqa: E402

EXE = PROJECT_ROOT / "dist" / "vo-onedir" / "vo" / "vo.exe"


class ReleaseSmokeTest(unittest.TestCase):
    @unittest.skipUnless(EXE.is_file(), "onedir ещё не собран")
    def test_onedir_self_test_without_mei(self):
        work = support.new_work_dir("release-smoke")
        try:
            env = os.environ.copy()
            env["TEMP"] = str(work)
            env["TMP"] = str(work)
            completed = subprocess.run(
                [str(EXE), "--self-test"], cwd=str(work), env=env,
                capture_output=True, text=True, timeout=120,
                creationflags=0x08000000 if sys.platform == "win32" else 0,
            )
            self.assertEqual(completed.returncode, 0,
                             f"rc={completed.returncode}\n{completed.stderr[-1000:]}")
            self.assertEqual(list(work.glob("_MEI*")), [])
        finally:
            support.cleanup_work_dir(work)

    def test_expected_release_assets_documented(self):
        matrix = PROJECT_ROOT / "tasks" / "verification-matrix.md"
        self.assertTrue(matrix.exists(), "нет tasks/verification-matrix.md")
        text = matrix.read_text(encoding="utf-8").lower()
        for marker in ("v08", "v09", "v10", "v11", "not run", "rollback"):
            self.assertIn(marker, text, marker)


if __name__ == "__main__":
    unittest.main()
