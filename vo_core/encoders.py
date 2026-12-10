"""Единый реестр энкодеров FFmpeg, поиск пары инструментов и построение argv.

Правила модуля:
- никаких shell-строк и произвольных аргументов: только известные поля профиля;
- x264/x265 используют именованные presets, SVT — численные, NVENC — p1…p7;
- неподтверждённый режим/железо помечается unavailable, а не получает
  универсальный CRF/QP;
- пути инструментов абсолютные, CWD автоматически не просматривается.

Модуль без Tkinter и без побочных эффектов при импорте.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Sequence

from vo_core.devices import DeviceError, GpuBinding

SUBPROCESS_KWARGS = {}
if sys.platform == "win32" and getattr(subprocess, "CREATE_NO_WINDOW", None) is not None:
    SUBPROCESS_KWARGS["creationflags"] = subprocess.CREATE_NO_WINDOW


class ToolError(RuntimeError):
    """Не удалось найти/проверить ffmpeg+ffprobe."""


class ToolCancelled(ToolError):
    """Отмена поиска инструментов: не продолжать перебор других путей."""


class EncoderError(ValueError):
    """Неизвестный энкодер или недопустимый профиль."""


@dataclass(frozen=True)
class Toolchain:
    ffmpeg: str
    ffprobe: str
    ffmpeg_version: str
    ffprobe_version: str

    @property
    def directory(self) -> str:
        return os.path.dirname(os.path.abspath(self.ffmpeg))


@dataclass(frozen=True)
class EncoderSpec:
    name: str
    family: str                 # h264 / hevc / av1
    kind: str                   # cpu / nvenc / qsv / amf / mf / vaapi
    quality_kind: str           # crf / cq / global_quality / qp / amf / mf
    preset_kind: str            # name / number / nvenc
    presets: tuple[str, ...]
    default_preset: str
    quality_min: float = 0
    quality_max: float = 63
    max_bit_depth: int = 10
    supports_bitrate: bool = True
    available: bool = True
    unavailable_reason: str = ""

    def display_preset(self) -> str:
        if self.preset_kind == "name":
            return ", ".join(self.presets)
        if self.preset_kind == "nvenc":
            return "p1…p7"
        return f"{self.presets[0]}…{self.presets[-1]}"


# Только реальные имена из `ffmpeg -encoders`; VAAPI есть в сборке, но на
# целевом Windows не подтверждён и не обещается.
ENCODERS: dict[str, EncoderSpec] = {
    "libx264": EncoderSpec(        "libx264", "h264", "cpu", "crf", "name",
        ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium",
         "slow", "slower", "veryslow", "placebo"),
        "medium", 0, 51, 10,
    ),
    "libx265": EncoderSpec(
        "libx265", "hevc", "cpu", "crf", "name",
        ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium",
         "slow", "slower", "veryslow", "placebo"),
        "medium", 0, 51, 12,
    ),
    "libsvtav1": EncoderSpec(
        "libsvtav1", "av1", "cpu", "crf", "number",
        tuple(str(value) for value in range(0, 14)), "7", 0, 63, 10,
    ),
    "libaom-av1": EncoderSpec(
        "libaom-av1", "av1", "cpu", "aom", "number",
        tuple(str(value) for value in range(0, 9)), "6", 0, 63, 12,
    ),
    "librav1e": EncoderSpec(
        "librav1e", "av1", "cpu", "rav1e", "number",
        tuple(str(value) for value in range(0, 11)), "7", 0, 255, 12,
    ),
    # NVENC: CQ + p1…p7; 10-bit доступен в p010.
    "hevc_nvenc": EncoderSpec(
        "hevc_nvenc", "hevc", "nvenc", "cq", "nvenc",
        tuple(f"p{value}" for value in range(1, 8)), "p4", 0, 51, 10,
    ),
    "av1_nvenc": EncoderSpec(
        "av1_nvenc", "av1", "nvenc", "cq", "nvenc",
        tuple(f"p{value}" for value in range(1, 8)), "p4", 0, 63, 10,
    ),
    # QSV: global_quality + численный preset 0…7.
    "hevc_qsv": EncoderSpec(
        "hevc_qsv", "hevc", "qsv", "global_quality", "number",
        tuple(str(value) for value in range(0, 8)), "4", 1, 51, 10,
    ),
    "av1_qsv": EncoderSpec(
        "av1_qsv", "av1", "qsv", "global_quality", "number",
        tuple(str(value) for value in range(0, 8)), "4", 1, 63, 10,
    ),
    # AMF: CQP через qp_i/qp_p (проверяется по help перед запуском).
    "hevc_amf": EncoderSpec(
        "hevc_amf", "hevc", "amf", "amf", "number",
        ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10"),
        "4", 0, 51, 10,
    ),
    "av1_amf": EncoderSpec(
        "av1_amf", "av1", "amf", "amf", "number",
        ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10"),
        "4", 0, 63, 10,
    ),
    # MediaFoundation: quality 0…100, режим качества, без универсального QP.
    "hevc_mf": EncoderSpec(
        "hevc_mf", "hevc", "mf", "mf", "number",
        tuple(str(value) for value in range(0, 101)), "50", 0, 100, 8,
    ),
    "av1_mf": EncoderSpec(
        "av1_mf", "av1", "mf", "mf", "number",
        tuple(str(value) for value in range(0, 101)), "50", 0, 100, 8,
    ),
    # VAAPI не обещается на Windows; оставлен в реестре только как unavailable.
    "hevc_vaapi": EncoderSpec(
        "hevc_vaapi", "hevc", "vaapi", "qp", "number",
        tuple(str(value) for value in range(0, 8)), "4", 0, 51, 10,
        available=False, unavailable_reason="VAAPI не поддерживается на целевом Windows",
    ),
    "av1_vaapi": EncoderSpec(
        "av1_vaapi", "av1", "vaapi", "qp", "number",
        tuple(str(value) for value in range(0, 8)), "4", 0, 63, 10,
        available=False, unavailable_reason="VAAPI не поддерживается на целевом Windows",
    ),
}


DISPLAY_ORDER = (
    "libaom-av1", "libsvtav1", "librav1e",
    "av1_qsv", "av1_nvenc", "av1_amf", "av1_mf", "av1_vaapi",
    "libx264", "libx265",
    "hevc_qsv", "hevc_nvenc", "hevc_amf", "hevc_mf", "hevc_vaapi",
)


def encoder_names() -> tuple[str, ...]:
    return tuple(name for name in DISPLAY_ORDER if name in ENCODERS)


def get_encoder(name: str) -> EncoderSpec:
    spec = ENCODERS.get(str(name))
    if spec is None:
        raise EncoderError(f"неизвестный энкодер {name!r}")
    return spec


def family_of(name: str) -> str:
    return get_encoder(name).family


def svtav1_retry_lp(encoder: str, rc: int, resolved_lp: int, cancelled: bool) -> int | None:
    """Повтор SVT-AV1 только при подтверждённом ENOMEM; access violation не маскируется."""
    if cancelled:
        return None
    if encoder != "libsvtav1" or int(resolved_lp) <= 1:
        return None
    if int(rc) == -12:
        return int(resolved_lp) - 1
    return None


REFERENCE_BITRATE_HEIGHT = 3840  # Базовая высота шкалы битрейта (4K по высоте, как задано в UI)


def scale_bitrate_for_height(base_mbps: object, height: object,
                             reference_height: int = REFERENCE_BITRATE_HEIGHT) -> int:
    """Пересчитывает базовый 4K-битрейт на фактическую высоту кадра.

    Линейно по высоте: 3840 -> base, 2160 -> 56%, 3584 -> 93%.
    Если высота неизвестна/некорректна, возвращает base (без выдуманного scaling).
    """
    try:
        base = int(base_mbps)
    except (TypeError, ValueError):
        base = 0
    if base <= 0:
        return 0
    try:
        actual_height = int(height)
    except (TypeError, ValueError):
        return base
    if actual_height <= 0 or reference_height <= 0:
        return base
    return max(1, int(round(base * actual_height / reference_height)))


def choose_bitrate_for_source(base_mbps: object, height: object,
                              source_video_bitrate_bps: object,
                              source_codec: str = "",
                              target_codec: str = "",
                              min_gap_mbps: float = 5.0,
                              reference_height: int = REFERENCE_BITRATE_HEIGHT):
    """Возвращает (битрейт, причина).

    База — потолок для целевого кодека. Для AV1→не-AV1 к исходному битрейту
    добавляется 20 % (компенсация потери эффективности), но итог не выше
    потолка. Для остальных: если потолок выше исходника на 5+ Мбит/с,
    используем исходник, чтобы не раздувать файл.
    """
    target = scale_bitrate_for_height(base_mbps, height, reference_height)
    if target <= 0:
        return 0, "quality"
    try:
        source_mbps = float(source_video_bitrate_bps) / 1_000_000.0
    except (TypeError, ValueError):
        return target, "target"
    if source_mbps <= 0:
        return target, "target"

    source_is_av1 = str(source_codec or "").strip().lower() == "av1"
    try:
        target_is_av1 = bool(target_codec) and get_encoder(str(target_codec)).family == "av1"
    except EncoderError:
        target_is_av1 = False
    if source_is_av1 and not target_is_av1:
        wanted = max(1, int(round(source_mbps * 1.20)))
        if wanted >= target:
            return target, "av1_ceiling"
        return wanted, "av1_uplift"

    if target - source_mbps >= min_gap_mbps:
        return max(1, int(round(source_mbps))), "source"
    return target, "target"


def normalize_preset(name: str, value: object, *, bitrate_mbps: int = 0) -> str:
    """Приводит preset к каноническому виду; числа x264/x265 — индекс имени."""
    spec = get_encoder(name)
    text = str(value).strip().lower()
    if not text:
        raise EncoderError(f"{name}: preset не задан")
    if spec.preset_kind == "name":
        if text in spec.presets:
            return text
        if text.isdigit():
            index = int(text)
            if 0 <= index < len(spec.presets):
                return spec.presets[index]
        raise EncoderError(
            f"{name}: preset {value!r} недопустим; допустимо: {spec.display_preset()}"
        )
    if spec.preset_kind == "nvenc":
        if text.startswith("p") and text[1:].isdigit():
            number = int(text[1:])
            if 1 <= number <= 7:
                return f"p{number}"
        if text.isdigit() and 1 <= int(text) <= 7:
            return f"p{int(text)}"
        raise EncoderError(f"{name}: preset {value!r} недопустим; допустимо p1…p7")
    if not text.lstrip("-").isdigit():
        raise EncoderError(f"{name}: preset {value!r} должен быть числом")
    number = int(text)
    allowed = {int(item) for item in spec.presets}
    if number not in allowed:
        raise EncoderError(
            f"{name}: preset {number} вне диапазона {spec.display_preset()}"
        )
    return str(number)


def quality_args(name: str, preset: object, crf: object, *, bitrate_mbps: int = 0,
                 svtav1_lp: int | None = None) -> list[str]:
    """Строит только проверенные параметры качества; без shell и свободных строк."""
    spec = get_encoder(name)
    normalized_preset = normalize_preset(name, preset, bitrate_mbps=bitrate_mbps)
    if bitrate_mbps:
        if not spec.supports_bitrate:
            raise EncoderError(f"{name}: режим битрейта не подтверждён")
        try:
            bitrate = int(bitrate_mbps)
        except (TypeError, ValueError):
            raise EncoderError(f"{name}: битрейт должен быть целым") from None
        if bitrate <= 0:
            raise EncoderError(f"{name}: битрейт должен быть > 0")
        args = ["-b:v", f"{bitrate}M"]
        if spec.kind == "nvenc":
            # NVENC в VBR игнорировал -maxrate и выдавал 36,5 вместо 30 Мбит/с
            # на VR 4096p. CBR держит среднее у цели.
            args += ["-preset", normalized_preset, "-rc", "cbr"]
        elif name in ("libx264", "libx265"):
            args += ["-preset", normalized_preset]
            # VBV-потолок с запасом 8%: не выходить за допуск 10% проверки.
            maxrate = max(1, int(round(bitrate * 1.08)))
            args += ["-maxrate", f"{maxrate}M", "-bufsize", f"{maxrate * 2}M"]
        return args

    try:
        quality = float(crf)
    except (TypeError, ValueError):
        raise EncoderError(f"{name}: CRF/QP должен быть числом") from None
    if not (spec.quality_min <= quality <= spec.quality_max):
        raise EncoderError(
            f"{name}: качество {quality} вне диапазона {spec.quality_min:g}…{spec.quality_max:g}"
        )

    quality_text = str(int(quality)) if quality.is_integer() else f"{quality:g}"
    if spec.quality_kind == "crf":
        args = ["-crf", quality_text, "-preset", normalized_preset]
        if name == "libsvtav1":
            lp = 0 if svtav1_lp is None else int(svtav1_lp)
            args += ["-svtav1-params", f"fast-decode=2:lp={lp}"]
        return args
    if spec.quality_kind == "aom":
        # libaom: -cpu-used, а не -preset; -crf остаётся.
        return ["-crf", quality_text, "-cpu-used", normalized_preset]
    if spec.quality_kind == "rav1e":
        # librav1e: -speed и -qp; -crf/-preset не поддерживаются.
        return ["-qp", quality_text, "-speed", normalized_preset]
    if spec.quality_kind == "cq":
        return ["-cq", quality_text, "-preset", normalized_preset]
    if spec.quality_kind == "global_quality":
        return ["-global_quality", quality_text, "-preset", normalized_preset]
    if spec.quality_kind == "amf":
        # Проверено по `-h encoder=hevc_amf`: CQP qp_i/qp_p + качественный preset.
        return ["-rc", "cqp", "-qp_i", quality_text, "-qp_p", quality_text,
                "-preset", normalized_preset]
    if spec.quality_kind == "mf":
        return ["-quality", normalized_preset]
    if spec.quality_kind == "qp":
        return ["-qp", quality_text]
    raise EncoderError(f"{name}: неизвестный режим качества {spec.quality_kind!r}")


COLOR_PRIMARIES_CODES = {
    "bt709": 1, "bt470m": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7,
    "film": 8, "bt2020": 9, "smpte428": 10, "smpte431": 11, "smpte432": 12,
    "jedec-p22": 22,
}
COLOR_TRANSFER_CODES = {
    "bt709": 1, "gamma22": 4, "gamma28": 5, "smpte170m": 6, "smpte240m": 7,
    "linear": 8, "log": 9, "log_sqrt": 10, "iec61966-2-4": 11, "bt1361": 12,
    "iec61966-2-1": 13, "bt2020-10": 14, "bt2020-12": 15, "smpte2084": 16,
    "smpte428": 17, "arib-std-b67": 18,
}
COLOR_SPACE_CODES = {
    "rgb": 0, "bt709": 1, "fcc": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7,
    "ycgco": 8, "bt2020nc": 9, "bt2020c": 10, "smpte2085": 11,
    "chroma-derived-nc": 12, "chroma-derived-c": 13, "ictcp": 14,
}


def color_metadata_args(
    encoder: str, color_metadata: tuple[str | None, str | None, str | None] | None,
) -> list[str]:
    """VUI-метки через bitstream-фильтр, если исходник их объявил.

    Некоторые энкодеры (в частности NVENC) не пишут цветовые метки, когда они
    пришли только из контейнера. Фильтр восстанавливает VUI без перекодирования.
    """
    if not color_metadata:
        return []
    spec = ENCODERS.get(encoder)
    if spec is None:
        return []
    primaries, transfer, space = color_metadata
    family = spec.family
    if family == "hevc":
        name, prefix = "hevc_metadata", "colour"
    elif family == "h264":
        name, prefix = "h264_metadata", "colour"
    elif family == "av1":
        name, prefix = "av1_metadata", "color"
    else:
        return []
    options = []
    for key, value, table in (
        (f"{prefix}_primaries", primaries, COLOR_PRIMARIES_CODES),
        ("transfer_characteristics", transfer, COLOR_TRANSFER_CODES),
        ("matrix_coefficients", space, COLOR_SPACE_CODES),
    ):
        code = table.get((value or "").strip().lower())
        if code is not None:
            options.append(f"{key}={code}")
    return ["-bsf:v", f"{name}=" + ":".join(options)] if options else []


def build_ffmpeg_command(
    tools: Toolchain,
    input_path: str,
    output_path: str,
    *,
    encoder: str,
    preset: object,
    crf: object,
    bitrate_mbps: int = 0,
    svtav1_lp: int | None = None,
    progress: bool = True,
    input_seek: float | None = None,
    duration_seconds: float | None = None,
    null_sink: bool = False,
    strict_unofficial: bool = False,
    gpu_binding: GpuBinding | None = None,
    max_output_bytes: int | None = None,
    color_metadata: tuple[str | None, str | None, str | None] | None = None,
) -> tuple[str, ...]:
    """Полный argv. Для Linux NVENC передавать также `gpu_binding.env` в ProcessRequest."""
    spec = get_encoder(encoder)
    if not spec.available:
        raise EncoderError(f"{encoder}: {spec.unavailable_reason or 'недоступен'}")
    linux = sys.platform.startswith("linux")
    if gpu_binding is not None:
        if not linux or spec.kind != "nvenc" or not isinstance(gpu_binding, GpuBinding):
            raise EncoderError("привязка GPU допустима только для NVENC на Linux")
        try:
            _ = gpu_binding.env  # Проверяем, не изменилась ли исходная маска CUDA.
        except DeviceError as ex:
            raise EncoderError(str(ex)) from ex
    elif linux and spec.kind == "nvenc":
        raise EncoderError(f"{encoder}: на Linux требуется подтверждённый UUID GPU")
    if not os.path.isabs(tools.ffmpeg) or not os.path.isfile(tools.ffmpeg):
        raise ToolError(f"ffmpeg не является проверенным абсолютным путём: {tools.ffmpeg!r}")
    if not os.path.isabs(input_path) or not os.path.isfile(input_path):
        raise EncoderError(f"входной файл не найден: {input_path!r}")
    output_path = os.path.abspath(output_path)
    argv = [
        tools.ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-n",
    ]
    if input_seek is not None and input_seek > 0:
        argv += ["-ss", str(input_seek)]
    argv += ["-i", input_path, "-map", "0:v:0"]
    video_only = gpu_binding is not None and null_sink
    if not video_only:
        # Основное видео, все аудио/субтитры; без resize/filters.
        argv += ["-map", "0:a?", "-map", "0:s?", "-map_metadata", "0", "-map_chapters", "0"]
    argv += ["-c:v", encoder, *quality_args(
        encoder, preset, crf, bitrate_mbps=bitrate_mbps, svtav1_lp=svtav1_lp,
    )]
    if gpu_binding is not None:
        # В проверенной одноэлементной маске физическая карта имеет ordinal 0.
        argv += ["-gpu", "0"]
    if not null_sink:
        argv += color_metadata_args(encoder, color_metadata)
    if not video_only:
        argv += ["-c:a", "copy", "-c:s", "copy"]
    if duration_seconds is not None:
        argv += ["-t", str(duration_seconds)]
    if max_output_bytes is not None:
        if null_sink or not isinstance(max_output_bytes, int) or max_output_bytes <= 0:
            raise EncoderError("предел размера применим только к файлу и должен быть положительным")
        argv += ["-fs", str(max_output_bytes)]
    if strict_unofficial and not null_sink:
        # mov/mp4 пишет Spherical Mapping и Stereo 3D только в нестандартном
        # режиме; без флага FFmpeg молча теряет VR-метаданные при перекодировании.
        argv += ["-strict", "unofficial"]
    if progress:
        argv += ["-progress", "pipe:1"]
    if null_sink:
        argv += ["-f", "null", "-"]
    else:
        argv.append(output_path)
    return tuple(argv)


def _candidate_tool(path: str, name: str) -> str | None:
    candidate = os.path.abspath(path)
    if os.path.isdir(candidate):
        candidate = os.path.join(candidate, name)
    elif os.path.basename(candidate).lower() != name.lower():
        return None  # явный файл другого инструмента не должен подменять пару
    if not os.path.isabs(candidate) or not os.path.isfile(candidate):
        return None
    if sys.platform == "win32" and not candidate.lower().endswith(".exe"):
        return None
    return candidate


def _path_entries_without_cwd() -> list[str]:
    cwd = os.path.normcase(os.path.abspath(os.getcwd()))
    result = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip()
        if not entry or not os.path.isabs(entry):
            continue  # относительная запись — это поиск в CWD, запрещён
        absolute = os.path.abspath(entry)
        if os.path.normcase(absolute) == cwd:
            continue
        result.append(absolute)
    return result


def _check_tool_cancel(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise ToolCancelled("проверка FFmpeg/ffprobe отменена")


def _capture_tool(argv: Sequence[str], timeout: float, *, runner=None, cancel=None):
    """В Linux держим также короткие команды обнаружения в отдельной группе."""
    _check_tool_cancel(cancel)
    if not sys.platform.startswith("linux"):
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, **SUBPROCESS_KWARGS,
        )
    from vo_core.process import ProcessRequest, ProcessRunner

    if not math.isfinite(timeout) or timeout <= 0:
        raise ToolError("таймаут проверки FFmpeg/ffprobe должен быть конечным и положительным")
    owner = runner if runner is not None else ProcessRunner("vo-toolchain")
    try:
        result = owner.run(ProcessRequest(
            argv=tuple(argv), deadline_seconds=timeout, capture_stdout=True,
            stop_grace_seconds=0.5,
        ), cancel=cancel)
    finally:
        if runner is None:
            owner.close()
    if result.cancelled:
        raise ToolCancelled("проверка FFmpeg/ffprobe отменена")
    _check_tool_cancel(cancel)
    if result.timed_out:
        raise ToolError(f"проверка {argv[0]} превысила предел: {result.stopped_reason or f'{timeout:g} с'}")
    if result.start_error or result.stopped_reason or result.rc is None:
        detail = result.start_error or result.stopped_reason or "нет результата процесса"
        raise ToolError(f"не удалось проверить {argv[0]}: {detail}")
    if result.stdout_truncated or result.stderr_truncated:
        raise ToolError(f"проверка {argv[0]} вернула слишком большой вывод")
    return subprocess.CompletedProcess(argv, result.rc, result.stdout_text, result.stderr_tail)


def _version(path: str, timeout: float = 10.0, *, runner=None, cancel=None) -> str:
    try:
        completed = _capture_tool([path, "-version"], timeout, runner=runner, cancel=cancel)
    except (OSError, subprocess.SubprocessError) as ex:
        raise ToolError(f"не удалось запустить {path}: {ex}") from ex
    if completed.returncode != 0:
        tail = (completed.stderr or "").strip().splitlines()[-2:]
        raise ToolError(f"{path} -version rc={completed.returncode}: {' | '.join(tail)}")
    first = (completed.stdout or "").strip().splitlines()
    if not first:
        raise ToolError(f"{path} -version не вернул версию")
    return first[0].strip()


def discover_toolchain(explicit_dir: str | None = None,
                       path_entries: Sequence[str] | None = None, *,
                       runner=None, cancel=None) -> Toolchain:
    """Ищет пару ffmpeg/ffprobe: явный каталог, VO_FFMPEG_DIR, затем PATH (без CWD)."""
    _check_tool_cancel(cancel)
    directories: list[str] = []
    if explicit_dir:
        directories.append(os.path.abspath(explicit_dir))
    env_dir = os.environ.get("VO_FFMPEG_DIR")
    if env_dir:
        directories.append(os.path.abspath(env_dir))
    if path_entries is None:
        directories.extend(_path_entries_without_cwd())
    else:
        cwd = os.path.normcase(os.path.abspath(os.getcwd()))
        directories.extend(
            os.path.abspath(entry) for entry in path_entries
            if entry and os.path.isabs(entry) and os.path.normcase(os.path.abspath(entry)) != cwd
        )
    seen = set()
    errors: list[str] = []
    ownership = {"runner": runner, "cancel": cancel} if runner is not None or cancel is not None else {}
    for directory in directories:
        _check_tool_cancel(cancel)
        key = os.path.normcase(directory)
        if key in seen:
            continue
        seen.add(key)
        ffmpeg = _candidate_tool(directory, "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
        ffprobe = _candidate_tool(directory, "ffprobe.exe" if sys.platform == "win32" else "ffprobe")
        if not ffmpeg or not ffprobe:
            continue
        try:
            ffmpeg_version = _version(ffmpeg, **ownership)
            ffprobe_version = _version(ffprobe, **ownership)
        except ToolCancelled:
            raise
        except ToolError as ex:
            errors.append(str(ex))
            continue
        return Toolchain(ffmpeg, ffprobe, ffmpeg_version, ffprobe_version)
    _check_tool_cancel(cancel)
    detail = f"; последняя ошибка: {errors[-1]}" if errors else ""
    pair = "парой .exe" if sys.platform == "win32" else "парой ffmpeg и ffprobe"
    raise ToolError(f"ffmpeg/ffprobe не найдены: укажите каталог с {pair} или PATH" + detail)


def available_encoder_names(ffmpeg_path: str, *, timeout: float = 10.0,
                            runner=None, cancel=None) -> set[str]:
    """Реальные энкодеры сборки по `ffmpeg -encoders` (без shell)."""
    completed = _capture_tool([ffmpeg_path, "-hide_banner", "-encoders"], timeout,
                              runner=runner, cancel=cancel)
    if completed.returncode != 0:
        raise ToolError(f"ffmpeg -encoders rc={completed.returncode}")
    names = set()
    for line in (completed.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            names.add(parts[1])
    return names


def encoder_help(ffmpeg_path: str, encoder: str, *, timeout: float = 10.0,
                 runner=None, cancel=None) -> str:
    completed = _capture_tool([ffmpeg_path, "-hide_banner", "-h", f"encoder={encoder}"], timeout,
                              runner=runner, cancel=cancel)
    text = (completed.stdout or "") + (completed.stderr or "")
    if completed.returncode != 0 or "Unknown encoder" in text:
        raise EncoderError(f"{encoder}: FFmpeg не знает этот энкодер")
    if "Encoder not found" in text:
        raise EncoderError(f"{encoder}: FFmpeg не нашёл этот энкодер")
    return text


def verify_encoder_available(tools: Toolchain, encoder: str, *, runner=None, cancel=None) -> None:
    _check_tool_cancel(cancel)
    spec = get_encoder(encoder)
    if not spec.available:
        raise EncoderError(f"{encoder}: {spec.unavailable_reason or 'недоступен'}")
    ownership = {"runner": runner, "cancel": cancel} if runner is not None or cancel is not None else {}
    if encoder not in available_encoder_names(tools.ffmpeg, **ownership):
        raise EncoderError(f"{encoder}: отсутствует в этой сборке FFmpeg")
    text = encoder_help(tools.ffmpeg, encoder, **ownership)
    if spec.quality_kind == "amf" and ("-qp_i" not in text or "-qp_p" not in text):
        raise EncoderError(f"{encoder}: CQP qp_i/qp_p не подтверждены этой сборкой")
    if spec.quality_kind == "mf" and "-quality" not in text:
        raise EncoderError(f"{encoder}: режим качества не подтверждён этой сборкой")


def container_of(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def stream_policy_reason(facts, output_path: str, encoder: str) -> str | None:
    """Fail-closed проверка контейнера/потоков до кодирования.

    Возвращает причину блокировки или None. Не перекодирует и не меняет
    материал: неподдержанная комбинация просто не запускается.
    """
    spec = get_encoder(encoder)
    container = container_of(output_path)
    audio_codecs = tuple(str(item).lower() for item in getattr(facts, "audio_codecs", ()))
    subtitle_codecs = tuple(str(item).lower() for item in getattr(facts, "subtitle_codecs", ()))
    rotation = getattr(facts, "rotation", None)
    if rotation:
        return f"источник повёрнут на {rotation}°: автоповорот/геометрия не поддержаны политикой"
    bit_depth = facts.bit_depth
    if bit_depth is None:
        return (f"битность источника неизвестна (pix_fmt={getattr(facts, 'pix_fmt', None)!r}); "
                f"политика 10/8-bit не подтверждена")
    if bit_depth > spec.max_bit_depth:
        return (f"{bit_depth}-bit источник не поддержан энкодером {encoder} "
                f"(максимум {spec.max_bit_depth}-bit); downconvert запрещён")
    audio_streams = getattr(facts, "audio_streams", 0)
    subtitle_streams = getattr(facts, "subtitle_streams", 0)
    if audio_streams and not audio_codecs:
        return "аудиокодеки источника неизвестны: политика копирования не подтверждена"
    if subtitle_streams and not subtitle_codecs:
        return "кодеки субтитров источника неизвестны: политика копирования не подтверждена"
    if container in (".mp4", ".m4v"):
        if spec.family not in ("h264", "hevc", "av1"):
            return f"{encoder} несовместим с {container}"
        allowed_audio = {"aac", "mp3", "ac3", "eac3", "alac", "opus"}
        bad_audio = [codec for codec in audio_codecs if codec not in allowed_audio]
        if bad_audio:
            return f"аудио {', '.join(bad_audio)} нельзя копировать в {container}"
        bad_subs = [codec for codec in subtitle_codecs if codec not in {"mov_text"}]
        if bad_subs:
            return f"субтитры {', '.join(bad_subs)} нельзя копировать в {container} (нужен mov_text)"
    elif container == ".mkv":
        if facts.audio_streams and not audio_codecs:
            return "аудиокодеки неизвестны: политика копирования не подтверждена"
    elif container == ".webm":
        if spec.family != "av1" or encoder in ("av1_qsv", "av1_nvenc", "av1_amf", "av1_mf"):
            return f"{encoder} несовместим с WebM (нужен VP8/VP9/AV1 CPU)"
        bad_audio = [codec for codec in audio_codecs if codec not in {"opus", "vorbis"}]
        if bad_audio:
            return f"аудио {', '.join(bad_audio)} нельзя копировать в WebM"
        if subtitle_codecs:
            return "субтитры в WebM не поддержаны политикой копирования"
    elif container == ".avi":
        if spec.family not in ("h264",):
            return f"{encoder} несовместим с AVI"
        bad_audio = [codec for codec in audio_codecs if codec not in {"mp3", "ac3", "pcm_s16le"}]
        if bad_audio:
            return f"аудио {', '.join(bad_audio)} нельзя копировать в AVI"
        if subtitle_codecs:
            return "субтитры в AVI не поддержаны"
    elif container == ".flv":
        if spec.family not in ("h264",):
            return f"{encoder} несовместим с FLV"
        bad_audio = [codec for codec in audio_codecs if codec not in {"aac", "mp3"}]
        if bad_audio:
            return f"аудио {', '.join(bad_audio)} нельзя копировать в FLV"
        if subtitle_codecs:
            return "субтитры в FLV не поддержаны"
    else:
        return f"неизвестный контейнер {container or '—'}: политика не подтверждена"
    return None


def format_toolchain(tools: Toolchain) -> str:
    return (f"ffmpeg: {tools.ffmpeg} ({tools.ffmpeg_version})\n"
            f"ffprobe: {tools.ffprobe} ({tools.ffprobe_version})")
