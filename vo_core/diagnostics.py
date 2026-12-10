"""Диагностика энкодеров: короткие пробы, кэш сеанса и отчёт.

Модуль без Tkinter. Проверка состоит из двух режимов:
- null-sink: быстрый прогон без файла (`-f null -`);
- container: короткий файл в реальном контейнере на томе вывода.

Кэш привязан к путям/версиям ffmpeg/ffprobe, энкодеру, профилю и сигнатуре
исходника; смена настроек/файла не переиспользует старый результат.
"""

from __future__ import annotations

import dataclasses
import math
import os
import sys
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Callable, Hashable, Iterable

from vo_core import devices, encoders, process, storage, validation

DIAG_TIMEOUT = 45.0
DIAG_NO_PROGRESS = 20.0
CONTAINER_SUFFIX = ".mkv"
DIAG_MAX_OUTPUT_BYTES = 256 * 1024 * 1024  # FFmpeg может дописать пакет/трейлер сверх -fs.

DEFAULT_CRF = {
    "libx264": 23, "libx265": 28, "libsvtav1": 30,
    "libaom-av1": 30, "librav1e": 30,
}


@dataclass(frozen=True)
class DiagnosticProfile:
    duration: float = 10.0
    preset: object | None = None
    crf: int | None = None
    svtav1_lp: int = 2
    sink: str = "container"
    input_seek: float | None = None
    bitrate_mbps: int = 0

    def key(self) -> tuple:
        return (float(self.duration), str(self.preset), self.crf,
                int(self.svtav1_lp), self.sink, self.input_seek, self.bitrate_mbps)


@dataclass
class DiagnosticResult:
    encoder: str
    family: str
    status: str                 # ok / error / timeout / unavailable / slow / cancelled
    fps: float | None = None
    elapsed: float = 0.0
    frames: int = 0
    detail: str = ""
    cached: bool = False
    sink: str = "container"
    device_uuid: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def profile_for(encoder: str, *, duration: float = 10.0, sink: str = "container") -> DiagnosticProfile:
    spec = encoders.get_encoder(encoder)
    crf = DEFAULT_CRF.get(encoder, 28)
    return DiagnosticProfile(duration=duration, preset=spec.default_preset,
                             crf=crf, sink=sink)


def source_signature(path: str) -> tuple[str, int, int]:
    stat = os.stat(path)
    return (os.path.normcase(os.path.abspath(path)), int(stat.st_size), int(stat.st_mtime_ns))


class DiagnosticsCache:
    """Кэш результатов до конца сеанса; ключ включает инструменты/профиль/файл."""

    def __init__(self):
        self._items: dict[tuple, DiagnosticResult] = {}

    def key(self, tools: encoders.Toolchain, encoder: str, source: str,
            profile: DiagnosticProfile, device: Hashable = "") -> tuple:
        try:
            signature = source_signature(source)
        except OSError:
            signature = (os.path.normcase(os.path.abspath(source)), -1, -1)
        return (os.path.normcase(tools.ffmpeg), tools.ffmpeg_version,
                os.path.normcase(tools.ffprobe), tools.ffprobe_version,
                encoder, profile.key(), signature, device)

    def get(self, *args, **kwargs) -> DiagnosticResult | None:
        item = self._items.get(self.key(*args, **kwargs))
        if item is None:
            return None
        return dataclasses.replace(item, cached=True)

    def put(self, tools: encoders.Toolchain, encoder: str, source: str,
            profile: DiagnosticProfile, result: DiagnosticResult,
            device: Hashable = "") -> None:
        # Кэшируются только пригодные результаты. Ошибка/таймаут/отмена не должны
        # блокировать следующий запуск «Теста» до конца сеанса.
        if result.status not in ("ok", "slow"):
            return
        self._items[self.key(tools, encoder, source, profile, device)] = dataclasses.replace(result)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


def family_filter(results: Iterable[DiagnosticResult], family: str) -> list[DiagnosticResult]:
    family = (family or "").strip().lower()
    if not family or family == "все":
        return list(results)
    return [item for item in results if item.family == family]


def select_best(results: Iterable[DiagnosticResult]) -> DiagnosticResult | None:
    """Явный выбор лучшего только среди успешных; ошибки не превращаются в выбор."""
    good = [item for item in results if item.ok and item.fps is not None]
    return max(good, key=lambda item: item.fps, default=None)


