"""Инвентаризация NVIDIA и явная, проверенная CUDA-привязка на Linux.

Индексы nvidia-smi информационные; FFmpeg получает физический UUID в маске
своего процесса и видит назначенную карту как CUDA-устройство 0.
"""

from __future__ import annotations

import csv
import ctypes
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Mapping, Sequence
from uuid import UUID

DEFAULT_TIMEOUT = 5.0
_UUID_RE = re.compile(
    r"GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII | re.I,
)
_PCI_RE = re.compile(r"(?:[0-9a-f]{4}|[0-9a-f]{8}):[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", re.I)
_QUERY = "--query-gpu=index,uuid,pci.bus_id,name,driver_version,memory.total"
_CUDA_PROBE_ARG = "--cuda-probe"
# Маска, порядок, фильтр контейнера и загрузчик библиотеки должны оставаться
# теми же между проверкой и запуском FFmpeg. Переменные вне этого набора не меняем.
_GPU_ENV_KEYS = (
    "CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER", "NVIDIA_VISIBLE_DEVICES",
    "LD_LIBRARY_PATH", "LD_PRELOAD", "LD_AUDIT",
)


class DeviceError(RuntimeError):
    """Проверка устройства невозможна; code предназначен для CLI/отчёта."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _physical_uuid(value: str) -> str:
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value):
        raise DeviceError("invalid_uuid", "нужен полный UUID NVIDIA GPU-… (не индекс/MIG)")
    return "GPU-" + value[4:].lower()


def _gpu_env_stamp(env: Mapping[str, str]) -> tuple[str | None, ...]:
    return tuple(env.get(key) for key in _GPU_ENV_KEYS)


@dataclass(frozen=True)
class GpuDevice:
    index: int
    uuid: str
    pci_bus_id: str
    name: str
    driver_version: str
    memory_total_mib: int | None


@dataclass(frozen=True)
class GpuBinding:
    """Результат bind_gpu; не создавать вручную и не переносить между процессами."""

    device: GpuDevice
    _inherited: tuple[str | None, ...] = field(repr=False)

    @property
    def uuid(self) -> str:
        return self.device.uuid

    @property
    def env(self) -> dict[str, str]:
        """Новый overlay ProcessRequest.env; исходный os.environ не изменяется."""
        if _gpu_env_stamp(os.environ) != self._inherited:
            raise DeviceError("binding_stale", "окружение CUDA изменилось; проверьте карту заново")
        return {"CUDA_VISIBLE_DEVICES": _physical_uuid(self.uuid)}


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def _checked_timeout(timeout: float) -> float:
    try:
        seconds = float(timeout)
    except (TypeError, ValueError, OverflowError) as ex:
        raise DeviceError("invalid_timeout", "таймаут GPU должен быть конечным и положительным") from ex
    if not math.isfinite(seconds) or seconds <= 0:
        raise DeviceError("invalid_timeout", "таймаут GPU должен быть конечным и положительным")
    return seconds


def _nvidia_smi() -> str | None:
    # Не загружаем произвольную программу из текущего рабочего каталога.
    cwd = os.path.normcase(os.path.realpath(os.getcwd()))
    search = [
        entry for entry in os.environ.get("PATH", "").split(os.pathsep)
        if os.path.isabs(entry) and os.path.normcase(os.path.realpath(entry)) != cwd
    ]
    if not search:
        return None
    found = shutil.which("nvidia-smi", path=os.pathsep.join(search))
    if found and os.path.isabs(found):
        found = os.path.realpath(found)
        if os.path.normcase(os.path.dirname(found)) != cwd:
            return found
    return None


def _tail(text: str) -> str:
    return " ".join(text[-500:].strip().splitlines())


def _check_cancel(cancel, kind: str) -> None:
    if cancel is not None and cancel.is_set():
        raise DeviceError(f"{kind}_cancelled", f"{kind}: проверка отменена")


def _run_command(
    args: Sequence[str], *, env: Mapping[str, str], timeout: float, kind: str,
    runner=None, cancel=None,
) -> subprocess.CompletedProcess[str]:
    _check_cancel(cancel, kind)
    if _is_linux():
        # Импорт локальный: `python -I devices.py --cuda-probe` не импортирует проект.
        from vo_core.process import ProcessRequest, ProcessRunner

        owner = runner if runner is not None else ProcessRunner("vo-gpu-discovery")
        try:
            result = owner.run(ProcessRequest(
                argv=tuple(args), env=dict(env), deadline_seconds=timeout,
                capture_stdout=True, stdout_limit_bytes=1024 * 1024,
                stderr_limit_bytes=64 * 1024, stop_grace_seconds=0.5,
            ), cancel=cancel)
        finally:
            if runner is None:
                owner.close()
        if result.cancelled:
            raise DeviceError(f"{kind}_cancelled", f"{kind}: проверка отменена")
        _check_cancel(cancel, kind)
        if result.timed_out:
            detail = result.stopped_reason or f"предел {timeout:g} с"
            raise DeviceError(f"{kind}_timeout", f"{kind}: проверка превысила предел: {detail}")
        if result.start_error:
            raise DeviceError(f"{kind}_unavailable", f"{kind}: {result.start_error}")
        if result.stopped_reason or result.rc is None:
            detail = result.stopped_reason or "нет результата процесса"
            raise DeviceError(f"{kind}_failed", f"{kind}: {detail}")
        if result.stdout_truncated or result.stderr_truncated:
            raise DeviceError(f"{kind}_invalid", f"{kind}: проверка вернула слишком большой вывод")
        return subprocess.CompletedProcess(args, result.rc, result.stdout_text, result.stderr_tail)
    try:
        return subprocess.run(
            args, env=env, timeout=timeout, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace", check=False,
        )
    except subprocess.TimeoutExpired as ex:
        raise DeviceError(f"{kind}_timeout", f"{kind}: проверка превысила {timeout:g} с") from ex
    except OSError as ex:
        raise DeviceError(f"{kind}_unavailable", f"{kind}: не удалось запустить проверку: {ex}") from ex


def _parse_inventory(text: str) -> tuple[GpuDevice, ...]:
    devices = []
    seen_uuids: set[str] = set()
    seen_indices: set[int] = set()
    try:
        for row in csv.reader(io.StringIO(text), skipinitialspace=True, strict=True):
            if not row:
                continue
            index, gpu_uuid, pci_bus_id, name, driver, memory = (part.strip() for part in row)
            index_int = int(index)
            gpu_uuid = _physical_uuid(gpu_uuid)
            if memory.casefold() in ("n/a", "[n/a]", "[not supported]"):
                memory_mib = None
            else:
                memory_mib = int(memory)
            if (index_int < 0 or not _PCI_RE.fullmatch(pci_bus_id) or not name or not driver
                    or (memory_mib is not None and memory_mib < 0)
                    or gpu_uuid in seen_uuids or index_int in seen_indices):
                raise ValueError("пустое, неоднозначное или недопустимое поле")
            devices.append(GpuDevice(index_int, gpu_uuid, pci_bus_id, name, driver, memory_mib))
            seen_uuids.add(gpu_uuid)
            seen_indices.add(index_int)
    except (ValueError, csv.Error, DeviceError) as ex:
        raise DeviceError("inventory_invalid", f"nvidia-smi вернул неверный список GPU: {ex}") from ex
    return tuple(devices)


def inventory(*, timeout: float = DEFAULT_TIMEOUT, runner=None,
              cancel=None) -> tuple[GpuDevice, ...]:
    """Устройства из nvidia-smi. Не является проверкой CUDA/NVENC для списка."""
    _check_cancel(cancel, "inventory")
    timeout = _checked_timeout(timeout)
    binary = _nvidia_smi()
    if binary is None:
        raise DeviceError("inventory_unavailable", "nvidia-smi не найден в PATH")
    result = _run_command(
        (binary, _QUERY, "--format=csv,noheader,nounits"),
        env=os.environ.copy(), timeout=timeout, kind="inventory", runner=runner, cancel=cancel,
    )
    if result.returncode:
        detail = _tail(result.stderr or result.stdout)
        raise DeviceError("inventory_failed", f"nvidia-smi rc={result.returncode}: {detail}")
    return _parse_inventory(result.stdout)


def _cuda_visible_uuids(env: Mapping[str, str], timeout: float, *,
                        runner=None, cancel=None) -> tuple[str, ...]:
    # Новый интерпретатор нужен даже для исходной маски: уже инициализированный
    # драйвер в родителе может закэшировать старый CUDA_VISIBLE_DEVICES.
    result = _run_command(
        (sys.executable, "-I", os.path.abspath(__file__), _CUDA_PROBE_ARG),
        env=env, timeout=timeout, kind="cuda", runner=runner, cancel=cancel,
    )
    if result.returncode:
        raise DeviceError("cuda_unavailable", f"CUDA driver probe: {_tail(result.stderr)}")
    try:
        parsed = json.loads(result.stdout)
        # В этом внутреннем протоколе передаём сырые UUID: отличаем MIG UUID
        # от совпадения с физическим UUID из inventory, не гадаем по индексам.
        if not isinstance(parsed, list) or len(parsed) > 1024:
            raise ValueError("нужен ограниченный JSON-массив UUID")
        uuids = tuple(str(UUID(value)) for value in parsed if isinstance(value, str))
        if len(uuids) != len(parsed) or len(set(uuids)) != len(uuids):
            raise ValueError("неоднозначные UUID в JSON")
        return uuids
    except (ValueError, TypeError) as ex:
        raise DeviceError("cuda_invalid", f"неверный ответ CUDA driver probe: {ex}") from ex


def bind_gpu(uuid: str, *, timeout: float = DEFAULT_TIMEOUT, runner=None,
             cancel=None) -> GpuBinding:
    """На Linux проверяет физический UUID до и после сужения исходной маски.

    У каждого короткого вызова nvidia-smi/libcuda свой timeout. При отсутствии
    доказательства ни CPU, ни другая карта не выбираются.
    """
    wanted = _physical_uuid(uuid)
    timeout = _checked_timeout(timeout)
    if not _is_linux():
        raise DeviceError("binding_unsupported", "явная привязка GPU поддерживается только на Linux")
    _check_cancel(cancel, "binding")
    parent_env = os.environ.copy()
    ownership = {"runner": runner, "cancel": cancel} if runner is not None or cancel is not None else {}
    device = next((item for item in inventory(timeout=timeout, **ownership) if item.uuid == wanted), None)
    if device is None:
        raise DeviceError("device_not_found", f"GPU {wanted} отсутствует в nvidia-smi")
    raw = wanted[4:]
    if raw not in _cuda_visible_uuids(parent_env, timeout, **ownership):
        raise DeviceError("device_not_visible", f"GPU {wanted} не видна при исходной маске CUDA")
    narrowed = {**parent_env, "CUDA_VISIBLE_DEVICES": wanted}
    if _cuda_visible_uuids(narrowed, timeout, **ownership) != (raw,):
        raise DeviceError("binding_mismatch", f"CUDA не подтвердила единственную карту {wanted}")
    _check_cancel(cancel, "binding")
    binding = GpuBinding(device, _gpu_env_stamp(parent_env))
    # Не выдаём уже устаревший binding, если маска успела измениться во время пробы.
    _ = binding.env
    return binding


class _CuUuid(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_ubyte * 16)]


def _driver_uuids() -> tuple[str, ...]:
    """Внутренний helper: выполняется только в отдельном интерпретаторе Linux."""
    lib = ctypes.CDLL("libcuda.so.1")
    lib.cuInit.argtypes = [ctypes.c_uint]
    lib.cuInit.restype = ctypes.c_int
    lib.cuDeviceGetCount.argtypes = [ctypes.POINTER(ctypes.c_int)]
    lib.cuDeviceGetCount.restype = ctypes.c_int
    lib.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
    lib.cuDeviceGet.restype = ctypes.c_int
    # v2 отличает MIG instance UUID от физического UUID. Fallback на старый
    # ABI не допускается: он мог бы расширить разрешённую маску с MIG до GPU.
    get_uuid = lib.cuDeviceGetUuid_v2
    get_uuid.argtypes = [ctypes.POINTER(_CuUuid), ctypes.c_int]
    get_uuid.restype = ctypes.c_int

    def check(code: int, function: str) -> None:
        if code:
            raise RuntimeError(f"{function} rc={code}")

    rc = lib.cuInit(0)
    if rc == 100:  # CUDA_ERROR_NO_DEVICE: маска может сознательно скрыть всё.
        return ()
    check(rc, "cuInit")
    count = ctypes.c_int()
    rc = lib.cuDeviceGetCount(ctypes.byref(count))
    if rc == 100:
        return ()
    check(rc, "cuDeviceGetCount")
    if not 0 <= count.value <= 1024:
        raise RuntimeError("cuDeviceGetCount: недопустимое число устройств")
    visible = []
    for ordinal in range(count.value):
        device = ctypes.c_int()
        check(lib.cuDeviceGet(ctypes.byref(device), ordinal), "cuDeviceGet")
        value = _CuUuid()
        check(get_uuid(ctypes.byref(value), device.value), "cuDeviceGetUuid_v2")
        visible.append(str(UUID(bytes=bytes(value.bytes))))
    return tuple(visible)


def _probe_main() -> int:
    try:
        sys.stdout.write(json.dumps(_driver_uuids()) + "\n")
        return 0
    except (OSError, AttributeError, RuntimeError, ValueError) as ex:
        sys.stderr.write(f"{type(ex).__name__}: {ex}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(_probe_main() if sys.argv[1:] == [_CUDA_PROBE_ARG] and _is_linux() else 2)
