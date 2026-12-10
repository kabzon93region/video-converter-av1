"""Адаптер трея без обязательной зависимости: отказ не скрывает окно навсегда.

Реальный pystray/Explorer в тестах не требуется; контракт проверяется fake-треем.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


@dataclass
class TrayHandlers:
    show: Callable[[], None] | None = None
    hide: Callable[[], None] | None = None
    stop: Callable[[], None] | None = None
    exit: Callable[[], None] | None = None


@dataclass
class TrayState:
    registered: bool = False
    visible: bool = False
    icon: object | None = None
    error: str = ""


class NullTray:
    """Заглушка при отсутствии библиотеки: приложение остаётся видимым."""

    available = False

    def __init__(self, handlers: TrayHandlers | None = None):
        self.handlers = handlers or TrayHandlers()
        self.state = TrayState(registered=False, error="pystray недоступен")

    def start(self) -> bool:
        return False

    def stop(self) -> None:
        self.state.registered = False
        self.state.visible = False

    def set_visible(self, visible: bool) -> None:
        self.state.visible = bool(visible) and self.state.registered


class FakeTray:
    """Тестовый адаптер с тем же контрактом; без Windows Explorer."""

    available = True

    def __init__(self, handlers: TrayHandlers | None = None, fail: str = ""):
        self.handlers = handlers or TrayHandlers()
        self.fail = fail
        self.state = TrayState()
        self.icons = 0

    def start(self) -> bool:
        if self.fail:
            self.state.error = self.fail
            return False
        if self.state.registered:
            return True
        self.state.registered = True
        self.icons += 1
        self.state.visible = True
        return True

    def stop(self) -> None:
        self.state.registered = False
        self.state.visible = False
        self.state.icon = None

    def set_visible(self, visible: bool) -> None:
        self.state.visible = bool(visible) and self.state.registered

    def click(self, action: str) -> None:
        callback = getattr(self.handlers, action, None)
        if callback is not None:
            callback()


def make_tray(handlers: TrayHandlers | None = None):
    """Возвращает реальный адаптер, если pystray доступен, иначе NullTray."""
    import os
    if os.environ.get("VO_DISABLE_TRAY") == "1":
        return NullTray(handlers)
    try:
        import pystray  # noqa: F401
    except Exception:
        return NullTray(handlers)
    return PystrayTray(handlers)


class PystrayTray(FakeTray):
    """Обёртка pystray; при ошибке регистрации остаётся NullTray-поведение."""

    def __init__(self, handlers: TrayHandlers | None = None):
        super().__init__(handlers)
        self._icon = None

    def start(self) -> bool:
        if self.state.registered:
            return True  # не создаём второй Icon
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception as ex:
            self.state.error = f"pystray/PIL: {ex}"
            return False
        try:
            image = Image.new("RGB", (64, 64), "#1e1e1e")
            ImageDraw.Draw(image).rectangle((8, 8, 56, 56), fill="#0e639c")
            menu = pystray.Menu(
                pystray.MenuItem("Показать", lambda *_: self.handlers.show and self.handlers.show()),
                pystray.MenuItem("Скрыть", lambda *_: self.handlers.hide and self.handlers.hide()),
                pystray.MenuItem("Остановить", lambda *_: self.handlers.stop and self.handlers.stop()),
                pystray.MenuItem("Выйти", lambda *_: self.handlers.exit and self.handlers.exit()),
            )
            self._icon = pystray.Icon("video-organizer", image, "Video Organizer", menu)
            self._icon.run_detached()
            # run_detached асинхронен; _running выставляется до NIM_ADD.
            # Ждём именно visible, иначе можно скрыть окно без значка в трее.
            import time
            for _ in range(40):
                if getattr(self._icon, "visible", False):
                    break
                time.sleep(0.05)
            if not getattr(self._icon, "visible", False):
                try:
                    self._icon.stop()
                except Exception:
                    pass
                self.state.error = "трей не подтвердил видимость значка"
                self._icon = None
                return False
            self.state.registered = True
            self.state.icon = self._icon
            self.state.visible = True
            return True
        except Exception as ex:
            self.state.error = str(ex)
            self.state.registered = False
            self.state.visible = False
            self._icon = None
            return False

    def stop(self) -> None:
        try:
            if self._icon is not None:
                self._icon.visible = False
                self._icon.stop()
        except Exception:
            pass
        self._icon = None
        super().stop()
