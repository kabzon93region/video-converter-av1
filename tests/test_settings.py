"""V09: версионированные настройки, безопасная запись и геометрия."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for path in (PROJECT_ROOT, TESTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from vo_core import settings as cfg  # noqa: E402
import support  # noqa: E402


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("settings")

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_diagnostic_results_roundtrip(self):
        data = {"libx264": {"family": "h264", "status": "ok", "fps": 20.0, "detail": ""}}
        self.assertTrue(cfg.save_settings(cfg.Settings(diagnostics=data), self.work)[0])
        self.assertEqual(cfg.load_settings(self.work).settings.diagnostics, data)

    def test_missing_file_defaults(self):
        result = cfg.load_settings(self.work)
        self.assertEqual(result.status, "defaults")
        self.assertEqual(result.settings.version, cfg.SETTINGS_VERSION)

    def test_roundtrip_and_atomic_replace(self):
        original = cfg.Settings(encoder="libx265", preset="medium", crf=24,
                                height_filter=1080, folder="Z:\\video")
        ok, detail = cfg.save_settings(original, self.work)
        self.assertTrue(ok, detail)
        loaded = cfg.load_settings(self.work)
        self.assertEqual(loaded.status, "loaded")
        self.assertEqual(loaded.settings.encoder, "libx265")
        self.assertEqual(loaded.settings.height_filter, 1080)
        self.assertFalse(any(p.name.startswith(".settings-") for p in self.work.iterdir()))

    def test_invalid_utf8_and_bad_version_do_not_crash(self):
        path = self.work / "settings.json"
        path.write_bytes(b"\xff\xfe{not utf8")
        first = cfg.load_settings(self.work)
        self.assertEqual(first.status, "corrupted")
        self.assertEqual(first.settings.version, cfg.SETTINGS_VERSION)
        path.write_text('{"version":"abc","encoder":"libx264"}', encoding="utf-8")
        second = cfg.load_settings(self.work)
        self.assertEqual(second.status, "corrupted")
        self.assertEqual(second.settings.encoder, "libaom-av1")
        path.write_text('{"version":1e999}', encoding="utf-8")
        third = cfg.load_settings(self.work)
        self.assertEqual(third.status, "corrupted")
        self.assertEqual(third.settings.version, cfg.SETTINGS_VERSION)

    def test_non_finite_numeric_fields_are_clamped_not_crash(self):
        path = self.work / "settings.json"
        path.write_text(
            '{"version":1,"crf":1e999,"height_filter":1e999,'
            '"min_bitrate":1e999,"max_bitrate":1e999}',
            encoding="utf-8",
        )
        result = cfg.load_settings(self.work)
        self.assertEqual(result.status, "loaded")
        self.assertEqual(result.settings.crf, 30)
        self.assertEqual(result.settings.height_filter, 720)
        self.assertEqual(result.settings.min_bitrate, 0)
        self.assertEqual(result.settings.max_bitrate, 0)
        ok, detail = cfg.save_settings(cfg.Settings(crf=1e999), self.work)
        self.assertTrue(ok, detail)

    def test_bitrate_fields_roundtrip_and_old_file_defaults(self):
        original = cfg.Settings(encoder="libx265", bitrate=45,
                                min_bitrate=10, max_bitrate=50)
        ok, detail = cfg.save_settings(original, self.work)
        self.assertTrue(ok, detail)
        loaded = cfg.load_settings(self.work)
        self.assertEqual(loaded.settings.bitrate, 45)
        self.assertEqual(loaded.settings.min_bitrate, 10)
        self.assertEqual(loaded.settings.max_bitrate, 50)
        path = self.work / "settings.json"
        path.write_text('{"version":1,"encoder":"libx265"}', encoding="utf-8")
        old = cfg.load_settings(self.work)
        self.assertEqual((old.settings.bitrate, old.settings.min_bitrate,
                          old.settings.max_bitrate), (0, 0, 0))

    def test_atomic_failure_keeps_old_file_and_no_temp(self):
        from unittest import mock
        path = self.work / "settings.json"
        self.assertTrue(cfg.save_settings(cfg.Settings(encoder="libx264"), self.work)[0])
        before = path.read_text(encoding="utf-8")
        with mock.patch.object(cfg.os, "replace", side_effect=OSError("simulated")):
            ok, detail = cfg.save_settings(cfg.Settings(encoder="libx265"), self.work)
        self.assertFalse(ok)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertFalse(any(p.name.startswith(".settings-") for p in self.work.iterdir()))

    def test_small_screen_geometry_fits(self):
        geometry = cfg.safe_geometry("9000x9000+9999+9999", 640, 480)
        width, height = (int(part) for part in geometry.split("+")[0].split("x"))
        self.assertLessEqual(width, 640)
        self.assertLessEqual(height, 480)
        self.assertTrue(geometric_re := (width >= 480 and height >= 360), geometry)

    def test_corrupted_json_is_preserved(self):
        path = self.work / "settings.json"
        path.write_text("{broken", encoding="utf-8")
        result = cfg.load_settings(self.work)
        self.assertEqual(result.status, "corrupted")
        self.assertTrue(path.exists(), "битый JSON не должен удаляться")
        self.assertTrue(any(p.name.startswith("settings.json.corrupt-")
                            for p in self.work.iterdir()))

    def test_old_version_migrates_and_clamps(self):
        path = self.work / "settings.json"
        path.write_text(json.dumps({"version": 0, "crf": 999, "height_filter": -5,
                                    "min_bitrate": 20, "max_bitrate": 10,
                                    "encoder": 123}), encoding="utf-8")
        result = cfg.load_settings(self.work)
        self.assertEqual(result.status, "migrated")
        self.assertEqual(result.settings.version, cfg.SETTINGS_VERSION)
        self.assertEqual(result.settings.crf, 40)
        self.assertEqual(result.settings.height_filter, 0)
        self.assertEqual((result.settings.min_bitrate, result.settings.max_bitrate), (0, 0))
        self.assertEqual(result.settings.encoder, "")

    def test_readonly_directory_returns_error_without_touching_file(self):
        path = self.work / "settings.json"
        path.write_text('{"encoder":"libx264"}', encoding="utf-8")
        target = self.work / "readonly"
        target.mkdir()
        readonly_file = target / "settings.json"
        readonly_file.write_text('{"encoder":"libx264"}', encoding="utf-8")
        os.chmod(readonly_file, 0o444)
        try:
            ok, detail = cfg.save_settings(cfg.Settings(encoder="libx265"), target)
            if os.name == "nt":
                # Windows: read-only файл не заменяется, но каталог может быть доступен.
                self.assertFalse(ok)
                self.assertTrue(readonly_file.exists())
            else:
                self.assertFalse(ok)
        finally:
            os.chmod(readonly_file, 0o666)

    def test_geometry_is_kept_on_screen(self):
        self.assertEqual(cfg.safe_geometry("900x700+100+100", 1920, 1080), "900x700+100+100")
        self.assertEqual(cfg.safe_geometry("9000x9000+9999+9999", 1366, 768),
                         "1326x688+40+80")
        self.assertEqual(cfg.safe_geometry("900x700+100+100", 1366, 768),
                         "900x688+100+80")
        fallback = cfg.safe_geometry("bad", 1366, 768)
        self.assertRegex(fallback, r"^\d+x\d+\+\d+\+\d+$")
        self.assertIn("900x688", fallback)

    def test_no_media_or_delete_permission_in_settings(self):
        data = json.loads(json.dumps(cfg.Settings().__dict__))
        self.assertNotIn("delete", json.dumps(data).lower())
        self.assertNotIn("tmp", json.dumps(data).lower())
        self.assertNotIn("media", json.dumps(data).lower())

    def test_long_unicode_folder_roundtrip(self):
        long_path = "Z:\\" + "Очень длинная папка\\" * 20 + "видео"
        settings = cfg.Settings(folder=long_path)
        self.assertTrue(cfg.save_settings(settings, self.work)[0])
        self.assertEqual(cfg.load_settings(self.work).settings.folder, long_path)


if __name__ == "__main__":
    unittest.main()
