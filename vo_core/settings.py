"""Версионированные настройки интерфейса.

Здесь нет прав на удаление исходников, временного TMP-хранилища медиа или
перекодирования; путь к папке — только UI-значение. Запись атомарная в каталог
настроек (`%LOCALAPPDATA%\\VideoOrganizer`), повреждённый JSON сохраняется как
`.corrupt-*`, а не стирается.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

SETTINGS_VERSION = 1
APP_DIR_NAME = "VideoOrganizer"
SETTINGS_NAME = "settings.json"


def default_settings_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_DIR_NAME


@dataclass
class Settings:
    version: int = SETTINGS_VERSION
    encoder: str = "libaom-av1"
    preset: str = "7"
    crf: int = 30
    height_filter: int = 720
    bitrate: int = 0
    min_bitrate: int = 0
    max_bitrate: int = 0
    folder: str = ""
    geometry: str = ""
    logs_visible: bool = False
    diagnostics: dict = field(default_factory=dict)

    def sanitized(self) -> "Settings":
        result = Settings(**asdict(self))
        result.version = SETTINGS_VERSION
        result.crf = _clamp_int(result.crf, 1, 40, 30)
        result.height_filter = _clamp_int(result.height_filter, 0, 100000, 720)
        result.bitrate = _clamp_int(result.bitrate, 0, 500, 0)
        result.min_bitrate = _clamp_int(result.min_bitrate, 0, 100000, 0)
        result.max_bitrate = _clamp_int(result.max_bitrate, 0, 100000, 0)
        if result.min_bitrate and result.max_bitrate and result.min_bitrate > result.max_bitrate:
            result.min_bitrate, result.max_bitrate = 0, 0
        for name in ("encoder", "preset", "folder", "geometry"):
            value = getattr(result, name)
            if not isinstance(value, str):
                setattr(result, name, "")
        result.preset = result.preset.strip() or "7"
        if not isinstance(result.diagnostics, dict):
            result.diagnostics = {}
        return result


def _clamp_int(value, low, high, default):
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, number))


@dataclass
class LoadResult:
    settings: Settings
    status: str = "defaults"   # defaults / loaded / migrated / corrupted / readonly
    path: Path | None = None
    detail: str = ""


def settings_path(directory: Path | str | None = None) -> Path:
    return Path(directory) / SETTINGS_NAME if directory else default_settings_dir() / SETTINGS_NAME


def load_settings(directory: Path | str | None = None) -> LoadResult:
    path = settings_path(directory)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return LoadResult(Settings(), "defaults", path)
    except OSError as ex:
        return LoadResult(Settings(), "readonly", path, str(ex))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as ex:
        return _corrupt(path, f"не UTF-8: {ex}")
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("settings JSON не объект")
        version = int(data.get("version", 0) or 0)
    except (ValueError, TypeError, OverflowError) as ex:
        return _corrupt(path, str(ex))
    known = {field.name for field in fields(Settings)}
    values = {key: value for key, value in data.items() if key in known}
    settings = Settings(**values)
    status = "loaded" if version == SETTINGS_VERSION else "migrated"
    settings.version = SETTINGS_VERSION
    return LoadResult(settings.sanitized(), status, path)


def _corrupt(path: Path, detail: str) -> LoadResult:
    backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}-{uuid.uuid4().hex[:6]}")
    try:
        shutil.copyfile(path, backup)
    except OSError:
        pass
    return LoadResult(Settings(), "corrupted", path, f"{detail}; копия: {backup.name}")


def save_settings(settings: Settings, directory: Path | str | None = None) -> tuple[bool, str]:
    """Атомарная запись в том же каталоге; не удаляет повреждённые файлы."""
    path = settings_path(directory)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(asdict(settings.sanitized()), ensure_ascii=False, indent=2)
        fd, temp_name = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return True, str(path)
    except OSError as ex:
        return False, str(ex)


def safe_geometry(geometry: str, screen_width: int, screen_height: int) -> str:
    """Возвращает геометрию, гарантированно попадающую на экран."""
    fallback_width = max(480, min(900, screen_width - 40))
    fallback_height = max(360, min(700, screen_height - 80))
    try:
        size, x, y = geometry.replace("+", " ").split()
        width, height = (int(part) for part in size.split("x"))
        left, top = int(x), int(y)
    except (ValueError, AttributeError):
        return (f"{fallback_width}x{fallback_height}+"
                f"{max(0, (screen_width - fallback_width) // 2)}+"
                f"{max(0, (screen_height - fallback_height) // 2)}")
    width = max(480, min(width, max(480, screen_width - 40)))
    height = max(360, min(height, max(360, screen_height - 80)))
    left = max(0, min(left, max(0, screen_width - width)))
    top = max(0, min(top, max(0, screen_height - height)))
    return f"{width}x{height}+{left}+{top}"
