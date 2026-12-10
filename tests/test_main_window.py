"""V09: перенос настроек в виджеты и вспомогательный текст окна без Tk."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from vo_ui import main_window  # noqa: E402
from vo_core import diagnostics  # noqa: E402
from vo_core import settings as cfg  # noqa: E402


class FakeEntry:
    def __init__(self, value=""):
        self.value = value

    def delete(self, *_):
        self.value = ""

    def insert(self, _index, value):
        self.value = str(value)

    def get(self):
        return self.value


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeRoot:
    def __init__(self):
        self.geometry_value = ""

    def geometry(self, value=None):
        if value is not None:
            self.geometry_value = value
        return self.geometry_value


class MainWindowHelpersTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="vo-main-window-")
        self.env = mock.patch.dict(os.environ, {"LOCALAPPDATA": self.temp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_load_into_widgets_clamps_geometry(self):
        cfg.save_settings(cfg.Settings(geometry="9000x9000+9999+9999"),
                          os.path.join(self.temp.name, "VideoOrganizer"))
        widgets = {
            "root": FakeRoot(), "encoder_var": FakeVar("libsvtav1"),
            "encoder_options": ("libx264", "libx265"),
            "preset_entry": FakeEntry(), "crf_entry": FakeEntry(),
            "height_entry": FakeEntry(), "folder_entry": FakeEntry(),
        }
        result = main_window.load_into_widgets(widgets, screen_width=1366, screen_height=768)
        self.assertIn(result.status, ("defaults", "loaded", "corrupted", "readonly"))
        self.assertRegex(widgets["root"].geometry_value, r"\d+x\d+\+\d+\+\d+")
        # encoder не из списка не применяется, поэтому остаётся прежним.
        self.assertEqual(widgets["encoder_var"].get(), "libsvtav1")

    def test_parameter_help_lists_every_window_control(self):
        text = main_window.parameter_help_text()
        for label in ("Тест", "FFmpeg", "Кодек", "Preset", "CRF/CQ", "Потолок HEVC",
                      "LP SVT", "1–6", "авто", "ОЗУ", "Высота", "Кодек исх.",
                      "Мин/Макс битр.", "Папка", "Обзор", "Предпросмотр", "Аудио",
                      "Исходники сохраняются", "Удалять исходник"):
            self.assertIn(label, text)

    def test_codec_choices_show_last_result_and_fit_all_rows(self):
        ok = diagnostics.DiagnosticResult("hevc_nvenc", "hevc", "ok", fps=155.25)
        no_fps = diagnostics.DiagnosticResult("hevc_qsv", "hevc", "ok")
        unavailable = diagnostics.DiagnosticResult("hevc_vaapi", "hevc", "unavailable")
        error = diagnostics.DiagnosticResult("hevc_amf", "hevc", "error")
        self.assertEqual(main_window.codec_choice_label("libx265"), "libx265")
        self.assertEqual(main_window.codec_choice_label("hevc_nvenc", ok),
                         "hevc_nvenc — 155.2 fps")
        self.assertEqual(main_window.codec_choice_label("hevc_qsv", no_fps),
                         "hevc_qsv — ok (fps нет)")
        self.assertEqual(main_window.codec_choice_label("hevc_vaapi", unavailable),
                         "hevc_vaapi — недоступен")
        self.assertEqual(main_window.codec_choice_label("hevc_amf", error),
                         "hevc_amf — ошибка")
        # В реестре 15 кодеков; Tk по умолчанию показывает 10, скрывая HEVC.
        self.assertEqual(main_window.codec_list_height(15), 15)
        self.assertEqual(main_window.codec_list_height(0), 1)
        self.assertEqual(main_window.codec_list_height(50), 20)

    def test_window_close_action_depends_on_active_job_and_tray(self):
        self.assertEqual(main_window.window_close_action(True, True), "withdraw")
        self.assertEqual(main_window.window_close_action(True, False), "close")
        self.assertEqual(main_window.window_close_action(False, True), "close")
        self.assertEqual(main_window.window_close_action(False, False), "close")

    def test_friendly_ffmpeg_version_explains_git_build(self):
        line = ("ffmpeg version N-118443-gf00a08c0ce-20250207 "
                "Copyright (c) 2000-2025 the FFmpeg developers")
        self.assertEqual(main_window.friendly_ffmpeg_version(line),
                         "N-118443 (git-сборка от 07.02.2025)")
        self.assertEqual(main_window.friendly_ffmpeg_version("9.1"), "9.1")
        self.assertEqual(main_window.friendly_ffmpeg_version(""), "неизвестно")

    def test_target_info_text_shows_codec_and_bitrate(self):
        self.assertEqual(main_window.target_info_text("hevc_nvenc", 47),
                         "Целевой: hevc_nvenc | 47 Мбит/с")
        self.assertEqual(main_window.target_info_text("hevc_nvenc", 20, capped=True),
                         "Целевой: hevc_nvenc | 20 Мбит/с (по исходнику)")
        self.assertEqual(main_window.target_info_text("hevc_nvenc", 24, note="AV1 +20%"),
                         "Целевой: hevc_nvenc | 24 Мбит/с (AV1 +20%)")
        self.assertEqual(main_window.target_info_text("libx265", 0),
                         "Целевой: libx265 | CRF/CQ")

    def test_bitrate_widgets_are_saved_and_restored(self):
        widgets = {
            "encoder_var": FakeVar("libx265"),
            "preset_entry": FakeEntry("medium"),
            "crf_entry": FakeEntry("24"),
            "height_entry": FakeEntry("1080"),
            "bitrate_entry": FakeEntry("45"),
            "min_bitrate_entry": FakeEntry("10"),
            "max_bitrate_entry": FakeEntry("50"),
            "folder_entry": FakeEntry("Z:\\video"),
        }
        ok, detail = main_window.save_from_widgets(FakeRoot(), widgets)
        self.assertTrue(ok, detail)
        target = {
            "root": FakeRoot(), "encoder_options": ("libx265",),
            "encoder_var": FakeVar("libx265"),
            "preset_entry": FakeEntry(), "crf_entry": FakeEntry(),
            "height_entry": FakeEntry(), "bitrate_entry": FakeEntry(),
            "min_bitrate_entry": FakeEntry(), "max_bitrate_entry": FakeEntry(),
            "folder_entry": FakeEntry(),
        }
        main_window.load_into_widgets(target, screen_width=1920, screen_height=1080)
        self.assertEqual(target["bitrate_entry"].get(), "45")
        self.assertEqual(target["min_bitrate_entry"].get(), "10")
        self.assertEqual(target["max_bitrate_entry"].get(), "50")


if __name__ == "__main__":
    unittest.main()