def choose_reference(folder: str | None, *, probe_fn, cancel=None, fallback: str = "",
                     allowed_exts=('.mp4', '.avi', '.mkv', '.webm', '.m4v', '.flv')):
    """Выбирает самый крупный реальный файл; отмена прекращает обход."""
    best = None
    best_mp = 0.0
    if folder and os.path.isdir(folder):
        for dir_path, _dirs, files in os.walk(folder):
            if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                return fallback, None, 0, False
            for filename in files:
                if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                    return fallback, None, 0, False
                if not filename.lower().endswith(allowed_exts):
                    continue
                path = os.path.join(dir_path, filename)
                try:
                    if os.path.getsize(path) < 3000:
                        continue
                    facts = probe_fn(path)
                    width, height = facts.width, facts.height
                    if width and height:
                        mp = round(width * height / 1e6, 1)
                        if mp > best_mp:
                            best_mp = mp
                            duration = facts.duration
                            seek = 60 if duration and duration > 120 else 0
                            best = (os.path.abspath(path), mp, seek)
                except Exception:
                    continue
    if best is None:
        return fallback, None, 0, False
    return best[0], best[1], best[2], True


def run_dual(
    tools: encoders.Toolchain,
    source: str,
    *,
    runner,
    names: Iterable[str] | None = None,
    cancel=None,
    output_dir: str | None = None,
    cache: DiagnosticsCache | None = None,
    duration: float = 10.0,
    seek: float | None = None,
    on_result: Callable[[DiagnosticResult, int, int], None] | None = None,
) -> tuple[list[DiagnosticResult], DiagnosticResult | None]:
    """Null-sink по всем энкодерам, затем container-проба лучшего."""
    names = list(names or encoders.encoder_names())
    results: list[DiagnosticResult] = []
    for index, name in enumerate(names, start=1):
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            break
        profile = profile_for(name, duration=duration, sink="null")
        if seek:
            profile = dataclasses.replace(profile, input_seek=seek)
        item = run_probe(tools, name, source, profile=profile, runner=runner,
                         cancel=cancel, output_dir=output_dir, cache=cache)
        results.append(item)
        if on_result is not None:
            on_result(item, index, len(names))
        if item.status == "cancelled":
            break
    best = select_best(results)
    if best is not None:
        container_profile = profile_for(best.encoder, duration=duration, sink="container")
        if seek:
            container_profile = dataclasses.replace(container_profile, input_seek=seek)
        container = run_probe(tools, best.encoder, source, profile=container_profile,
                              runner=runner, cancel=cancel, output_dir=output_dir,
                              cache=cache)
        if container.ok:
            best.detail = f"{best.detail}; container OK"
        elif container.status == "cancelled":
            results.append(container)
            return results, None
        else:
            best.status = "error"
            best.detail = f"{best.detail}; container: {container.detail}"
            best = select_best(results)
    return results, best


