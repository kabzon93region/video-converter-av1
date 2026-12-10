"""Детерминированный «фальшивый FFmpeg» для автотестов.

Запускается как обычный процесс: ``python tests/fake_ffmpeg.py <аргументы ffmpeg>``.
Поведение задаётся переменными окружения, чтобы тесты могли воспроизводимо
получать успех, отказ, пустой/битый результат, зависание и flood stderr.

Поддерживаемые режимы (FAKE_FFMPEG_MODE):
* ``ok``            — печатает прогресс, создаёт файл вывода, rc=0;
* ``fail``          — сообщение об ошибке в stderr, rc=1 (или FAKE_FFMPEG_EXIT);
* ``empty``         — создаёт пустой файл вывода, rc=0;
* ``corrupt``       — создаёт невалидный файл вывода, rc=0;
* ``no_output``     — rc=0, файл не создаёт;
* ``silent_hang``   — ничего не пишет и не завершается сам;
* ``stderr_flood``  — пишет FAKE_FFMPEG_STDERR_BYTES в stderr, затем rc=0;
* ``stdout_flood``  — пишет FAKE_FFMPEG_STDOUT_BYTES в stdout, затем rc=0;
* ``error_word``    — печатает строку со словом «error», но завершается успешно;
* ``slow``          — медленно печатает прогресс (для проверки отмены).
"""

from __future__ import annotations

import os
import sys
import time


def parse_ffmpeg_args(argv):
    """Грубый разбор аргументов: вход, выход, длительность, наличие -progress."""
    inputs = []
    output = None
    duration = None
    has_progress_pipe = False
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "-i" and index + 1 < len(argv):
            inputs.append(argv[index + 1])
            index += 2
            continue
        if arg == "-t" and index + 1 < len(argv):
            try:
                duration = float(argv[index + 1])
            except ValueError:
                duration = None
            index += 2
            continue
        if arg == "-progress" and index + 1 < len(argv):
            has_progress_pipe = argv[index + 1] == "pipe:1"
            index += 2
            continue
        if arg == "-f" and index + 1 < len(argv):
            index += 2
            continue
        if arg.startswith("-"):
            # Флаги без значений и параметры, значение которых нас не интересует,
            # пропускаем по одному; для тестов этого достаточно.
            index += 1
            continue
        output = arg
        index += 1
    if output == "-":
        output = None
    return {
        "inputs": inputs,
        "output": output,
        "duration": duration,
        "has_progress_pipe": has_progress_pipe,
    }


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _write_output(path, payload):
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(payload)


def _emit_progress(frames, fps, delay):
    if not os.environ.get("FAKE_FFMPEG_PROGRESS_FD"):
        pass
    sys.stdout.write("frame=0\nfps=0.00\nprogress=continue\n")
    sys.stdout.flush()
    for frame in range(1, frames + 1):
        sys.stdout.write(f"frame={frame}\nfps={fps:.2f}\nprogress=continue\n")
        sys.stdout.flush()
        if delay:
            time.sleep(delay)
    sys.stdout.write("progress=end\n")
    sys.stdout.flush()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parsed = parse_ffmpeg_args(argv)
    mode = os.environ.get("FAKE_FFMPEG_MODE", "ok")
    frames = max(_env_int("FAKE_FFMPEG_FRAMES", 10), 0)
    fps = _env_float("FAKE_FFMPEG_FPS", 10.0)
    delay = _env_float("FAKE_FFMPEG_DELAY", 0.0)
    exit_code = _env_int("FAKE_FFMPEG_EXIT", -1)
    out_bytes = max(_env_int("FAKE_FFMPEG_OUTPUT_BYTES", 4096), 0)
    stderr_bytes = max(_env_int("FAKE_FFMPEG_STDERR_BYTES", 0), 0)
    stdout_bytes = max(_env_int("FAKE_FFMPEG_STDOUT_BYTES", 0), 0)

    if mode == "silent_hang":
        # Зависание без вывода и без реакции на stdin.
        while True:
            time.sleep(3600)

    if mode == "fail":
        sys.stderr.write("fake-ffmpeg: encoder failed: simulated failure\n")
        sys.stderr.flush()
        return 1 if exit_code < 0 else exit_code

    if mode == "stderr_flood":
        chunk = "fake-ffmpeg stderr line with details\n"
        written = 0
        while written < stderr_bytes:
            sys.stderr.write(chunk)
            written += len(chunk)
        sys.stderr.flush()
        _write_output(parsed["output"], b"FAKE" * 1024)
        return 0 if exit_code < 0 else exit_code

    if mode == "stdout_flood":
        chunk = "noise line from encoder stdout\n"
        written = 0
        while written < stdout_bytes:
            sys.stdout.write(chunk)
            written += len(chunk)
        sys.stdout.flush()
        _write_output(parsed["output"], b"FAKE" * 1024)
        return 0 if exit_code < 0 else exit_code

    if mode == "slow":
        delay = delay or 0.2

    if mode == "error_word":
        sys.stdout.write("some codec line mentions error but continues\n")
        sys.stdout.flush()

    if parsed["has_progress_pipe"] and mode not in ("no_output",):
        _emit_progress(frames, fps, delay)
    elif delay:
        time.sleep(delay)

    if mode == "empty":
        _write_output(parsed["output"], b"")
    elif mode == "corrupt":
        _write_output(parsed["output"], b"NOT-A-VALID-MEDIA-FILE" * 8)
    elif mode == "no_output":
        pass
    else:
        _write_output(parsed["output"], b"FAKEMP4" + b"\0" * max(out_bytes - 7, 0))

    return 0 if exit_code < 0 else exit_code


if __name__ == "__main__":
    sys.exit(main())
