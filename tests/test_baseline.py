"""V00: базовая линия и безопасный тестовый контур.

Проверяет окружение, синтетические фикстуры, изоляцию рабочих каталогов,
чистоту импорта новых модулей и целостность снимка baseline. Ни один тест
не открывает GUI и не обращается к реальной медиатеке.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import support  # noqa: E402  (путь к tests добавляется выше)

BASELINE_DIR = PROJECT_ROOT / "tasks" / "baseline" / "V00-baseline"
FAKE_FFMPEG = TESTS_DIR / "fake_ffmpeg.py"
MAX_FIXTURE_BYTES = 300_000


class EnvironmentBaselineTest(unittest.TestCase):
    def test_python_version_meets_pinned_requirements(self):
        """Минимальный Python определяется закреплёнными зависимостями (numpy 2.4)."""
        self.assertGreaterEqual(
            sys.version_info[:2],
            (3, 11),
            f"закреплённые зависимости требуют Python >= 3.11, найден {sys.version.split()[0]}",
        )

    def test_ffmpeg_and_ffprobe_are_available(self):
        for name in ("ffmpeg", "ffprobe"):
            with self.subTest(tool=name):
                path = support.tool_path(name)
                if not path:
                    self.skipTest(f"{name} не найден в PATH")
                version = support.tool_version(name)
                self.assertTrue(version, f"{name}: не удалось получить версию")
                self.assertIn(name, version.lower())

    def test_fixtures_are_short_synthetic_and_valid(self):
        generated = support.ensure_fixtures()
        stored = support.load_fixture_manifest()
        manifest = stored.get("fixtures") or {}
        self.assertEqual(set(manifest), set(generated), "манифест фикстур не совпадает с файлами")
        self.assertEqual(stored.get("generator"), "tests/support.py")
        self.assertTrue(stored.get("ffmpeg_version"))
        for name, record in manifest.items():
            with self.subTest(fixture=name):
                path = support.FIXTURES_DIR / name
                self.assertTrue(path.is_file(), f"нет фикстуры {path}")
                self.assertTrue(
                    str(path.resolve()).startswith(str(PROJECT_ROOT)), "фикстура вне проекта"
                )
                self.assertLess(path.stat().st_size, MAX_FIXTURE_BYTES)
                summary = record["summary"]
                self.assertLessEqual(summary["duration"], 1.5)
                self.assertGreaterEqual(summary["video_streams"], 1)
                self.assertEqual(support.sha256_file(path), record["sha256"])
                expected = support.FIXTURE_SPECS[name]["expect"]
                for key, value in expected.items():
                    self.assertEqual(summary[key], value, f"{name}: {key}")

    def test_work_root_is_on_project_drive_not_system_temp(self):
        work_root = support.WORK_ROOT.resolve()
        self.assertTrue(str(work_root).startswith(str(PROJECT_ROOT)), str(work_root))
        system_temp = Path(tempfile.gettempdir()).resolve()
        self.assertFalse(str(work_root).startswith(str(system_temp)), str(work_root))
        work_dir = support.new_work_dir("baseline-work")
        try:
            self.assertTrue(str(work_dir.resolve()).startswith(str(work_root)))
            self.assertTrue(work_dir.is_dir())
        finally:
            support.cleanup_work_dir(work_dir)
        self.assertFalse(work_dir.exists())

    def test_new_module_import_does_not_create_gui_or_logs(self):
        work_dir = support.new_work_dir("import-purity")
        logs_dir = PROJECT_ROOT / "logs"
        logs_before = sorted(p.name for p in logs_dir.iterdir()) if logs_dir.is_dir() else []
        root_before = sorted(p.name for p in PROJECT_ROOT.iterdir())
        try:
            code = (
                "import json, os, sys\n"
                "import vo_core\n"
                "print('RESULT ' + json.dumps({\n"
                "    'tkinter': 'tkinter' in sys.modules,\n"
                "    'files': sorted(os.listdir('.')),\n"
                "}))\n"
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = str(PROJECT_ROOT)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            result = subprocess.run(
                [sys.executable, "-B", "-c", code],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                env=env,
                **support.SUBPROCESS_KWARGS,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout.split("RESULT ", 1)[1].strip())
            self.assertFalse(payload["tkinter"], "импорт vo_core поднял Tkinter")
            self.assertEqual(payload["files"], [], f"импорт создал файлы: {payload['files']}")
            logs_after = sorted(p.name for p in logs_dir.iterdir()) if logs_dir.is_dir() else []
            self.assertEqual(logs_after, logs_before, "импорт vo_core создал лог")
            root_after = sorted(p.name for p in PROJECT_ROOT.iterdir())
            self.assertEqual(root_after, root_before, "импорт vo_core изменил корень проекта")
        finally:
            support.cleanup_work_dir(work_dir)

    def test_vo_py_compiles(self):
        source = (PROJECT_ROOT / "vo.py").read_text(encoding="utf-8")
        compile(source, "vo.py", "exec")  # синтаксис без запуска GUI
        # С V01 удаление исходников удалено полностью; проверка живёт в
        # tests/test_output_plan.py::VoPySafetyGuardTest.
        self.assertNotIn("delete_var", source)

    def test_baseline_snapshot_is_intact(self):
        sums_path = BASELINE_DIR / "SHA256SUMS.txt"
        self.assertTrue(sums_path.is_file(), f"нет снимка baseline: {sums_path}")
        lines = [line.strip() for line in sums_path.read_text(encoding="ascii").splitlines() if line.strip()]
        self.assertEqual(len(lines), 18, "снимок baseline должен содержать 18 файлов")
        for line in lines:
            digest, relative = line.split("  ", 1)
            target = BASELINE_DIR / relative
            with self.subTest(file=relative):
                self.assertTrue(target.is_file(), f"нет файла снимка {relative}")
                self.assertEqual(support.sha256_file(target), digest, f"хеш снимка {relative}")
        self.assertTrue((BASELINE_DIR / "vo.py").is_file())
        self.assertTrue((BASELINE_DIR / "vo.spec").is_file())
        # Старая сборка и архив FFmpeg не должны меняться: фиксируем хеш и размер.
        artifacts_path = BASELINE_DIR / "ARTIFACTS-SHA256.txt"
        self.assertTrue(artifacts_path.is_file())
        artifact_lines = [
            line.strip() for line in artifacts_path.read_text(encoding="ascii").splitlines() if line.strip()
        ]
        self.assertEqual(len(artifact_lines), 3)
        for line in artifact_lines:
            digest, rest = line.split("  ", 1)
            relative, size_part = rest.rsplit("  ", 1)
            target = PROJECT_ROOT / relative
            with self.subTest(artifact=relative):
                self.assertTrue(target.is_file(), f"исчез артефакт baseline {relative}")
                self.assertEqual(support.sha256_file(target), digest, f"артефакт {relative} изменён")
                self.assertEqual(target.stat().st_size, int(size_part.split("=", 1)[1]))

    def test_fake_ffmpeg_contract(self):
        work_dir = support.new_work_dir("fake-ffmpeg")
        try:
            output = work_dir / "out.mp4"
            ok = support.run_process(
                [sys.executable, FAKE_FFMPEG, "-y", "-i", "in.mp4", "-progress", "pipe:1", str(output)],
                env={"FAKE_FFMPEG_MODE": "ok"},
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(output.stat().st_size, 4096)
            self.assertIn("frame=10", ok.stdout)

            failed = support.run_process(
                [sys.executable, FAKE_FFMPEG, "-y", "-i", "in.mp4", str(work_dir / "bad.mp4")],
                env={"FAKE_FFMPEG_MODE": "fail"},
            )
            self.assertEqual(failed.returncode, 1)
            self.assertIn("simulated failure", failed.stderr)

            empty_output = work_dir / "empty.mp4"
            empty = support.run_process(
                [sys.executable, FAKE_FFMPEG, "-y", str(empty_output)],
                env={"FAKE_FFMPEG_MODE": "empty"},
            )
            self.assertEqual(empty.returncode, 0)
            self.assertEqual(empty_output.stat().st_size, 0)

            missing = work_dir / "never.mp4"
            no_output = support.run_process(
                [sys.executable, FAKE_FFMPEG, "-y", str(missing)],
                env={"FAKE_FFMPEG_MODE": "no_output"},
            )
            self.assertEqual(no_output.returncode, 0)
            self.assertFalse(missing.exists())
        finally:
            support.cleanup_work_dir(work_dir)

    def test_fake_ffmpeg_parses_output_argument(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("fake_ffmpeg_under_test", FAKE_FFMPEG)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        parsed = module.parse_ffmpeg_args(
            ["-y", "-i", "in.mp4", "-t", "5", "-progress", "pipe:1", "D:/out.mp4"]
        )
        self.assertEqual(parsed["inputs"], ["in.mp4"])
        self.assertEqual(parsed["output"], "D:/out.mp4")
        self.assertEqual(parsed["duration"], 5.0)
        self.assertTrue(parsed["has_progress_pipe"])
        null_sink = module.parse_ffmpeg_args(["-i", "in.mp4", "-f", "null", "-"])
        self.assertIsNone(null_sink["output"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