def run_probe(
    tools: encoders.Toolchain,
    encoder: str,
    source: str,
    *,
    profile: DiagnosticProfile | None = None,
    runner,
    cancel=None,
    output_dir: str | None = None,
    timeout: float = DIAG_TIMEOUT,
    device_key: str = "",
    cache: DiagnosticsCache | None = None,
    gpu_binding: devices.GpuBinding | None = None,
    verify_container: bool = False,
) -> DiagnosticResult:
    """Короткая null/container-проба; проверенный binding определяет env и argv.

    Для явного NVENC строгая проверка образца обязательна. Опция включает
    ту же проверку для других энкодеров, не меняя поведение старого Windows GUI.
    """
    profile = profile or profile_for(encoder, sink="container")
    defaults = profile_for(encoder, sink=profile.sink, duration=profile.duration)
    profile = dataclasses.replace(
        profile,
        preset=profile.preset if profile.preset is not None else defaults.preset,
        crf=profile.crf if profile.crf is not None else defaults.crf,
    )
    spec = encoders.get_encoder(encoder)
    linux = sys.platform.startswith("linux")
    real_binding = isinstance(gpu_binding, devices.GpuBinding)
    device_uuid = gpu_binding.uuid if real_binding else ""

    def outcome(status: str, detail: str) -> DiagnosticResult:
        return DiagnosticResult(encoder, spec.family, status, detail=detail,
                                sink=profile.sink, device_uuid=device_uuid)

    def cancelled() -> bool:
        return cancel is not None and cancel.is_set()

    if cancelled():
        return outcome("cancelled", "отменено")
    if not spec.available:
        return outcome("unavailable", spec.unavailable_reason)
    if gpu_binding is not None and (not real_binding or not linux or spec.kind != "nvenc"):
        return outcome("unavailable", "привязка GPU допустима только для NVENC на Linux")
    if linux and spec.kind == "nvenc" and gpu_binding is None:
        return outcome("unavailable", "на Linux для NVENC требуется подтверждённый UUID GPU")
    if profile.sink not in ("null", "container"):
        return outcome("error", f"неизвестный вид пробы: {profile.sink!r}")
    try:
        duration, deadline = float(profile.duration), float(timeout)
        seek = float(profile.input_seek or 0)
        if not (math.isfinite(duration) and duration > 0 and math.isfinite(deadline)
                and deadline > 0 and math.isfinite(seek) and seek >= 0):
            return outcome("error", "некорректная длительность, смещение или таймаут пробы")
    except (TypeError, ValueError, OverflowError):
        return outcome("error", "некорректная длительность, смещение или таймаут пробы")

    try:
        env = gpu_binding.env if gpu_binding is not None else None
    except devices.DeviceError as ex:
        return outcome("unavailable", str(ex))
    strict_container = profile.sink == "container" and (real_binding or verify_container)
    if real_binding or strict_container:
        device_key = (device_key, device_uuid,
                      gpu_binding.device.driver_version if real_binding else "",
                      strict_container, os.path.abspath(output_dir) if strict_container and output_dir else None)
    if cache is not None:
        hit = cache.get(tools, encoder, source, profile, device_key)
        if hit is not None:
            return hit
    try:
        encoders.verify_encoder_available(
            tools, encoder, **({"runner": runner, "cancel": cancel} if linux else {}))
    except (encoders.EncoderError, encoders.ToolError) as ex:
        return outcome("unavailable", str(ex))
    if cancelled():
        return outcome("cancelled", "отменено")

    output = None
    owned_output = False  # Только старый Windows-путь; Linux владеет через scratch.
    fps_values: list[float] = []
    frames_seen = [0]
    container_size = 0
    validation_error = ""
    expected = None
    source_facts = None
    scratch = None
    scratch_fds = ()

    def on_progress(frames, fps):
        frames_seen[0] = max(frames_seen[0], int(frames))
        if fps is not None:
            fps_values.append(float(fps))

    try:
        with ExitStack() as resources:
            runner_options = {}
            if profile.sink == "container":
                target_dir = os.path.abspath(output_dir or os.path.dirname(os.path.abspath(source)))
                suffix = CONTAINER_SUFFIX
                if strict_container:
                    # Пакет сохраняет контейнер входа; проба проверяет реальный режим,
                    # а не успех в универсальном MKV при непригодном целевом контейнере.
                    suffix = encoders.container_of(source)
                    source_facts = validation.probe_media_file(
                        source, tools.ffprobe, timeout=deadline, runner=runner, cancel=cancel,
                    )
                    policy = encoders.stream_policy_reason(source_facts, "probe" + suffix, encoder)
                    if policy:
                        return outcome("unavailable", policy)
                    expected = validation.expected_from_source(source_facts, encoder)
                    remaining = (source_facts.duration or 0) - seek
                    if remaining <= 0:
                        return outcome("error", "начало пробы за пределами длительности исходника")
                    # Главы и субтитры не обязаны присутствовать в коротком фрагменте.
                    expected = dataclasses.replace(expected, duration=min(duration, remaining),
                                                   chapters=None, subtitle_streams=None)
                if linux:
                    dest = resources.enter_context(storage.open_linux_destination(
                        os.path.join(target_dir, ".vo-diag" + suffix),
                        output_dir=target_dir, create=True,
                    ))
                    if dest.free_bytes() <= storage.DEFAULT_RESERVE_BYTES:
                        return outcome("error", "не хватает резерва на томе диагностики")
                    scratch = resources.enter_context(dest.create_scratch())
                    output, scratch_fds = scratch.writer_target()
                    if strict_container:
                        next_check = time.monotonic()

                        def on_tick() -> str | None:
                            nonlocal next_check
                            now = time.monotonic()
                            if now < next_check:
                                return None
                            next_check = now + 0.25
                            if dest.free_bytes() <= storage.DEFAULT_RESERVE_BYTES:
                                return "не хватает резерва на томе диагностики"
                            try:
                                if scratch.observe_writer() >= DIAG_MAX_OUTPUT_BYTES:
                                    return "превышен предел диагностического файла (256 MiB)"
                            except FileNotFoundError:
                                pass
                            return None

                        runner_options["on_tick"] = on_tick
                else:
                    for _attempt in range(5):
                        candidate = os.path.join(
                            target_dir, f".vo-diag-{uuid.uuid4().hex[:10]}{suffix}",
                        )
                        if not os.path.lexists(candidate):
                            output = candidate
                            break
                    if output is None or os.path.lexists(output):
                        return outcome("error", "не удалось подобрать свободное имя diag-контейнера")
                    owned_output = True
            if cancelled():
                return outcome("cancelled", "отменено")
            argv = encoders.build_ffmpeg_command(
                tools, source, output or "",
                encoder=encoder, preset=profile.preset, crf=profile.crf,
                svtav1_lp=profile.svtav1_lp if encoder == "libsvtav1" else None,
                bitrate_mbps=profile.bitrate_mbps,
                duration_seconds=duration, null_sink=(profile.sink == "null"),
                input_seek=int(seek) if seek.is_integer() else seek,
                strict_unofficial=bool(source_facts and source_facts.side_data_types),
                color_metadata=(source_facts.color_primaries, source_facts.color_transfer,
                                source_facts.color_space) if source_facts else None,
                gpu_binding=gpu_binding,
                max_output_bytes=DIAG_MAX_OUTPUT_BYTES if strict_container else None,
            )
            request = process.ProcessRequest(
                argv=argv, env=env,
                deadline_seconds=deadline,
                no_progress_timeout=DIAG_NO_PROGRESS,
                stderr_limit_bytes=32 * 1024,
                tick_interval=0.1,
                stop_grace_seconds=1.0, pass_fds=scratch_fds,
            )
            result = runner.run(request, cancel=cancel, on_progress=on_progress, **runner_options)
            total_frames = max(frames_seen[0], int(result.frames or 0))
            if output and result.ok and not result.stopped_reason and not cancelled():
                if os.path.isfile(output) and os.path.getsize(output) > 0:
                    container_size = scratch.seal() if scratch is not None else os.path.getsize(output)
                if expected is not None and container_size and total_frames > 0:
                    if container_size >= DIAG_MAX_OUTPUT_BYTES:
                        return outcome("error", "превышен предел диагностического файла (256 MiB)")
                    if linux and dest.free_bytes() <= storage.DEFAULT_RESERVE_BYTES:
                        return outcome("error", "не хватает резерва на томе диагностики")
                    check_path, check_fds = scratch.reader_target() if scratch is not None else (output, ())
                    check = validation.validate_output(
                        check_path, expected, ffprobe_path=tools.ffprobe, timeout=deadline,
                        decode_check=True, ffmpeg_path=tools.ffmpeg, decode_timeout=deadline,
                        runner=runner, cancel=cancel,
                        **({"pass_fds": check_fds} if check_fds else {}),
                    )
                    if not check.ok:
                        validation_error = check.reason or "контейнер не прошёл проверку"
                    elif scratch is not None:
                        scratch.seal()  # После чтения проверяем, что это тот же файл.
    except (devices.DeviceError, encoders.EncoderError, encoders.ToolError) as ex:
        return outcome("unavailable", str(ex))
    except validation.ProbeTimeout as ex:
        return outcome("cancelled" if cancelled() else "timeout", str(ex))
    except Exception as ex:  # Ошибка пробы не должна прерывать весь пакет диагностики.
        return outcome("cancelled" if cancelled() else "error", f"{type(ex).__name__}: {ex}")
    finally:
        if owned_output and output:
            try:
                os.remove(output)
            except OSError:
                pass

    elapsed = float(result.elapsed or 0.0)
    avg_fps = sum(fps_values) / len(fps_values) if fps_values else None
    fps_source = "ffmpeg"
    # NVENC/MediaFoundation иногда печатают fps=0.0, хотя кадры идут: нельзя
    # показывать такой кодек как «0 fps» или недоступный. Считаем по кадрам.
    # Если прогресс вообще не сообщил fps (None), кодек не получает выдуманный
    # рейтинг и не может стать «лучшим». Без elapsed рейтинг тоже не выдумываем.
    if fps_values and max(fps_values) <= 0 and total_frames > 0:
        avg_fps = total_frames / elapsed if elapsed > 0 else None
        fps_source = "frames/elapsed" if avg_fps is not None else "unknown"
    if result.cancelled or cancelled():
        status, detail = "cancelled", "отменено"
    elif result.timed_out:
        status, detail = "timeout", f"таймаут/нет вывода ({result.stopped_reason or 'deadline'})"
    elif result.start_error:
        status, detail = "error", f"не удалось запустить: {result.start_error}"
    elif result.stopped_reason:
        status, detail = "error", result.stopped_reason
    elif result.normalized_rc != 0:
        tail = (result.stderr_tail or "").strip().splitlines()[-2:]
        status, detail = "error", f"rc={result.normalized_rc}: {' | '.join(tail)}"
    elif scratch is not None and scratch.cleanup_error:
        status, detail = "error", f"безопасная очистка образца не завершена: {scratch.cleanup_error}"
    elif validation_error:
        status, detail = "error", validation_error
    elif profile.sink == "container" and container_size <= 0:
        status, detail = "error", "контейнер не создан"
    elif total_frames <= 0:
        status, detail = "timeout", "проба не подтвердила закодированные кадры"
    elif not (real_binding or verify_container) and avg_fps is not None and avg_fps < 1.0 and elapsed >= 5.0:
        status, detail = "slow", "меньше 1 fps дольше 5 с"
    else:
        status, detail = "ok", "проба успешна"
        if avg_fps is not None and avg_fps < 1.0 and elapsed >= 5.0:
            detail += " (меньше 1 fps; доступность подтверждена, скорость низкая)"
        if fps_source == "frames/elapsed":
            detail += " (fps рассчитан по кадрам)"
    final = DiagnosticResult(encoder, spec.family, status, fps=avg_fps,
                             elapsed=elapsed, frames=total_frames, detail=detail,
                             sink=profile.sink, device_uuid=device_uuid)
    if cache is not None:
        cache.put(tools, encoder, source, profile, final, device_key)
    return final


