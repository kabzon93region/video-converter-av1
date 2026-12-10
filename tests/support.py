"""Общие помощники автотестов Video Organizer.

Правила:
* рабочие каталоги создаются только внутри ``tests/_work`` на рабочем диске
  проекта, системный ``%TEMP%`` для медиаданных не используется;
* медиафикстуры короткие и синтетические (генерируются FFmpeg из lavfi);
* вспомогательные функции не импортируют ``vo.py`` и не поднимают GUI.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = PROJECT_ROOT / "tests"
WORK_ROOT = TESTS_DIR / "_work"
FIXTURES_DIR = TESTS_DIR / "fixtures"
FIXTURE_MANIFEST = FIXTURES_DIR / "manifest.json"
FAKE_FFMPEG = TESTS_DIR / "fake_ffmpeg.py"

# На Windows не показываем консольные окна дочерних процессов.
SUBPROCESS_KWARGS = {}
if sys.platform == "win32" and getattr(subprocess, "CREATE_NO_WINDOW", None) is not None:
    SUBPROCESS_KWARGS["creationflags"] = subprocess.CREATE_NO_WINDOW


def tool_path(name):
    """Возвращает путь к инструменту (ffmpeg/ffprobe) или None.

    Порядок: явная переменная окружения ``VO_FFMPEG``/``VO_FFPROBE``,
    затем PATH. Поиск по текущему каталогу не выполняется.
    """
    env_value = os.environ.get("VO_" + name.upper())
    if env_value and Path(env_value).is_file():
        return env_value
    return shutil.which(name)


def require_tool(name):
    path = tool_path(name)
    if not path:
        raise unittest.SkipTest(f"{name} не найден в PATH и в VO_{name.upper()}")
    return path


def tool_version(name):
    path = tool_path(name)
    if not path:
        return None
    result = run_process([path, "-hide_banner", "-version"], timeout=30)
    if result.returncode != 0:
        return None
    return result.stdout.splitlines()[0].strip() if result.stdout else ""


def run_process(argv, timeout=120, env=None, cwd=None):
    """Запускает процесс и возвращает CompletedProcess с текстовым выводом."""
    full_env = os.environ.copy()
    if env:
        full_env.update({str(k): str(v) for k, v in env.items()})
    return subprocess.run(
        [str(a) for a in argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(cwd) if cwd else None,
        env=full_env,
        **SUBPROCESS_KWARGS,
    )


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def new_work_dir(prefix="case"):
    """Создаёт изолированный рабочий каталог под tests/_work (не в %TEMP%)."""
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{prefix}-", dir=str(WORK_ROOT)))


def cleanup_work_dir(path):
    shutil.rmtree(str(path), ignore_errors=True)


def ffprobe_json(path, timeout=60):
    """Возвращает разобранный JSON ffprobe по файлу."""
    ffprobe = require_tool("ffprobe")
    result = run_process(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe rc={result.returncode}: {result.stderr.strip()}")
    return json.loads(result.stdout or "{}")


def media_summary(path):
    data = ffprobe_json(path)
    streams = data.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    fmt = data.get("format") or {}
    first = video[0] if video else {}
    return {
        "path": str(path),
        "format_name": fmt.get("format_name"),
        "duration": float(fmt.get("duration") or 0.0),
        "video_streams": len(video),
        "audio_streams": len(audio),
        "codec": first.get("codec_name"),
        "width": int(first.get("width") or 0),
        "height": int(first.get("height") or 0),
        "pix_fmt": first.get("pix_fmt"),
    }


# --- Синтетические фикстуры -------------------------------------------------
# Короткие (1 секунда) ролики из lavfi: их можно безопасно перекодировать
# десятки раз, они не занимают заметного места и не являются медиатекой.

FIXTURE_SPECS = {
    "tiny_h264.mp4": {
        "argv": [
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-t", "1", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "32k",
            "-movflags", "+faststart",
        ],
        "expect": {"codec": "h264", "width": 160, "height": 120, "audio_streams": 1},
    },
    "tiny_hevc.mkv": {
        "argv": [
            "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=10",
            "-t", "1", "-c:v", "libx265", "-preset", "ultrafast",
            "-x265-params", "log-level=error", "-pix_fmt", "yuv420p",
        ],
        "expect": {"codec": "hevc", "width": 128, "height": 96, "audio_streams": 0},
    },
}


def ensure_fixtures(force=False):
    """Гарантирует наличие фикстур; возвращает данные манифеста."""
    ffmpeg = require_tool("ffmpeg")
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    manifest = {}
    changed = force
    for name, spec in FIXTURE_SPECS.items():
        target = FIXTURES_DIR / name
        if not target.exists() or target.stat().st_size == 0:
            changed = True
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *spec["argv"], str(target)]
            result = run_process(cmd, timeout=180)
            if result.returncode != 0:
                raise RuntimeError(
                    f"Не удалось создать фикстуру {name}: rc={result.returncode} {result.stderr}"
                )
        summary = media_summary(target)
        for key, expected in spec["expect"].items():
            actual = summary.get(key)
            if actual != expected:
                raise AssertionError(
                    f"Фикстура {name}: ожидалось {key}={expected!r}, получено {actual!r}"
                )
        manifest[name] = {
            "sha256": sha256_file(target),
            "bytes": target.stat().st_size,
            "summary": summary,
            "command": [Path(ffmpeg).name, *spec["argv"], name],
        }
    if manifest and (changed or not FIXTURE_MANIFEST.exists()):
        payload = {
            "generator": "tests/support.py",
            "ffmpeg_version": tool_version("ffmpeg"),
            "fixtures": manifest,
        }
        FIXTURE_MANIFEST.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return manifest


def load_fixture_manifest():
    if not FIXTURE_MANIFEST.exists():
        return {}
    return json.loads(FIXTURE_MANIFEST.read_text(encoding="utf-8"))


def safe_cwd_process(argv, cwd, timeout=60, env=None):
    """Запуск процесса из заданного безопасного каталога."""
    return run_process(argv, timeout=timeout, cwd=cwd, env=env)
