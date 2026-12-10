"""Управление Video Organizer по SSH; Tk и GUI-модули не импортируются."""

from __future__ import annotations

import argparse
import math
import os
import re
import subprocess
import sys
import threading
from dataclasses import asdict, replace
from typing import TextIO

from vo_cli._io import BestEffortStderr, OutputWriter, SignalLatch, json_line, write_once
from vo_core import diagnostics, encoders, jobs, probe, process, storage

SCHEMA_VERSION = 1
SUPPORTED = ("libx265", "hevc_nvenc")
COUNT_KEYS = ("converted", "skipped", "conflict", "failed", "cancelled")
GPU_UUID = re.compile(r"GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
CODEC_ID = re.compile(r"[a-z0-9_]+")
MASKED = re.compile(r"(https?://)[^/\s@]+@|\b(password|passwd|token|secret|api[_-]?key)\s*[:=]\s*[^\s]+", re.I)


class CliError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CliError(2, message)


def _bounded_int(minimum: int, maximum: int):
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError("ожидается целое число") from None
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(f"ожидается число от {minimum} до {maximum}")
        return number
    return parse


def _gpu_uuid(value: str) -> str:
    if not GPU_UUID.fullmatch(value):
        raise argparse.ArgumentTypeError("укажите полный UUID GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx")
    return "GPU-" + value[4:].lower()


def _profile_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--encoder", choices=SUPPORTED, default="libx265")
    parser.add_argument("--preset", help="пресет энкодера (например, medium или p4)")
    parser.add_argument("--crf", type=_bounded_int(0, 51), help="качество CRF/CQ, без --bitrate")
    parser.add_argument("--bitrate", type=_bounded_int(0, 500), default=0,
                        help="база/потолок видеобитрейта, Мбит/с, не CBR (0 — режим качества)")


def make_parser() -> argparse.ArgumentParser:
    parser = Parser(prog="python -m vo_cli", description="Пакетная конвертация видео без GUI")
    cmds = parser.add_subparsers(dest="command", required=True)
    doctor = cmds.add_parser("doctor", help="проверить FFmpeg, ffprobe и обнаружение NVIDIA")
    doctor.add_argument("--ffmpeg-dir", metavar="DIR")
    doctor.add_argument("--encoder", choices=SUPPORTED)
    doctor.add_argument("--json", action="store_true")
    devices = cmds.add_parser("devices", help="показать карты NVIDIA без пробы NVENC")
    devices.add_argument("--json", action="store_true")
    diagnose = cmds.add_parser("diagnose", help="проверить энкодер на коротком фрагменте")
    diagnose.add_argument("--ffmpeg-dir", metavar="DIR")
    _profile_args(diagnose)
    diagnose.add_argument("--gpu", type=_gpu_uuid, metavar="GPU-UUID")
    diagnose.add_argument("--input", required=True, metavar="FILE")
    diagnose.add_argument("--output-dir", metavar="DIR", help="существующий каталог контейнерной пробы")
    diagnose.add_argument("--seconds", type=_bounded_int(1, 30), default=5)
    diagnose.add_argument("--quick", action="store_true", help="проба без записи контейнера")
    diagnose.add_argument("--json", action="store_true")
    for name, help_text in (("plan", "предпросмотр очереди без записи"),
                            ("convert", "конвертировать файл или папку с сохранением исходников")):
        sub = cmds.add_parser(name, help=help_text)
        _profile_args(sub)
        sub.add_argument("--input", required=True, metavar="FILE_OR_DIR")
        sub.add_argument("--output-dir", required=True, metavar="DIR")
        sub.add_argument("--ffmpeg-dir", metavar="DIR")
        sub.add_argument("--min-height", type=_bounded_int(0, 100_000), default=720,
                         help="минимальная высота, пиксели (0 — без фильтра)")
        sub.add_argument("--source-codec", default="", metavar="CODEC[,CODEC...]")
        sub.add_argument("--min-bitrate", type=_bounded_int(0, 1_000_000), default=0,
                         help="минимальный входной видеобитрейт, Мбит/с (0 — без фильтра)")
        sub.add_argument("--max-bitrate", type=_bounded_int(0, 1_000_000), default=0,
                         help="максимальный входной видеобитрейт, Мбит/с (0 — без фильтра)")
        if name == "plan":
            sub.add_argument("--json", action="store_true")
        else:
            sub.add_argument("--gpu", type=_gpu_uuid, action="append", default=[], metavar="GPU-UUID")
            sub.add_argument("--jobs", type=_bounded_int(1, 3), default=1)
            sub.add_argument("--jsonl", action="store_true", help="события JSONL в stdout")
            sub.add_argument("--report", metavar="FILE", help="итоговый JSON, без перезаписи")
    return parser


def _message(value) -> str:
    text = str(value or "")[:4096]
    text = MASKED.sub(lambda m: (m[1] + "[redacted]@") if m[1] else (m[2] + "=[redacted]"), text)
    return "".join(c if c.isprintable() else " " for c in text).strip()


def _human(text: str) -> bytes:
    return (text + "\n").encode("utf-8", errors="backslashreplace")


def _result(command: str, **payload) -> dict:
    return {"schema_version": SCHEMA_VERSION, "command": command, **payload}


def _emit_output(args, stream: TextIO, data: dict, text: str, rc: int = 0) -> int:
    data["exit_code"] = rc
    ok = write_once(stream, json_line(data) if args.json else _human(text))
    return rc if ok or rc else 4


def _validate_profile(args) -> None:
    if args.bitrate and args.crf is not None:
        raise CliError(2, "--crf нельзя задавать одновременно с ненулевым --bitrate")
    try:
        base = diagnostics.profile_for(args.encoder)
        args.crf = base.crf if args.crf is None else args.crf
        args.preset = encoders.normalize_preset(args.encoder,
                                                 base.preset if args.preset is None else args.preset)
        encoders.quality_args(args.encoder, args.preset, args.crf, bitrate_mbps=args.bitrate)
    except encoders.EncoderError as ex:
        raise CliError(2, str(ex)) from ex


def _input_path(path: str, *, only_file: bool = False) -> str:
    if not path or "\x00" in path or "://" in path:
        raise CliError(2, "--input должен быть локальным путём")
    path = os.path.abspath(path)
    if not os.path.isfile(path) and (only_file or not os.path.isdir(path)):
        raise CliError(2, "--input: файл не найден" if only_file else "--input: файл или каталог не найден")
    return path


def _output_path(path: str, *, existing: bool = False) -> str:
    if not path or "\x00" in path or "://" in path:
        raise CliError(2, "--output-dir должен быть локальным каталогом")
    path = os.path.abspath(path)
    if (existing or os.path.lexists(path)) and not os.path.isdir(path):
        raise CliError(2, "--output-dir: нужен существующий каталог" if existing
                       else "--output-dir: путь занят не каталогом")
    return path


def _validate_batch(args) -> None:
    _validate_profile(args)
    args.input = _input_path(args.input)
    args.output_dir = _output_path(args.output_dir)
    if os.path.isdir(args.input):
        same = os.path.normcase(os.path.realpath(args.input)) == os.path.normcase(os.path.realpath(args.output_dir))
        if not same and os.path.isdir(args.output_dir):
            try:
                same = os.path.samefile(args.input, args.output_dir)
            except OSError:
                pass  # окончательный запрет принадлежит планировщику путей
        if same:
            raise CliError(2, "входной и выходной каталоги должны различаться")
    if args.max_bitrate and args.min_bitrate > args.max_bitrate:
        raise CliError(2, "--min-bitrate не может быть больше --max-bitrate")
    if args.source_codec.strip():
        codec_ids = [value.strip().lower() for value in args.source_codec.split(",")]
        if any(not CODEC_ID.fullmatch(value) for value in codec_ids):
            raise CliError(2, "--source-codec: укажите идентификаторы кодеков через запятую")
        args.source_codec = ",".join(dict.fromkeys(codec_ids))
    else:
        args.source_codec = ""
    if args.command == "convert":
        if args.encoder != "hevc_nvenc" and (args.gpu or args.jobs != 1):
            raise CliError(2, "для CPU не указывайте --gpu; используйте --jobs 1")
        if args.encoder == "hevc_nvenc" and (len(args.gpu) != args.jobs or len(set(args.gpu)) != args.jobs):
            raise CliError(2, "число разных --gpu должно совпадать с --jobs")
        if args.report is not None:
            if not args.report or "\x00" in args.report or "://" in args.report:
                raise CliError(2, "--report: нужен локальный путь к файлу")
            args.report = os.path.abspath(args.report)


def _toolchain(args, *, verify: bool = True, runner=None, cancel=None) -> encoders.Toolchain:
    # Явный каталог не должен незаметно уступить место чужой версии в PATH.
    directory = args.ffmpeg_dir
    if directory is not None and (not directory or "\x00" in directory or "://" in directory):
        raise CliError(2, "--ffmpeg-dir должен быть локальным каталогом")
    explicit = os.path.abspath(directory) if directory is not None else None
    try:
        ownership = {"runner": runner, "cancel": cancel} if runner is not None or cancel is not None else {}
        tools = encoders.discover_toolchain(explicit_dir=explicit, **ownership)
        if explicit and os.path.normcase(tools.directory) != os.path.normcase(explicit):
            raise encoders.ToolError("не найдена работоспособная пара FFmpeg/ffprobe в --ffmpeg-dir")
        if verify:
            encoders.verify_encoder_available(tools, args.encoder, **ownership)
        return tools
    except (encoders.EncoderError, encoders.ToolError, OSError, subprocess.SubprocessError) as ex:
        raise CliError(3, _message(ex)) from ex


def _device_api():
    from vo_core import devices
    return devices


def _inventory(*, runner=None, cancel=None):
    api = _device_api()
    try:
        return api.inventory(runner=runner, cancel=cancel)
    except (api.DeviceError, subprocess.SubprocessError, OSError) as ex:
        raise CliError(3, _message(ex)) from ex


def _bind_gpu(uuid: str, *, runner=None, cancel=None):
    api = _device_api()
    try:
        ownership = {"runner": runner, "cancel": cancel} if runner is not None or cancel is not None else {}
        binding = api.bind_gpu(uuid, **ownership)
    except (api.DeviceError, subprocess.SubprocessError, OSError) as ex:
        raise CliError(3, _message(ex)) from ex
    if binding.uuid.casefold() != uuid.casefold():
        raise CliError(3, "не подтверждена идентичность выбранной карты NVIDIA")
    return binding


def _device_info(item) -> dict:
    return {"index": item.index, "uuid": item.uuid, "pci_bus_id": item.pci_bus_id,
            "name": _message(item.name), "driver_version": _message(item.driver_version),
            "memory_total_mib": item.memory_total_mib}


def _doctor(args, stdout: TextIO) -> int:
    value, cancelled = _run_with_cancel(lambda runner, cancel: _inspect_doctor(args, runner, cancel))
    if cancelled:
        return _emit_output(args, stdout, _result("doctor", cancelled=True), "Проверка остановлена.", cancelled)
    data, text, code = value
    return _emit_output(args, stdout, data, text, code)


def _inspect_doctor(args, runner, cancel):
    code = 0
    resolved = None
    available = {}
    tool_error = ""
    try:
        tools = _toolchain(args, verify=False, runner=runner, cancel=cancel)
        resolved = asdict(tools)
        names = encoders.available_encoder_names(tools.ffmpeg, runner=runner, cancel=cancel)
        available = {name: name in names for name in SUPPORTED}
        if args.encoder and not available[args.encoder]:
            raise CliError(3, f"{args.encoder} отсутствует в сборке FFmpeg")
        if not any(available.values()):
            raise CliError(3, "в сборке FFmpeg нет поддерживаемых энкодеров HEVC")
    except (CliError, encoders.ToolError, OSError, subprocess.SubprocessError) as ex:
        code = ex.code if isinstance(ex, CliError) else 3
        tool_error = _message(ex)
    try:
        inventory = [_device_info(item) for item in _inventory(runner=runner, cancel=cancel)]
        nvidia = {"available": bool(inventory), "devices": inventory}
    except CliError as ex:
        nvidia = {"available": False, "devices": [], "error": str(ex)}
    if args.encoder == "hevc_nvenc" and not nvidia["available"]:
        code = 3
    data = _result("doctor", tools=resolved, encoders=available, nvidia=nvidia,
                   error=tool_error or None)
    lines = ([f"{key}: {_message(value)}" for key, value in resolved.items()] if resolved else [])
    lines.extend(f"{name}: {'есть в сборке' if included else 'нет в сборке'}"
                 for name, included in available.items())
    lines.append(f"NVIDIA: обнаружено {len(nvidia['devices'])}; NVENC не проверялся")
    if tool_error or nvidia.get("error"):
        lines.extend(filter(None, (tool_error, nvidia.get("error"))))
    return data, "\n".join(lines), code


def _devices(args, stdout: TextIO) -> int:
    def inspect(runner, cancel):
        return [_device_info(item) for item in _inventory(runner=runner, cancel=cancel)]

    try:
        devices, stopped = _run_with_cancel(inspect)
    except CliError as ex:
        return _emit_output(args, stdout, _result("devices", devices=[], error=str(ex)), str(ex), ex.code)
    if stopped:
        return _emit_output(args, stdout, _result("devices", devices=[], cancelled=True),
                            "Проверка остановлена.", stopped)
    lines = [f"{gpu['index']}: {gpu['name']} {gpu['uuid']} ({gpu['pci_bus_id']})" for gpu in devices]
    return _emit_output(args, stdout, _result("devices", devices=devices),
                        "\n".join(lines) if lines else "Карты NVIDIA не обнаружены.")


def _run_with_cancel(action):
    """Координатор коротких проб/сканирования; handler не трогает Event."""
    cancel, done = threading.Event(), threading.Event()
    outcome = {}

    def run():
        runner = None
        try:
            runner = process.ProcessRunner("cli-probe")
            outcome["value"] = action(runner, cancel)
        except Exception as ex:
            outcome["error"] = ex
        finally:
            try:
                if runner is not None:
                    runner.close()
            except Exception as ex:
                outcome.setdefault("error", ex)
            finally:
                done.set()

    with SignalLatch() as signals:
        thread = threading.Thread(target=run, name="vo-cli-probe")
        thread.start()
        while not done.wait(timeout=0.02):
            if signals.signum is not None:
                cancel.set()
        thread.join()
        if signals.signum is not None:
            return None, 128 + signals.signum
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value"), 0


def _effective_bitrate(args, info) -> int:
    if not args.bitrate:
        return 0
    if info is None or not info.ok:
        raise CliError(4, "не удалось получить метаданные для расчёта битрейта пробы")
    rate, _reason = encoders.choose_bitrate_for_source(
        args.bitrate, info.height, info.video_bitrate_bps, info.video_codec or "", args.encoder)
    return rate


def _profile(args, *, quick: bool, duration: int, bitrate: int, seek: float | None = None):
    profile = diagnostics.profile_for(args.encoder, duration=duration,
                                      sink="null" if quick else "container")
    return replace(profile, preset=args.preset, crf=args.crf, bitrate_mbps=bitrate, input_seek=seek)


def _probe_result(result, binding) -> tuple[bool, str]:
    detail = _message(result.detail)
    if not result.ok:
        return False, detail or _message(result.status)
    if result.frames <= 0:
        return False, "проба не подтвердила закодированные кадры"
    if binding is not None and (getattr(result, "device_uuid", "") or "").casefold() != binding.uuid.casefold():
        return False, "проба не подтвердила UUID энкодера"
    return True, detail


def _diagnose(args, stdout: TextIO) -> int:
    _validate_profile(args)
    args.input = _input_path(args.input, only_file=True)
    if (args.encoder == "hevc_nvenc") != bool(args.gpu):
        raise CliError(2, "--gpu обязателен для hevc_nvenc и неприменим для CPU")
    if args.quick and args.output_dir is not None:
        raise CliError(2, "--output-dir не используется вместе с --quick")
    if not args.quick:
        if args.output_dir is None:
            raise CliError(2, "для контейнерной пробы нужен --output-dir или укажите --quick")
        args.output_dir = _output_path(args.output_dir, existing=True)
        blocked = storage.check_destination_policy(
            os.path.join(args.output_dir, ".vo-probe.mkv"), output_dir=args.output_dir)
        if blocked:
            raise CliError(4, _message(blocked))

    def run(runner, cancel):
        tools = _toolchain(args, runner=runner, cancel=cancel)
        if cancel.is_set():
            return None
        binding = _bind_gpu(args.gpu, runner=runner, cancel=cancel) if args.gpu else None
        if cancel.is_set():
            return None
        info = (probe.probe_file(args.input, runner=runner, cancel=cancel, ffprobe_path=tools.ffprobe)
                if args.bitrate else None)
        rate = _effective_bitrate(args, info)
        profile = _profile(args, quick=args.quick, duration=args.seconds, bitrate=rate)
        result = diagnostics.run_probe(tools, args.encoder, args.input, profile=profile, runner=runner,
                                     cancel=cancel, output_dir=None if args.quick else args.output_dir,
                                     gpu_binding=binding, verify_container=not args.quick,
                                       timeout=30.0 if args.quick else 120.0)
        return result, rate, tools, binding

    value, rc = _run_with_cancel(run)
    if rc:
        return _emit_output(args, stdout, _result("diagnose", status="cancelled", ok=False), "Проба отменена.", rc)
    result, rate, tools, binding = value
    ok, detail = _probe_result(result, binding)
    data = _result("diagnose", ok=ok, status="ok" if ok else ("error" if result.ok else result.status),
                   encoder=args.encoder, gpu_uuid=(getattr(result, "device_uuid", None) or None),
                   requested_gpu_uuid=binding.uuid if binding else None,
                   driver_version=_message(binding.device.driver_version) if binding else None,
                   ffmpeg_version=_message(tools.ffmpeg_version), bitrate_mbps=rate,
                   sink="null" if args.quick else "container", frames=result.frames,
                   elapsed=_safe_value(result.elapsed), fps=_safe_value(result.fps), detail=detail)
    return _emit_output(args, stdout, data, detail or ("Проба пройдена." if ok else "Проба не пройдена."),
                        0 if ok else 4)


def _plan(args, stdout: TextIO) -> int:
    _validate_batch(args)
    def run(runner, cancel):
        tools = _toolchain(args, runner=runner, cancel=cancel)
        # Оба объявленных HEVC-энкодера используют общий суффикс.
        prep = probe.prepare_queue(args.input, "_hevc", output_dir=args.output_dir,
                                   height_filter=args.min_height, codec_filter=args.source_codec,
                                   min_bitrate=args.min_bitrate, max_bitrate=args.max_bitrate,
                                   runner=runner, cancel=cancel, ffprobe_path=tools.ffprobe)
        if prep.config_error:
            raise CliError(2, _message(prep.config_error))
        return probe.build_preview(args.input, prep.plans, tuple(prep.infos.values()),
                                   skip_reasons=prep.skip_reasons, target_bitrate_mbps=args.bitrate,
                                   cancel=cancel, encoder=args.encoder)

    preview, rc = _run_with_cancel(run)
    if rc:
        return _emit_output(args, stdout, _result("plan", status="cancelled"), "Планирование отменено.", rc)
    rc = 4 if preview.conflicts or preview.failed or preview.blocked or not preview.disk_ok else 0
    return _emit_output(args, stdout, _result("plan", **asdict(preview)), preview.as_text(), rc)


def _load_worker():
    from vo_core.batch import conversion_worker
    return conversion_worker


def _gpu_preflight(args, tools, bindings, cancel):
    def run(prep):
        # Не брать первый случайный файл: тяжёлый вход лучше проверяет профили NVENC.
        def score(item):
            info = prep.infos.get(item.source)
            if info is None:
                return 0
            return (info.width or 0) * (info.height or 0)

        selected = max(prep.selected_plans, key=score, default=None)
        if selected is None or cancel.is_set():
            return
        info = prep.infos.get(selected.source)
        rate = _effective_bitrate(args, info)
        seek = 60.0 if info is not None and (info.duration or 0) >= 125 else None
        profile = _profile(args, quick=True, duration=5, bitrate=rate, seek=seek)
        runner = process.ProcessRunner("cli-gpu-preflight")
        try:
            for binding in bindings:
                if cancel.is_set():
                    return
                result = diagnostics.run_probe(tools, args.encoder, selected.source, profile=profile,
                                               runner=runner, cancel=cancel, gpu_binding=binding)
                if cancel.is_set():
                    return
                ok, detail = _probe_result(result, binding)
                if not ok:
                    raise CliError(4, f"проба {binding.uuid} не пройдена: {detail}")
        finally:
            runner.close()
    return run


def _safe_value(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value if value is None or isinstance(value, (str, int, bool)) else None


def _event_record(event, encoder: str) -> dict | None:
    payload = event.payload
    kind = payload.get("kind")
    public = {"started": "started", "file_start": "file_started",
              "file_finished": "file_finished", "metrics": "progress"}.get(kind)
    if not public:
        return None
    item = _result("convert", event=public, job_id=event.job_id, seq=event.seq,
                   phase=event.phase, encoder=encoder)
    if public != "started":
        item["role"] = "output" if payload.get("file") else "source"
        if public == "file_finished" and "result" in payload:
            item["status"] = _safe_value(payload["result"])
        for field in ("source", "file", "gpu_uuid", "role", "status", "actual_path", "frames",
                      "total_frames", "fps", "eta", "size_bytes"):
            if field in payload:
                item[field] = _safe_value(payload[field])
        for field in ("reason", "message"):
            if field in payload:
                item[field] = _message(payload[field])
    return item


def _save_report(path: str, summary: dict) -> str:
    try:
        result = storage.publish_report_no_replace(path, json_line(summary), output_dir=os.path.dirname(path))
    except (storage.StorageError, OSError, ValueError) as ex:
        return _message(ex) or "не удалось записать отчёт"
    return "" if result.ok else (_message(result.reason) or "не удалось записать отчёт")


def _summary_status(summary: dict, terminal_error: str, cancelled: bool) -> str:
    if cancelled:
        return "cancelled"
    if terminal_error or summary["failed"] or summary["conflict"] or summary["cancelled"]:
        return "error"
    return "ok"


def _convert(args, stdout: TextIO, stderr: BestEffortStderr) -> int:
    _validate_batch(args)
    run_batch = _load_worker()
    spec = jobs.JobSpec(folder=args.input, encoder=args.encoder, preset=args.preset, crf=args.crf,
                        height_filter=args.min_height, bitrate=args.bitrate, codec_filter=args.source_codec,
                        min_bitrate=args.min_bitrate, max_bitrate=args.max_bitrate, cleanup_source=False,
                        output_dir=args.output_dir)
    controller = jobs.JobController("cli")
    gate = storage.PublishGate()
    output = OutputWriter(stdout) if args.jsonl else None
    if output is not None and output.error:
        # Отсутствие sink не должно скрывать уже сделанное; до старта ещё ничего не записано.
        output.close()
        raise CliError(4, output.error)
    last_progress: dict[tuple, float] = {}
    last_seq = 0
    terminal = None
    counts: dict[str, int] = {}
    terminal_error = ""
    returned = None
    setup_error = None
    summary_message = ""
    cancel_requested = False
    accepted_signal = None

    def work(context):
        nonlocal returned, setup_error
        bindings = []
        runner = process.ProcessRunner("cli-batch")
        try:
            try:
                if context.cancelled:
                    return
                tools = _toolchain(args, runner=runner, cancel=context.cancel)
                for uuid in args.gpu:
                    if context.cancelled:
                        return
                    bindings.append(_bind_gpu(uuid, runner=runner, cancel=context.cancel))
            except CliError as ex:
                if context.cancelled:
                    return
                setup_error = ex
                raise
            if context.cancelled:
                return
            bindings = tuple(bindings)
            preflight = _gpu_preflight(args, tools, bindings, context.cancel) if bindings else None
            returned = run_batch(context, runner, tools=tools, gate=gate, bindings=bindings,
                                 preflight=preflight)
        finally:
            runner.close()

    with SignalLatch() as signals:
        def stop_if_needed():
            nonlocal cancel_requested, accepted_signal
            if not cancel_requested and (signals.signum is not None or (output is not None and output.error)):
                cancel_requested = True
                gate.request_cancel()
                if controller.request_cancel():
                    accepted_signal = signals.signum
            elif cancel_requested and controller.active and signals.signum is not None:
                accepted_signal = accepted_signal or signals.signum

        def consume():
            nonlocal last_seq, terminal, terminal_error, summary_message
            for event in controller.poll():
                if event.job_id != job_id:
                    continue
                payload = event.payload
                kind = payload.get("kind")
                if kind == "terminal":
                    terminal = event.phase
                    terminal_error = _message(payload.get("error"))
                elif kind == "summary":
                    summary_message = _message(payload.get("message"))
                    for key in COUNT_KEYS:
                        count = payload.get(key)
                        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                            counts[key] = count
                else:
                    record = _event_record(event, args.encoder)
                    if record is None:
                        if kind == "warning" and not args.jsonl:
                            stderr.write(_human(_message(payload.get("message"))))
                        continue
                    progress = kind == "metrics"
                    key = (record.get("source") or record.get("file"), record.get("gpu_uuid"))
                    if progress:
                        if event.at - last_progress.get(key, -math.inf) < 0.25:
                            continue
                        last_progress[key] = event.at
                    elif kind == "file_finished":
                        last_progress.pop(key, None)
                    last_seq += 1
                    record["seq"] = last_seq  # Порядок потока, в том числе при нескольких работниках.
                    if args.jsonl:
                        output.enqueue(json_line(record), optional=progress, on_wait=stop_if_needed)
                    else:
                        label = _message(record.get("file") or record.get("source"))
                        gpu = _message(record.get("gpu_uuid"))
                        if kind == "started":
                            text = f"Пакет {job_id} запущен ({args.encoder})."
                        elif progress:
                            text = f"{label}: кадров {record.get('frames', '?')}, FPS {record.get('fps') or '—'}"
                        else:
                            status = _message(record.get("status")) or ("начало" if kind == "file_start" else "завершён")
                            text = f"{label}{' [' + gpu + ']' if gpu else ''}: {status}"
                        stderr.write(_human(text))
                    stop_if_needed()

        job_id = None
        try:
            job_id = controller.start(spec, work)
            while True:
                if output is not None:
                    output.pump()
                stop_if_needed()
                consume()
                if controller.wait(0.02):
                    # Terminal в очереди публикуется до флага завершения.
                    controller.join()
                    consume()
                    break
            if returned is not None:
                result_counts = returned.counts()
                for name in COUNT_KEYS:
                    counts.setdefault(name, result_counts[name])
            complete_counts = {name: counts.get(name, 0) for name in COUNT_KEYS}
            if terminal is None or (terminal == jobs.PHASE_DONE and len(counts) != len(COUNT_KEYS)):
                terminal_error = terminal_error or "работник не передал полный итог"
            if terminal == jobs.PHASE_ERROR:
                terminal_error = terminal_error or "ошибка пакетного работника"
            # Перед публикацией отчёта учитываем уже обнаруженный сбой доставки.
            if output is not None:
                output.finish()
            delivery_error = (output.error or "") if output is not None else ""
            cancelled = accepted_signal is not None or terminal == jobs.PHASE_CANCELLED
            code = (128 + accepted_signal if accepted_signal is not None else
                    setup_error.code if setup_error is not None and not cancelled else 0)
            state = _summary_status(complete_counts, terminal_error, cancelled)
            if not code and (state != "ok" or delivery_error):
                code = 4
            summary = _result("convert", event="summary", job_id=job_id, seq=last_seq + 1,
                              status="error" if delivery_error and state == "ok" else state,
                              encoder=args.encoder, exit_code=code, **complete_counts)
            if terminal_error or delivery_error:
                summary["error"] = terminal_error or delivery_error
            if state != "ok" and summary_message:
                summary["detail"] = summary_message
            # Отчёт не зависит от получения последней строки stdout; сбой её
            # доставки после сохранения отражается в коде команды, а не переписывает отчёт.
            if args.report:
                err = _save_report(args.report, summary)
                if err:
                    summary["report_error"] = err
                    if not code:
                        code = summary["exit_code"] = 4
                        summary["status"] = "error"
            body = json_line(summary) if args.jsonl else _human(
                "Итог: сконвертировано {converted}; пропущено {skipped}; конфликтов {conflict}; "
                "ошибок {failed}; отменено {cancelled}.".format(**summary)
                + (f" {summary['error']}" if summary.get("error") else "")
                + (f" Отчёт: {summary['report_error']}" if summary.get("report_error") else ""))
            if output is None:
                stderr.write(body)
                return code
            delivered = output.enqueue(body) and output.finish()
            if not delivered:
                stderr.write(_human(output.error or "не удалось доставить JSONL"))
            return code if code or delivered else 4
        finally:
            if job_id is not None and not controller.wait(0):
                gate.request_cancel()
                controller.request_cancel()
                controller.join()
            if output is not None:
                output.close()


def main(argv: list[str] | None = None, *, stdout: TextIO | None = None,
         stderr: TextIO | None = None) -> int:
    out = sys.stdout if stdout is None else stdout
    sink = BestEffortStderr(sys.stderr if stderr is None else stderr)
    entry_spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    standalone = getattr(entry_spec, "name", None) == "vo_cli.__main__"
    try:
        if not standalone:
            return _main(argv, out, sink)

        # Управляем Loguru только внутри процесса `python -m vo_cli`,
        # не при импорте модуля и не при встраиваемом вызове main().
        from loguru import logger
        logger.remove()
        log_sink = logger.add(lambda message: sink.write(_human(str(message).rstrip("\n"))),
                              level="INFO", colorize=False, backtrace=False, diagnose=False)
        try:
            return _main(argv, out, sink)
        finally:
            logger.remove(log_sink)
    finally:
        sink.close()


def _main(argv: list[str] | None, stdout: TextIO, stderr: BestEffortStderr) -> int:
    try:
        args = make_parser().parse_args(argv)
    except CliError as ex:
        stderr.write(_human(f"Ошибка аргументов: {_message(ex)}"))
        return ex.code
    try:
        if args.command == "convert":
            return _convert(args, stdout, stderr)
        return {"doctor": _doctor, "devices": _devices, "diagnose": _diagnose,
                "plan": _plan}[args.command](args, stdout)
    except CliError as ex:
        text = _message(ex)
        stderr.write(_human(text))
        if getattr(args, "json", False):
            write_once(stdout, json_line(_result(args.command, status="error", error=text, exit_code=ex.code)))
        return ex.code
    except (OSError, subprocess.SubprocessError) as ex:
        stderr.write(_human(f"Ошибка операции: {_message(ex)}"))
        return 4
    except KeyboardInterrupt:
        return 130
