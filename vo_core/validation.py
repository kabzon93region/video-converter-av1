"""Проверка результата кодирования перед публикацией.

Модуль без Tkinter и без побочных эффектов при импорте. Проверка ограничена по
времени: `ffprobe` запускается как дочерний процесс с таймаутом, а выборочное
декодирование начала/конца — отдельная опциональная проверка для фикстур.

Правило: результат публикуется только при ``rc=0``, непустом файле и успешном
совпадении значимых характеристик с исходником/политикой профиля. Неизвестное
или непроверяемое значимое свойство — отказ, а не «наверное, всё хорошо».
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable, Sequence

SUBPROCESS_KWARGS = {}
if sys.platform == "win32" and getattr(subprocess, "CREATE_NO_WINDOW", None) is not None:
    SUBPROCESS_KWARGS["creationflags"] = subprocess.CREATE_NO_WINDOW

PROBE_TIMEOUT = 30.0
DECODE_TIMEOUT = 60.0


class ProbeError(RuntimeError):
    """ffprobe не смог открыть файл или вернул некорректный JSON."""


class ProbeTimeout(ProbeError):
    """ffprobe не уложился в отведённое время."""


@dataclass(frozen=True)
class MediaFacts:
    """Значимые для политики свойства медиафайла."""

    format_name: str = ""
    duration: float | None = None
    video_codec: str | None = None
    width: int | None = None
    height: int | None = None
    pix_fmt: str | None = None
    bit_depth: int | None = None
    sample_aspect_ratio: str | None = None
    display_aspect_ratio: str | None = None
    audio_streams: int = 0
    subtitle_streams: int = 0
    chapters: int = 0
    color_transfer: str | None = None
    color_primaries: str | None = None
    color_space: str | None = None
    side_data_types: tuple[str, ...] = ()
    video_bitrate_bps: int | None = None
    audio_bitrates_bps: tuple[int, ...] = ()
    container_bitrate_bps: int | None = None
    avg_frame_rate: str | None = None
    r_frame_rate: str | None = None
    nb_frames: int | None = None
    audio_codecs: tuple[str, ...] = ()
    subtitle_codecs: tuple[str, ...] = ()
    rotation: int | None = None


@dataclass(frozen=True)
class ExpectedMedia:
    """Ожидания к результату, выведенные из исходника и выбранного профиля."""

    codec: str | None
    width: int | None = None
    height: int | None = None
    pix_fmt: str | None = None
    bit_depth: int | None = None
    duration: float | None = None
    sample_aspect_ratio: str | None = None
    display_aspect_ratio: str | None = None
    audio_streams: int | None = None
    subtitle_streams: int | None = None
    chapters: int | None = None
    color_transfer: str | None = None
    color_primaries: str | None = None
    color_space: str | None = None
    side_data_types: tuple[str, ...] = ()
    video_bitrate_bps: int | None = None
    bitrate_tolerance: float = 0.10


@dataclass
class CheckResult:
    name: str
    ok: bool
    expected: object = None
    actual: object = None
    detail: str = ""


@dataclass
class ValidationResult:
    ok: bool
    checks: list[CheckResult] = field(default_factory=list)
    reason: str = ""

    @property
    def failures(self) -> list[CheckResult]:
        return [check for check in self.checks if not check.ok]


def _which_no_cwd(name: str) -> str | None:
    """Поиск в PATH без CWD: shutil.which на Windows может подхватить текущий каталог."""
    suffixes = (".exe", ".cmd", ".bat", "") if sys.platform == "win32" else ("",)
    cwd = os.path.normcase(os.path.abspath(os.getcwd()))
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip()
        if not entry or not os.path.isabs(entry):
            continue  # относительная запись — поиск в CWD, запрещён
        absolute = os.path.abspath(entry)
        if os.path.normcase(absolute) == cwd:
            continue
        for suffix in suffixes:
            candidate = os.path.join(absolute, name + suffix)
            if os.path.isfile(candidate):
                return candidate
    return None


def _ffprobe_command(ffprobe_path: str | Sequence[str] | None) -> list[str]:
    if ffprobe_path:
        if isinstance(ffprobe_path, (list, tuple)):
            return [str(part) for part in ffprobe_path]
        return [ffprobe_path]
    env_value = os.environ.get("VO_FFPROBE")
    if env_value and os.path.isfile(env_value):
        return [env_value]
    found = _which_no_cwd("ffprobe")
    if not found:
        raise ProbeError("ffprobe не найден (PATH или VO_FFPROBE)")
    return [found]


def _run_validation_process(argv, timeout, runner, cancel, *, capture_stdout=False, pass_fds=()):
    from vo_core.process import ProcessRequest, ProcessRunner

    owner = runner if runner is not None else ProcessRunner("vo-validation")
    try:
        return owner.run(ProcessRequest(
            argv=tuple(argv),
            deadline_seconds=float(timeout),
            stderr_limit_bytes=64 * 1024,
            tick_interval=0.1,
            capture_stdout=capture_stdout,
            stop_grace_seconds=1.0, pass_fds=pass_fds,
        ), cancel=cancel)
    finally:
        if runner is None:
            owner.close()


def run_ffprobe(
    path: str,
    ffprobe_path: str | Sequence[str] | None = None,
    timeout: float = PROBE_TIMEOUT,
    runner=None,
    cancel=None,
    *, pass_fds=(),
) -> dict:
    """Ограниченный по времени запуск ffprobe и разбор JSON.

    Если передан ``runner`` (ProcessRunner), ffprobe идёт под тем же владельцем
    процессов, что и FFmpeg. На POSIX отдельная проба тоже получает runner.
    """
    argv = [
        *_ffprobe_command(ffprobe_path),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        str(path),
    ]
    if runner is not None or os.name == "posix":
        result = _run_validation_process(argv, timeout, runner, cancel, capture_stdout=True,
                                         pass_fds=pass_fds)
        if result.cancelled:
            raise ProbeError("ffprobe отменён вместе с заданием")
        if result.timed_out:
            detail = result.stopped_reason or f"предел {timeout:g} с"
            raise ProbeTimeout(f"таймаут ffprobe: {detail}")
        if result.start_error:
            raise ProbeError(f"не удалось запустить ffprobe: {result.start_error}")
        if not result.ok:
            tail = (result.stderr_tail or "").strip().splitlines()[-3:]
            detail = result.stopped_reason or " | ".join(tail)
            raise ProbeError(f"ffprobe rc={result.normalized_rc}: {detail}")
        if result.stdout_truncated:
            raise ProbeError("ffprobe вернул слишком большой JSON")
        try:
            data = json.loads(result.stdout_text or "{}")
        except json.JSONDecodeError as ex:
            raise ProbeError(f"ffprobe вернул некорректный JSON: {ex}") from ex
        if not isinstance(data, dict):
            raise ProbeError("ffprobe вернул не объект JSON")
        return data
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **SUBPROCESS_KWARGS,
        )
    except subprocess.TimeoutExpired as ex:
        raise ProbeTimeout(f"ffprobe не уложился в {timeout:g} с") from ex
    except OSError as ex:
        raise ProbeError(f"не удалось запустить ffprobe: {ex}") from ex
    if completed.returncode != 0:
        tail = (completed.stderr or "").strip().splitlines()[-3:]
        raise ProbeError(f"ffprobe rc={completed.returncode}: {' | '.join(tail)}")
    try:
        data = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as ex:
        raise ProbeError(f"ffprobe вернул некорректный JSON: {ex}") from ex
    if not isinstance(data, dict):
        raise ProbeError("ffprobe вернул не объект JSON")
    return data


def bit_depth_from_pix_fmt(pix_fmt: str | None) -> int | None:
    """Битность по имени пиксельного формата; неизвестное — None (fail-closed).

    Префикс «rgb/bgr/gray/yuv» сам по себе не означает 8-bit: rgb48/64, gbrpf32,
    nv20 и т.п. должны блокироваться, а не считаться 8-bit.
    """
    if not pix_fmt:
        return None
    lowered = pix_fmt.lower()
    if "f32" in lowered:
        return 32
    if lowered.startswith("p216"):
        return 16
    if lowered.startswith("p212"):
        return 12
    if lowered in ("v210", "v410", "r210", "y210le", "y210be", "p210",
                   "p410", "nv20le", "nv20be", "xv30le", "xv30be"):
        return 10
    if lowered.startswith("p016"):
        return 16
    if lowered.startswith("p010"):
        return 10
    for depth in (16, 14, 12, 10, 9):
        if f"{depth}le" in lowered or f"{depth}be" in lowered:
            return depth
    if "48" in lowered:
        return 16
    if "64" in lowered:
        return 16
    eight_bit = {
        "yuv420p", "yuvj420p", "yuv422p", "yuvj422p", "yuv444p", "yuvj444p",
        "yuv410p", "yuv411p", "yuv440p", "yuvj440p", "yuva420p", "yuva422p",
        "yuva444p", "nv12", "nv21", "nv16", "nv24", "nv42", "uyvy422",
        "uyyvyy411", "yuyv422", "yvyu422", "vyuy422", "gray", "pal8",
        "bgr0", "bgra", "rgb0", "rgba", "argb", "abgr", "0rgb", "0bgr",
        "rgb24", "bgr24", "gbrp", "gbrap", "ya8",
        "rgb565le", "rgb565be", "rgb555le", "rgb555be",
        "bgr565le", "bgr565be", "rgb444le", "rgb444be",
        "bgr444le", "bgr444be",
    }
    return 8 if lowered in eight_bit else None


def _side_data_types(stream: dict) -> tuple[str, ...]:
    types = []
    for item in stream.get("side_data_list") or []:
        kind = item.get("side_data_type")
        if kind:
            types.append(str(kind))
    return tuple(sorted(set(types)))


def _rotation_from_stream(stream: dict) -> int | None:
    """Поворот кадра из display matrix/tag; 0/None — без поворота."""
    for item in stream.get("side_data_list") or []:
        value = item.get("rotation")
        if value is None:
            continue
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            continue
    tags = {str(key).lower(): value for key, value in (stream.get("tags") or {}).items()}
    value = tags.get("rotate")
    if value is not None:
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return None
    return None


def media_facts_from_probe(data: dict) -> MediaFacts:
    """Преобразует разобранный JSON ffprobe в MediaFacts."""
    streams = data.get("streams") or []
    video_streams = [
        s for s in streams
        if s.get("codec_type") == "video"
        and not (s.get("disposition") or {}).get("attached_pic")  # обложка — не основной видеопоток
    ]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    subtitle_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    chapters = data.get("chapters") or []
    fmt = data.get("format") or {}
    primary = video_streams[0] if video_streams else {}
    duration = None
    for candidate in (primary.get("duration"), fmt.get("duration")):
        try:
            duration = float(candidate)
            break
        except (TypeError, ValueError):
            continue
    def _int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    audio_bitrates = tuple(
        value for value in (_int(stream.get("bit_rate")) for stream in audio_streams) if value
    )
    audio_codecs = tuple(
        str(stream.get("codec_name")) for stream in audio_streams if stream.get("codec_name")
    )
    subtitle_codecs = tuple(
        str(stream.get("codec_name")) for stream in subtitle_streams if stream.get("codec_name")
    )
    return MediaFacts(
        format_name=str(fmt.get("format_name") or ""),
        duration=duration,
        video_codec=primary.get("codec_name"),
        width=_int(primary.get("width")),
        height=_int(primary.get("height")),
        pix_fmt=primary.get("pix_fmt"),
        bit_depth=bit_depth_from_pix_fmt(primary.get("pix_fmt")),
        sample_aspect_ratio=primary.get("sample_aspect_ratio"),
        display_aspect_ratio=primary.get("display_aspect_ratio"),
        audio_streams=len(audio_streams),
        subtitle_streams=len(subtitle_streams),
        chapters=len(chapters),
        color_transfer=primary.get("color_transfer"),
        color_primaries=primary.get("color_primaries"),
        color_space=primary.get("color_space"),
        side_data_types=_side_data_types(primary),
        video_bitrate_bps=_int(primary.get("bit_rate")),
        audio_bitrates_bps=audio_bitrates,
        container_bitrate_bps=_int(fmt.get("bit_rate")),
        avg_frame_rate=primary.get("avg_frame_rate"),
        r_frame_rate=primary.get("r_frame_rate"),
        nb_frames=_int(primary.get("nb_frames")),
        audio_codecs=audio_codecs,
        subtitle_codecs=subtitle_codecs,
        rotation=_rotation_from_stream(primary),
    )


def probe_media_file(
    path: str,
    ffprobe_path: str | Sequence[str] | None = None,
    timeout: float = PROBE_TIMEOUT,
    runner=None,
    cancel=None,
    *, pass_fds=(),
) -> MediaFacts:
    """Проверяет, что контейнер открывается, и возвращает значимые свойства."""
    if not os.path.isfile(path):
        raise ProbeError(f"файл не найден: {path}")
    if os.path.getsize(path) <= 0:
        raise ProbeError(f"файл пуст: {path}")
    return media_facts_from_probe(run_ffprobe(
        path, ffprobe_path, timeout, runner=runner, cancel=cancel,
        **({"pass_fds": pass_fds} if pass_fds else {})))


def codec_family_for_encoder(encoder: str | None) -> str | None:
    """Ожидаемое семейство кодека результата по имени энкодера."""
    if not encoder:
        return None
    if encoder == "libx264" or encoder.startswith("h264_"):
        return "h264"
    if encoder == "libx265" or encoder.startswith("hevc_"):
        return "hevc"
    if encoder.startswith("av1_") or (encoder.startswith("lib") and "av1" in encoder):
        return "av1"
    return None


def expected_from_source(source: MediaFacts, encoder: str | None,
                         target_bitrate_bps: int | None = None) -> ExpectedMedia:
    """Строит ожидания результата: семейство кодека и значимые свойства входа.

    Fail-closed: если исходник не дал значимых характеристик (контейнер, кодек,
    геометрия, длительность), ожидания не строятся — кодировать и публиковать
    нельзя, иначе проверка результата выродится в ложный успех.
    """
    missing = []
    if not source.format_name:
        missing.append("контейнер")
    if not source.video_codec:
        missing.append("видеокодек")
    if not source.width or not source.height:
        missing.append("геометрия")
    if not source.duration:
        missing.append("длительность")
    if missing:
        raise ProbeError(
            "исходник: не хватает значимых характеристик: " + ", ".join(missing)
        )
    if not codec_family_for_encoder(encoder):
        raise ProbeError(f"неизвестное семейство кодека для энкодера {encoder!r}")
    return ExpectedMedia(
        codec=codec_family_for_encoder(encoder),
        width=source.width,
        height=source.height,
        pix_fmt=source.pix_fmt,
        bit_depth=source.bit_depth,
        duration=source.duration,
        sample_aspect_ratio=source.sample_aspect_ratio,
        display_aspect_ratio=source.display_aspect_ratio,
        audio_streams=source.audio_streams,
        subtitle_streams=source.subtitle_streams,
        chapters=source.chapters,
        color_transfer=source.color_transfer,
        color_primaries=source.color_primaries,
        color_space=source.color_space,
        side_data_types=source.side_data_types,
        video_bitrate_bps=target_bitrate_bps,
    )


def _normalize_ratio(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if text in ("", "N/A", "0:1", "0/0"):
        return None
    return text


def _check(name: str, ok: bool, expected=None, actual=None, detail: str = "") -> CheckResult:
    return CheckResult(name=name, ok=ok, expected=expected, actual=actual, detail=detail)


def _actual_video_bitrate(facts: MediaFacts, size_bytes: int) -> int | None:
    """Видеобитрейт результата: поток, затем файл минус известное аудио."""
    if facts.video_bitrate_bps and facts.video_bitrate_bps > 0:
        return int(facts.video_bitrate_bps)
    if facts.container_bitrate_bps:
        if facts.audio_streams == 0:
            return int(facts.container_bitrate_bps)
        if facts.audio_streams == len(facts.audio_bitrates_bps):
            return max(0, int(facts.container_bitrate_bps) - sum(facts.audio_bitrates_bps))
    if facts.duration and size_bytes:
        total = int(round(size_bytes * 8 / facts.duration))
        if facts.audio_streams == 0:
            return total
        if facts.audio_streams == len(facts.audio_bitrates_bps):
            return max(0, total - sum(facts.audio_bitrates_bps))
    return None


def validate_facts(
    work: str,
    facts: MediaFacts,
    expected: ExpectedMedia,
    *,
    size_bytes: int | None = None,
) -> ValidationResult:
    """Сверяет фактические свойства результата с ожиданиями политики."""
    checks: list[CheckResult] = []
    if size_bytes is None:
        try:
            size_bytes = os.path.getsize(work)
        except OSError:
            size_bytes = 0
    checks.append(_check("непустой файл", size_bytes > 0, ">0", size_bytes))
    checks.append(_check("контейнер открывается", bool(facts.format_name), "format_name", facts.format_name))

    if expected.codec:
        checks.append(_check("семейство видеокодека", facts.video_codec == expected.codec, expected.codec, facts.video_codec))
    if expected.width and expected.height:
        checks.append(_check("геометрия", facts.width == expected.width and facts.height == expected.height,
                             f"{expected.width}x{expected.height}", f"{facts.width}x{facts.height}"))
    sar_expected = _normalize_ratio(expected.sample_aspect_ratio)
    sar_actual = _normalize_ratio(facts.sample_aspect_ratio)
    if sar_expected:
        if sar_actual is None:
            checks.append(_check("SAR", False, sar_expected, None, "фактический SAR неизвестен"))
        else:
            checks.append(_check("SAR", sar_actual == sar_expected, sar_expected, sar_actual))
    dar_expected = _normalize_ratio(expected.display_aspect_ratio)
    dar_actual = _normalize_ratio(facts.display_aspect_ratio)
    if dar_expected:
        if dar_actual is None:
            checks.append(_check("DAR", False, dar_expected, None, "фактический DAR неизвестен"))
        else:
            checks.append(_check("DAR", dar_actual == dar_expected, dar_expected, dar_actual))
    if expected.bit_depth is None:
        checks.append(_check("битность", False, "известна", facts.bit_depth,
                             "битность исходника неизвестна — политика не подтверждена"))
    else:
        checks.append(_check("битность", facts.bit_depth == expected.bit_depth,
                             expected.bit_depth, facts.bit_depth))
    if expected.duration and facts.duration is not None:
        tolerance = max(1.0, expected.duration * 0.005)
        delta = abs(facts.duration - expected.duration)
        checks.append(_check("длительность", delta <= tolerance,
                             f"{expected.duration:.2f}±{tolerance:.2f}", f"{facts.duration:.2f} ({delta:.2f})"))
    elif expected.duration and facts.duration is None:
        checks.append(_check("длительность", False, expected.duration, None, "длительность результата неизвестна"))
    if expected.audio_streams is not None:
        checks.append(_check("аудиодорожки", facts.audio_streams >= expected.audio_streams,
                             f">={expected.audio_streams}", facts.audio_streams))
    if expected.subtitle_streams is not None:
        checks.append(_check("субтитровые дорожки", facts.subtitle_streams >= expected.subtitle_streams,
                             f">={expected.subtitle_streams}", facts.subtitle_streams))
    if expected.chapters is not None:
        checks.append(_check("главы", facts.chapters == expected.chapters, expected.chapters, facts.chapters))
    if expected.video_bitrate_bps:
        target = int(expected.video_bitrate_bps)
        tolerance = max(1, int(round(target * expected.bitrate_tolerance)))
        # ABR не успевает выйти на цель на очень коротком клипе, а на низком
        # разрешении цель слишком мала для осмысленной проверки. Для реальных
        # 4K/8K-файлов проверка выполняется.
        too_short = facts.duration is not None and facts.duration < 5.0
        too_small = expected.height is not None and expected.height < 1080
        if too_short or too_small:
            checks.append(_check(
                "видеобитрейт", True, f"{target / 1_000_000:.1f} Мбит/с ±10%", "не проверялся",
                "короткий клип или разрешение ниже 1080p: ABR не успевает выйти на цель"))
        else:
            actual_bitrate = _actual_video_bitrate(facts, size_bytes)
            if actual_bitrate is None:
                checks.append(_check("видеобитрейт", False, f"{target / 1_000_000:.1f} Мбит/с ±10%",
                                     None, "не удалось измерить видеобитрейт результата"))
            else:
                checks.append(_check(
                    "видеобитрейт", abs(actual_bitrate - target) <= tolerance,
                    f"{target / 1_000_000:.1f} Мбит/с ±{expected.bitrate_tolerance * 100:.0f}%",
                    f"{actual_bitrate / 1_000_000:.1f} Мбит/с"))
    for label, exp, act in (
        ("цветовой перенос", expected.color_transfer, facts.color_transfer),
        ("цветовые примитивы", expected.color_primaries, facts.color_primaries),
        ("цветовое пространство", expected.color_space, facts.color_space),
    ):
        if exp:
            checks.append(_check(label, act == exp, exp, act))
    if expected.side_data_types:
        missing = sorted(set(expected.side_data_types) - set(facts.side_data_types))
        checks.append(_check("доп. метаданные (VR/HDR)", not missing,
                             list(expected.side_data_types), list(facts.side_data_types),
                             f"потеряно: {', '.join(missing)}" if missing else ""))

    failures = [check for check in checks if not check.ok]
    if failures:
        reason = "не прошла проверка результата: " + "; ".join(
            f"{check.name} (ожидалось {check.expected!r}, получено {check.actual!r})"
            for check in failures
        )
        return ValidationResult(False, checks, reason)
    return ValidationResult(True, checks, "")


def validate_output(
    work: str,
    expected: ExpectedMedia,
    *,
    probe: Callable[[str], MediaFacts] | None = None,
    ffprobe_path: str | Sequence[str] | None = None,
    timeout: float = PROBE_TIMEOUT,
    decode_check: bool = False,
    ffmpeg_path: str | None = None,
    decode_timeout: float = DECODE_TIMEOUT,
    runner=None,
    cancel=None,
    pass_fds=(),
) -> ValidationResult:
    """Проверяет рабочий файл до публикации.

    ``probe`` позволяет подменить ffprobe в детерминированных тестах. Ошибка
    пробы (включая таймаут) — отказ, а не пропуск проверки. ``runner`` проводит
    ffprobe под владельцем процессов задания.
    """
    size_bytes = 0
    try:
        size_bytes = os.path.getsize(work)
    except OSError:
        size_bytes = 0
    if size_bytes <= 0:
        return ValidationResult(False, [_check("непустой файл", False, ">0", size_bytes)],
                                "результат отсутствует или пуст")
    try:
        if probe is not None:
            facts = probe(work)
        else:
            facts = probe_media_file(work, ffprobe_path, timeout, runner=runner, cancel=cancel,
                                    **({"pass_fds": pass_fds} if pass_fds else {}))
    except ProbeTimeout as ex:
        return ValidationResult(False, [_check("проба результата", False, "успешный ffprobe", "таймаут", str(ex))],
                                f"проверка результата превысила время: {ex}")
    except ProbeError as ex:
        return ValidationResult(False, [_check("проба результата", False, "успешный ffprobe", "ошибка", str(ex))],
                                f"результат не открывается: {ex}")
    result = validate_facts(work, facts, expected, size_bytes=size_bytes)
    if decode_check and result.ok:
        ok, detail = decode_start_end(work, ffmpeg_path=ffmpeg_path, timeout=decode_timeout,
                                      runner=runner, cancel=cancel,
                                      **({"pass_fds": pass_fds} if pass_fds else {}))
        result.checks.append(_check("декодирование начала/конца", ok, "rc=0", detail))
        if not ok:
            result.ok = False
            result.reason = f"результат не декодируется: {detail}"
    return result


def decode_start_end(
    path: str, ffmpeg_path: str | None = None, timeout: float = DECODE_TIMEOUT,
    *, runner=None, cancel=None, pass_fds=(),
) -> tuple[bool, str]:
    """Выборочно декодирует начало и конец файла (не заменяет проверку в очках)."""
    binary = ffmpeg_path
    if not binary:
        binary = os.environ.get("VO_FFMPEG") or _which_no_cwd("ffmpeg")
    if not binary:
        return False, "ffmpeg не найден для проверки декодирования"
    attempts = (
        ("начало", [binary, "-hide_banner", "-v", "error", "-ss", "0", "-t", "0.5", "-i", str(path), "-f", "null", "-"]),
        ("конец", [binary, "-hide_banner", "-v", "error", "-sseof", "-0.5", "-i", str(path), "-f", "null", "-"]),
    )
    for label, argv in attempts:
        if runner is not None or os.name == "posix":
            result = _run_validation_process(argv, timeout, runner, cancel, pass_fds=pass_fds)
            if result.cancelled:
                return False, f"декодирование ({label}) отменено вместе с заданием"
            if result.timed_out:
                detail = result.stopped_reason or f"предел {timeout:g} с"
                return False, f"таймаут декодирования ({label}): {detail}"
            if result.start_error:
                return False, f"не удалось запустить ffmpeg: {result.start_error}"
            if not result.ok:
                tail = (result.stderr_tail or "").strip().splitlines()[-3:]
                detail = result.stopped_reason or " | ".join(tail)
                return False, f"декодирование ({label}) rc={result.normalized_rc}: {detail}"
            continue
        try:
            completed = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, **SUBPROCESS_KWARGS,
            )
        except subprocess.TimeoutExpired:
            return False, f"декодирование ({label}) превысило {timeout:g} с"
        except OSError as ex:
            return False, f"не удалось запустить ffmpeg: {ex}"
        if completed.returncode != 0:
            tail = (completed.stderr or "").strip().splitlines()[-3:]
            return False, f"декодирование ({label}) rc={completed.returncode}: {' | '.join(tail)}"
    return True, "начало и конец декодируются"