def run_matrix(
    tools: encoders.Toolchain,
    source: str,
    *,
    runner,
    cancel=None,
    encoders_list: Iterable[str] | None = None,
    profile: DiagnosticProfile | None = None,
    output_dir: str | None = None,
    cache: DiagnosticsCache | None = None,
    on_result: Callable[[DiagnosticResult, int, int], None] | None = None,
    timeout: float = DIAG_TIMEOUT,
) -> list[DiagnosticResult]:
    names = list(encoders_list or encoders.encoder_names())
    results: list[DiagnosticResult] = []
    for index, name in enumerate(names, start=1):
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            break
        item_profile = profile or profile_for(name, sink="container")
        result = run_probe(tools, name, source, profile=item_profile, runner=runner,
                           cancel=cancel, output_dir=output_dir, timeout=timeout,
                           cache=cache)
        results.append(result)
        if on_result is not None:
            on_result(result, index, len(names))
        if result.status == "cancelled":
            break
    return results


def report_text(results: Iterable[DiagnosticResult]) -> str:
    items = list(results)
    if not items:
        return "Результатов нет."
    lines = ["Энкодер | семейство | статус | fps | подробности"]
    for item in items:
        fps = f"{item.fps:.2f}" if item.fps is not None else "—"
        lines.append(f"{item.encoder} | {item.family} | {item.status} | {fps} | {item.detail}")
    best = select_best(items)
    lines.append("")
    lines.append(f"Лучший: {best.encoder} ({best.fps:.2f} fps)" if best else "Лучший: нет успешных проб")
    return "\n".join(lines)
