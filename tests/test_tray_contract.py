"""V10: контракт трея на fake-адаптере; реальный Explorer — NOT RUN."""

from __future__ import annotations

import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from vo_ui import tray  # noqa: E402


class TrayContractTest(unittest.TestCase):
    def test_fake_lifecycle_callbacks(self):
        calls = []
        handlers = tray.TrayHandlers(
            show=lambda: calls.append("show"),
            hide=lambda: calls.append("hide"),
            stop=lambda: calls.append("stop"),
            exit=lambda: calls.append("exit"),
        )
        adapter = tray.FakeTray(handlers)
        self.assertTrue(adapter.start())
        self.assertEqual(adapter.icons, 1)
        adapter.click("hide")
        adapter.click("show")
        adapter.click("stop")
        adapter.click("exit")
        self.assertEqual(calls, ["hide", "show", "stop", "exit"])
        adapter.stop()
        self.assertFalse(adapter.state.registered)

    def test_no_duplicate_icon(self):
        adapter = tray.FakeTray()
        self.assertTrue(adapter.start())
        self.assertTrue(adapter.start())
        self.assertEqual(adapter.icons, 1)

    def test_failed_registration_keeps_window_visible(self):
        adapter = tray.FakeTray(fail="нет оболочки")
        self.assertFalse(adapter.start())
        self.assertFalse(adapter.state.registered)
        self.assertFalse(adapter.state.visible)
        self.assertIn("оболочки", adapter.state.error)

    def test_missing_library_falls_back_to_null(self):
        adapter = tray.NullTray()
        self.assertFalse(adapter.available)
        self.assertFalse(adapter.start())
        adapter.set_visible(True)
        self.assertFalse(adapter.state.visible)

    def test_stop_during_job_is_explicit_callback(self):
        stopped = []
        adapter = tray.FakeTray(tray.TrayHandlers(stop=lambda: stopped.append(True)))
        adapter.start()
        adapter.click("stop")
        self.assertEqual(stopped, [True])

    def test_exit_removes_icon(self):
        adapter = tray.FakeTray(tray.TrayHandlers(exit=lambda: None))
        adapter.start()
        adapter.stop()
        self.assertFalse(adapter.state.registered)
        self.assertFalse(adapter.state.visible)

    def test_pystray_start_waits_for_visible_not_just_running(self):
        class FakeIcon:
            def __init__(self, *args, **kwargs):
                self.visible = False
                self._running = True
                self.stopped = False

            def run_detached(self, *args, **kwargs):
                def become_visible():
                    time.sleep(0.08)
                    self.visible = True

                threading.Thread(target=become_visible, daemon=True).start()

            def stop(self):
                self.stopped = True
                self.visible = False

        fake = types.SimpleNamespace(
            Icon=FakeIcon,
            Menu=lambda *args, **kwargs: None,
            MenuItem=lambda *args, **kwargs: None,
        )
        with mock.patch.dict(sys.modules, {"pystray": fake}):
            adapter = tray.PystrayTray(tray.TrayHandlers())
            self.assertTrue(adapter.start())
            self.assertTrue(adapter.state.registered)
            self.assertTrue(adapter.state.visible)
            self.assertTrue(adapter.state.icon.visible)
            adapter.stop()
        self.assertFalse(adapter.state.registered)

    def test_pystray_start_fails_and_stops_icon_when_visibility_never_arrives(self):
        class SilentIcon:
            instances = []

            def __init__(self, *args, **kwargs):
                self.visible = False
                self._running = True
                self.stopped = False
                self.instances.append(self)

            def run_detached(self, *args, **kwargs):
                pass

            def stop(self):
                self.stopped = True

        fake = types.SimpleNamespace(
            Icon=SilentIcon,
            Menu=lambda *args, **kwargs: None,
            MenuItem=lambda *args, **kwargs: None,
        )
        with mock.patch.dict(sys.modules, {"pystray": fake}):
            adapter = tray.PystrayTray(tray.TrayHandlers())
            self.assertFalse(adapter.start())
        self.assertFalse(adapter.state.registered)
        self.assertFalse(adapter.state.visible)
        self.assertIn("видимость", adapter.state.error)
        self.assertTrue(SilentIcon.instances[0].stopped,
                        "невидимый значок должен быть остановлен, чтобы не оставить поток")


if __name__ == "__main__":
    unittest.main()
