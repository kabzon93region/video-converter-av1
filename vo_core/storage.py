"""Назначение выходных файлов и безопасная публикация результата.

Модуль без Tkinter и без побочных эффектов при импорте. Здесь сосредоточены:

* единый расчёт выходного пути (очередь, кодирование и отчёт используют его);
* распознавание конфликтов: существующий результат, совпадение с исходником,
  жёсткая ссылка, коллизия двух файлов пакета;
* уникальный рабочий файл (scratch) на томе назначения;
* публикация переименованием **без замены** существующего файла.

Политика намеренно fail-closed: неподтверждённые ФС и пути блокируются.
Windows оставляет действующую Win32-политику; Linux публикует только scratch,
созданный через закреплённый каталог назначения.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
import threading
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Iterable

from vo_core import storage_linux

StorageError = storage_linux.StorageError

# Типы томов Windows (GetDriveTypeW): публикация разрешена только там, где
# семантика переименования без замены подтверждена локальной ФС.
DRIVE_UNKNOWN = 0
DRIVE_NO_ROOT_DIR = 1
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
DRIVE_CDROM = 5
DRIVE_RAMDISK = 6

# Дисковая политика (§2.3): оценка размера, запас контейнера и резерв тома.
MIB = 1024 * 1024
DEFAULT_RESERVE_BYTES = 512 * MIB
DISK_CHECK_INTERVAL_SECONDS = 5.0
ESTIMATE_CONTAINER_OVERHEAD = 0.10
ESTIMATE_MARGIN_BYTES = 256 * MIB
FAT32_MAX_FILE_BYTES = 4 * 1024 ** 3 - 1

# Статусы итоговой сводки (enum-подобные строки для отчёта).
STATUS_CONVERTED = "converted"
STATUS_SKIPPED = "skipped"
STATUS_CONFLICT = "conflict"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# Суффиксы, которые программа добавляет к имени результата.
KNOWN_SUFFIXES = ("_av1", "_hevc", "_x264")

# Шаблон собственного рабочего файла: .vo-<12 hex>.<расширение>
SCRATCH_RE = re.compile(r"^\.vo-(?:[0-9a-f]{12}|diag-[0-9a-f]{10})\.[A-Za-z0-9]{1,8}$")

SUFFIX_RE = re.compile(r"^_[a-z0-9]{1,12}$")


class PlanStatus(str, Enum):
    """Статус планирования одного выходного файла."""

    READY = "ready"                  # можно кодировать и публиковать
    ALREADY_TARGET = "already_target"  # файл уже имеет целевой суффикс — пропуск
    CONFLICT = "conflict"            # результат уже существует/путь занят
    BLOCKED = "blocked"              # назначение не прошло политику публикации
    INVALID = "invalid"              # путь или суффикс недопустимы


@dataclass(frozen=True)
class OutputPlan:
    """Решение по одному исходнику. Не меняет файловую систему."""

    source: str
    final: str | None
    status: PlanStatus
    reason: str = ""
    suffix: str = ""
    matched_suffix: str = ""

    @property
    def ready(self) -> bool:
        return self.status is PlanStatus.READY


@dataclass(frozen=True)
class PublishResult:
    """Результат публикации. ``ok=False`` означает: финальный файл не создан."""

    ok: bool
    final: str | None
    reason: str = ""
    blocked: bool = False

    @property
    def conflict(self) -> bool:
        return not self.ok and not self.blocked


@dataclass(frozen=True)
class EncodeResult:
    """Результат кодирования одного файла: путь, размер и причина, не только bool."""

    ok: bool
    actual_path: str | None = None
    size_bytes: int = 0
    reason: str = ""
    scratch_path: str | None = None
    published: bool = False
    published_path: str | None = None
    status: str = STATUS_FAILED
    block_volume: bool = False


def _norm(path: str) -> str:
    """Нормализованный абсолютный путь для сравнений путей Windows."""
    return os.path.normcase(os.path.abspath(os.path.normpath(path)))


def is_unc_path(path: str) -> bool:
    """True для UNC-пути (\\\\server\\share\\...)."""
    return os.path.abspath(path).startswith("\\\\")


def split_drive(path: str) -> str:
    """Возвращает том/UNC-корень пути в нижнем регистре."""
    return os.path.splitdrive(os.path.abspath(path))[0].lower()


def get_drive_type(path: str) -> int | None:
    """Тип тома Windows для пути (GetDriveTypeW) или None, если определить нельзя."""
    if os.name != "nt":
        return None
    try:
        root = os.path.splitdrive(os.path.abspath(path))[0]
        if not root:
            return None
        if not root.endswith("\\"):
            root += "\\"
        return int(ctypes.windll.kernel32.GetDriveTypeW(root))
    except Exception:
        return None


FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def is_reparse_point(path: str) -> bool:
    """True для символической ссылки, junction или иной reparse point.

    Fail-closed: если атрибуты прочитать не удалось (кроме «файла нет»),
    путь считается небезопасным.
    """
    try:
        stat = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return bool(getattr(stat, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def find_reparse_ancestor(path: str) -> str | None:
    """Ищет reparse point среди существующих каталогов-предков пути."""
    current = os.path.abspath(path)
    while True:
        if is_reparse_point(current):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def normalize_extended_path(path: str) -> str:
    """Убирает префикс расширенного пути Windows для проверки политики."""
    text = os.path.abspath(path)
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[len("\\\\?\\UNC\\"):]
    if len(text) >= 7 and text.startswith("\\\\?\\") and text[4].isalpha() and text[5] == ":":
        return text[4:]
    return text


def resolve_destination(final: str) -> str:
    """Разрешает симлинки/junction в пути назначения (родительский каталог)."""
    final = os.path.abspath(final)
    parent = os.path.realpath(os.path.dirname(final))
    return os.path.join(parent, os.path.basename(final))


def check_destination_policy(
    final: str, drive_type_getter: Callable[[str], int | None] | None = None,
    *, output_dir: str | None = None,
) -> str | None:
    """Проверяет, доказана ли семантика публикации без замены для назначения.

    Возвращает None, если публиковать можно, иначе — причину блокировки.
    Fail-closed: сетевые (SMB/mapped), UNC и reparse-пути (симлинки/junction,
    в том числе ведущие на UNC), неизвестные и оптические тома блокируются:
    их переименование может быть не атомарным и может заменять существующий
    файл.
    """
    if sys.platform.startswith("linux"):
        try:
            storage_linux.inspect_directory(os.path.dirname(os.path.abspath(final)),
                                            output_dir=output_dir)
        except (StorageError, OSError, ValueError) as ex:
            return str(ex)
        return None
    if os.name != "nt":
        return "семантика переименования без замены не подтверждена"
    final = normalize_extended_path(final)
    if is_unc_path(final):
        return "UNC/SMB: семантика переименования без замены не подтверждена"
    reparse = find_reparse_ancestor(os.path.dirname(final))
    if reparse:
        return (
            f"каталог назначения проходит через reparse point ({reparse}): "
            "семантика переименования без замены не подтверждена"
        )
    resolved = resolve_destination(final)
    if is_unc_path(resolved):
        return (
            "назначение разрешается в UNC/SMB-путь (reparse/subst/alias): "
            "семантика переименования без замены не подтверждена"
        )
    getter = drive_type_getter or get_drive_type
    kind = getter(resolved)
    if kind is None:
        return "не удалось определить тип тома назначения"
    if kind == DRIVE_REMOTE:
        return "сетевой том (SMB/сетевой диск): семантика переименования без замены не подтверждена"
    if kind in (DRIVE_UNKNOWN, DRIVE_NO_ROOT_DIR):
        return "тип тома назначения неизвестен или том недоступен"
    if kind == DRIVE_CDROM:
        return "оптический том доступен только для чтения"
    if kind not in (DRIVE_FIXED, DRIVE_REMOVABLE, DRIVE_RAMDISK):
        return f"неподдерживаемый тип тома назначения ({kind})"
    return None


def same_volume(left: str, right: str) -> bool:
    if sys.platform.startswith("linux"):
        try:
            a = storage_linux.inspect_directory(os.path.dirname(os.path.abspath(left)))
            b = storage_linux.inspect_directory(os.path.dirname(os.path.abspath(right)))
        except (StorageError, OSError, ValueError):
            return False
        return (a.device, a.mount_id) == (b.device, b.mount_id)
    return split_drive(left) == split_drive(right)


def destination_pool(directory: str, *, output_dir: str | None = None) -> str | None:
    """Ключ общего бюджета назначения; неизвестный пул никогда не угадывается."""
    if sys.platform.startswith("linux"):
        try:
            return storage_linux.inspect_directory(directory, output_dir=output_dir).pool_id
        except (StorageError, OSError, ValueError):
            return None
    return split_drive(directory) or None


def open_linux_destination(final: str, *, output_dir: str | None = None,
                           create: bool = False) -> storage_linux.LinuxDestination:
    """Закрепляет родителя назначения. mkdir и scratch разрешены только при create=True."""
    return storage_linux.LinuxDestination(final, output_dir=output_dir, create=create)


def is_scratch_directory(name: str) -> bool:
    """Фильтр обхода Linux scratch. Не служит разрешением на удаление."""
    return storage_linux.is_scratch_directory(name)


def is_same_file(left: str, right: str) -> bool:
    """Сравнивает файлы по идентичности (inode/file id), а не по строке пути."""
    try:
        return os.path.samefile(left, right)
    except (OSError, ValueError):
        return _norm(left) == _norm(right)


def is_inside(path: str, root: str) -> bool:
    """True, если путь находится внутри каталога root (без учёта регистра)."""
    normalized_path = _norm(path)
    normalized_root = _norm(root).rstrip("\\/")
    return normalized_path == normalized_root or normalized_path.startswith(
        normalized_root + os.sep
    )


def strip_known_suffix(base: str) -> tuple[str, str]:
    """Убирает известный суффикс результата без учёта регистра Windows."""
    lowered = base.lower()
    for suffix in KNOWN_SUFFIXES:
        if lowered.endswith(suffix):
            return base[: -len(suffix)], base[-len(suffix):]
    return base, ""


def plan_output(
    source: str, suffix: str, drive_type_getter: Callable[[str], int | None] | None = None,
    *, source_root: str | None = None, output_dir: str | None = None,
) -> OutputPlan:
    """Вычисляет путь результата для одного исходника.

    Ничего не создаёт и не удаляет. Существующий результат любого размера
    считается конфликтом: его нельзя ни перезаписать, ни удалить. Назначение,
    не прошедшее политику публикации (UNC/SMB/reparse/неизвестный том),
    помечается ``blocked`` ещё до запуска FFmpeg.
    """
    source = os.path.abspath(source)
    if not SUFFIX_RE.match(suffix or ""):
        return OutputPlan(source, None, PlanStatus.INVALID, f"недопустимый суффикс {suffix!r}")
    if not os.path.isfile(source):
        return OutputPlan(source, None, PlanStatus.INVALID, "исходный файл не найден")
    base, ext = os.path.splitext(source)
    if not ext:
        return OutputPlan(source, None, PlanStatus.INVALID, "у исходника нет расширения")
    cleaned, matched = strip_known_suffix(base)
    final = cleaned + suffix + ext
    if output_dir is not None:
        root = os.path.abspath(source_root) if source_root is not None else os.path.dirname(source)
        output_dir = os.path.abspath(output_dir)
        if is_same_file(root, output_dir):
            return OutputPlan(source, None, PlanStatus.INVALID, "корни входа и вывода совпадают")
        if not is_inside(source, root):
            return OutputPlan(source, None, PlanStatus.INVALID, "исходник вне корня входа")
        if is_inside(source, output_dir):
            return OutputPlan(source, None, PlanStatus.INVALID, "исходник внутри дерева вывода")
        rel_parent = os.path.relpath(os.path.dirname(source), root)
        final = os.path.normpath(os.path.join(output_dir, rel_parent, os.path.basename(final)))
        if not is_inside(final, output_dir):
            return OutputPlan(source, None, PlanStatus.INVALID, "результат вне корня вывода")
    if _norm(final) == _norm(source):
        if matched.lower() == suffix.lower():
            return OutputPlan(
                source, final, PlanStatus.ALREADY_TARGET,
                "файл уже имеет целевой суффикс", suffix, matched,
            )
        return OutputPlan(
            source, final, PlanStatus.CONFLICT,
            "итоговый путь совпадает с исходным файлом", suffix, matched,
        )
    linux = sys.platform.startswith("linux")
    if linux:
        policy_error = check_destination_policy(final, drive_type_getter, output_dir=output_dir)
        if policy_error:
            return OutputPlan(source, final, PlanStatus.BLOCKED, policy_error, suffix, matched)
    if os.path.lexists(final):
        if os.path.isfile(final) and is_same_file(source, final):
            return OutputPlan(
                source, final, PlanStatus.CONFLICT,
                "итоговый путь является жёсткой ссылкой на исходник", suffix, matched,
            )
        return OutputPlan(
            source, final, PlanStatus.CONFLICT,
            "результат уже существует и не будет заменён", suffix, matched,
        )
    if not linux:
        policy_error = check_destination_policy(final, drive_type_getter)
        if policy_error:
            return OutputPlan(source, final, PlanStatus.BLOCKED, policy_error, suffix, matched)
    return OutputPlan(source, final, PlanStatus.READY, "", suffix, matched)


def plan_outputs(
    sources: Iterable[str], suffix: str, drive_type_getter: Callable[[str], int | None] | None = None,
    *, cancel=None, source_root: str | None = None, output_dir: str | None = None,
) -> list[OutputPlan]:
    """Планирует пакет: дополнительно ловит коллизии путей внутри пакета.

    Результат одного файла не должен совпадать ни с результатом другого файла
    пакета, ни с любым исходником пакета — иначе возможна потеря/путаница.
    При отмене возвращается частичный список; вызывающий обязан проверить токен
    и не использовать его как готовую очередь.
    """
    plans: list[OutputPlan] = []
    for source in sources:
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            return plans
        plans.append(plan_output(source, suffix, drive_type_getter,
                                 source_root=source_root, output_dir=output_dir))
    sources_norm = {_norm(plan.source) for plan in plans}
    finals: dict[str, int] = {}
    result: list[OutputPlan] = []
    for index, plan in enumerate(plans):
        if plan.final is None:
            result.append(plan)
            continue
        final_norm = _norm(plan.final)
        own_norm = _norm(plan.source)
        if final_norm in sources_norm and final_norm != own_norm:
            result.append(
                OutputPlan(
                    plan.source, plan.final, PlanStatus.CONFLICT,
                    "итоговый путь совпадает с другим исходником пакета",
                    plan.suffix, plan.matched_suffix,
                )
            )
            continue
        if plan.status is not PlanStatus.READY:
            result.append(plan)
            continue
        if final_norm in finals:
            result.append(
                OutputPlan(
                    plan.source, plan.final, PlanStatus.CONFLICT,
                    f"итоговый путь уже назначен файлу №{finals[final_norm]}",
                    plan.suffix, plan.matched_suffix,
                )
            )
            continue
        finals[final_norm] = index + 1
        result.append(plan)
    return result


def scratch_path(final: str) -> str:
    """Уникальный рабочий путь в каталоге назначения с тем же расширением.

    Имя короче финального и не совпадает с пользовательскими файлами. Файл
    создаётся только самим FFmpeg; функция лишь возвращает путь.
    """
    final = os.path.abspath(final)
    directory = os.path.dirname(final)
    extension = os.path.splitext(final)[1]
    for _ in range(8):
        candidate = os.path.join(directory, f".vo-{uuid.uuid4().hex[:12]}{extension}")
        if not os.path.lexists(candidate):
            return candidate
    raise RuntimeError(f"не удалось подобрать уникальное имя scratch в {directory}")


def is_own_scratch(path: str) -> bool:
    """True, если имя похоже на собственный рабочий файл этой программы."""
    return bool(SCRATCH_RE.match(os.path.basename(path)))


def find_scratch_leftovers(directory: str) -> list[str]:
    """Список собственных рабочих файлов в каталоге. Ничего не удаляет.

    Нужен для честного отчёта о остатках после аварии/конфликта публикации;
    активный scratch другого задания вызывающий передаёт и не трогает.
    """
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    leftovers = []
    for name in names:
        if not is_own_scratch(name):
            continue
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            leftovers.append(path)
    return sorted(leftovers)


def discard_scratch(work: str) -> bool:
    """Удаляет только собственный scratch; чужие файлы не трогает."""
    if sys.platform.startswith("linux") or not is_own_scratch(work):
        # На Linux имя само по себе не подтверждает владение.
        return False
    try:
        os.remove(work)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def publish_no_replace(
    work: str,
    final: str,
    drive_type_getter: Callable[[str], int | None] | None = None,
    before_rename: Callable[[], None] | None = None,
    *, owned_scratch: storage_linux.LinuxScratch | None = None,
) -> PublishResult:
    """Публикует непустой результат без замены в пределах одного локального тома.

    Windows сохраняет действующую политику. Linux принимает только ``owned_scratch``,
    закреплённый вызовом ``seal()`` после записи и перед валидацией медиаданных.
    ``before_rename`` — точка синхронизации в тестах, не часть рабочего сценария.
    """
    work = os.path.abspath(work)
    final = os.path.abspath(final)
    if sys.platform.startswith("linux"):
        if (not isinstance(owned_scratch, storage_linux.LinuxScratch)
                or work != owned_scratch.path or final != owned_scratch.destination.final):
            return PublishResult(False, final, "нужен собственный Linux scratch", blocked=True)
        try:
            owned_scratch.publish(before_rename)
        except FileExistsError:
            return PublishResult(False, final, "назначение уже существует и не будет заменено")
        except (StorageError, OSError, ValueError) as ex:
            return PublishResult(False, final, f"ошибка публикации Linux: {ex}", blocked=True)
        return PublishResult(True, final)
    if not os.path.isfile(work):
        return PublishResult(False, final, "рабочий файл результата отсутствует", blocked=True)
    try:
        size = os.path.getsize(work)
    except OSError as ex:
        return PublishResult(False, final, f"не удалось прочитать размер scratch: {ex}", blocked=True)
    if size <= 0:
        return PublishResult(False, final, "рабочий файл результата пуст", blocked=True)
    policy_error = check_destination_policy(final, drive_type_getter)
    if policy_error:
        return PublishResult(False, final, policy_error, blocked=True)
    if not same_volume(work, final):
        return PublishResult(
            False, final, "рабочий файл и назначение на разных томах", blocked=True
        )
    if os.path.lexists(final):
        return PublishResult(False, final, "назначение уже существует и не будет заменено")
    if before_rename is not None:  # Тестовая точка: оба процесса прошли precheck
        try:
            before_rename()
        except Exception as ex:
            return PublishResult(False, final, f"тестовая точка перед rename: {ex}", blocked=True)
    try:
        # На Windows os.rename не заменяет существующий файл (MoveFileEx без
        # REPLACE_EXISTING) и атомарно публикует готовый результат.
        os.rename(work, final)
    except FileExistsError:
        return PublishResult(False, final, "назначение уже существует и не будет заменено")
    except OSError as ex:
        return PublishResult(False, final, f"ошибка переименования: {ex}", blocked=True)
    return PublishResult(True, final)


def publish_report_no_replace(final: str, data: bytes | str, *,
                              output_dir: str | None = None) -> PublishResult:
    """Записывает отчёт Linux в UTF-8 и публикует его без замены чужого файла."""
    final = os.path.abspath(final)
    try:
        # Вызывается только при фактической записи отчёта, никогда из plan.
        with open_linux_destination(final, output_dir=output_dir, create=True) as destination:
            with destination.create_scratch() as scratch:
                scratch.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
                scratch.seal()
                return publish_no_replace(scratch.path, final, owned_scratch=scratch)
    except (StorageError, OSError, ValueError) as ex:
        return PublishResult(False, final, f"не удалось записать отчёт: {ex}", blocked=True)


def file_identity(path: str) -> tuple[int, int, int, int] | None:
    """Идентичность файла: том, inode, размер, mtime (нс) — для проверок V02/V03."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (getattr(stat, "st_dev", 0), getattr(stat, "st_ino", 0), stat.st_size, stat.st_mtime_ns)


# --- Дисковая политика (V03) -------------------------------------------------


@dataclass(frozen=True)
class OutputEstimate:
    """Оценка размера результата. ``known=False`` — размер неизвестен."""

    known: bool
    bytes_estimate: int | None = None
    reason: str = ""


@dataclass(frozen=True)
class SpaceVerdict:
    ok: bool
    reason: str = ""
    free_bytes: int | None = None
    required_bytes: int = 0
    estimate_bytes: int | None = None
    max_file_bytes: int | None = None


@dataclass(frozen=True)
class DiskCheck:
    ok: bool
    reason: str = ""
    free_bytes: int | None = None
    required_bytes: int = 0
    growth_warning: str = ""


def free_space_bytes(path: str) -> int | None:
    """Свободное место на томе, где лежит путь/каталог; None — определить нельзя."""
    if sys.platform.startswith("linux"):
        # Для предпросмотра каталог назначения может ещё не существовать.
        # Существующий обычный файл проверяем по его родителю.
        target = os.path.dirname(os.path.abspath(path)) if os.path.isfile(path) else path
        try:
            return storage_linux.free_bytes_for_directory(target)
        except (StorageError, OSError, ValueError):
            return None
    target = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
    try:
        return int(shutil.disk_usage(target).free)
    except OSError:
        return None


def get_filesystem_name(path: str) -> str | None:
    """Имя файловой системы тома (NTFS/FAT32/ext4/...) или None."""
    if sys.platform.startswith("linux"):
        target = os.path.dirname(os.path.abspath(path)) if os.path.isfile(path) else path
        try:
            return storage_linux.inspect_directory(target).filesystem
        except (StorageError, OSError, ValueError):
            return None
    if os.name != "nt":
        return None
    try:
        root = os.path.splitdrive(os.path.abspath(path))[0]
        if not root:
            return None
        if not root.endswith("\\"):
            root += "\\"
        name_buffer = ctypes.create_unicode_buffer(64)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root), None, 0, None, None, None, name_buffer, 64
        )
        if not ok:
            return None
        return name_buffer.value or None
    except Exception:
        return None


def max_file_size_for_path(
    path: str, filesystem_getter: Callable[[str], str | None] | None = None
) -> int | None:
    """Максимальный размер файла ФС: FAT32 — 4 ГиБ−1, иначе None (не ограничиваем)."""
    getter = filesystem_getter or get_filesystem_name
    name = (getter(path) or "").upper()
    if name == "FAT32":
        return FAT32_MAX_FILE_BYTES
    return None


def estimate_output_bytes(
    video_bitrate_bps: int | None,
    audio_bitrates_bps: Iterable[int] | None,
    duration_s: float | None,
    *,
    audio_streams: int = 0,
    overhead: float = ESTIMATE_CONTAINER_OVERHEAD,
    margin_bytes: int = ESTIMATE_MARGIN_BYTES,
) -> OutputEstimate:
    """Оценивает размер результата по битрейтам и длительности.

    Неизвестный видеобитрейт/длительность или битрейт части аудиодорожек —
    ``known=False``: вызывающий обязан требовать резерв и следить за ростом, а
    не считать оценку точной.
    """
    if not video_bitrate_bps:
        return OutputEstimate(False, None, "неизвестен видеобитрейт")
    if not duration_s or duration_s <= 0:
        return OutputEstimate(False, None, "неизвестна длительность")
    audios = [int(value) for value in (audio_bitrates_bps or ()) if value]
    if audio_streams > len(audios):
        return OutputEstimate(False, None, "неизвестен битрейт части аудиодорожек")
    total_bps = int(video_bitrate_bps) + sum(audios)
    base_bytes = total_bps * float(duration_s) / 8.0
    estimate = int(base_bytes * (1.0 + overhead)) + int(margin_bytes)
    return OutputEstimate(True, estimate, "")


def preflight_space(
    dest_dir: str,
    estimate: OutputEstimate,
    *,
    reserve_bytes: int = DEFAULT_RESERVE_BYTES,
    free_bytes: int | None = None,
    free_bytes_getter: Callable[[str], int | None] | None = None,
    max_file_bytes: int | None = None,
    filesystem_getter: Callable[[str], str | None] | None = None,
) -> SpaceVerdict:
    """Проверяет место до запуска кодирования и лимит ФС (FAT32 4 ГиБ)."""
    if max_file_bytes is None:
        max_file_bytes = max_file_size_for_path(dest_dir, filesystem_getter)
    if estimate.known and max_file_bytes and estimate.bytes_estimate > max_file_bytes:
        return SpaceVerdict(
            False,
            f"оценка результата {estimate.bytes_estimate} байт превышает лимит файловой системы "
            f"({max_file_bytes} байт, FAT32)",
            estimate_bytes=estimate.bytes_estimate,
            max_file_bytes=max_file_bytes,
        )
    if free_bytes is None:
        free_bytes = (free_bytes_getter or free_space_bytes)(dest_dir)
    if free_bytes is None:
        return SpaceVerdict(False, "не удалось определить свободное место на томе назначения")
    required = (estimate.bytes_estimate + reserve_bytes) if estimate.known else reserve_bytes
    if free_bytes < required:
        kind = "оценка + резерв" if estimate.known else "только резерв (размер неизвестен)"
        return SpaceVerdict(
            False,
            f"свободно {free_bytes} байт, требуется {required} байт ({kind}); "
            f"запас {reserve_bytes} байт",
            free_bytes, required, estimate.bytes_estimate, max_file_bytes,
        )
    return SpaceVerdict(True, "", free_bytes, required, estimate.bytes_estimate, max_file_bytes)


class DiskMonitor:
    """Периодический контроль свободного места и роста результата во время кодирования."""

    def __init__(
        self,
        estimate: OutputEstimate,
        *,
        reserve_bytes: int = DEFAULT_RESERVE_BYTES,
        free_bytes_getter: Callable[[str], int | None] | None = None,
        growth_warn_factor: float = 2.0,
        max_file_bytes: int | None = None,
        filesystem_getter: Callable[[str], str | None] | None = None,
    ):
        self.estimate = estimate
        self.reserve_bytes = reserve_bytes
        self._free = free_bytes_getter or free_space_bytes
        self.growth_warn_factor = growth_warn_factor
        self.max_file_bytes = max_file_bytes
        self._filesystem = filesystem_getter

    def check(self, dest_dir: str, scratch_path: str | None = None) -> DiskCheck:
        if not os.path.isdir(dest_dir):
            return DiskCheck(False, "каталог назначения недоступен (том отключён?)")
        scratch_size = None
        if scratch_path:
            try:
                scratch_size = os.path.getsize(scratch_path)
            except OSError:
                scratch_size = 0
            limit = self.max_file_bytes
            if limit is None:
                limit = max_file_size_for_path(dest_dir, self._filesystem)
            if limit is not None and scratch_size > limit:
                return DiskCheck(
                    False,
                    f"результат превысил лимит файловой системы ({scratch_size} > {limit} байт, FAT32)",
                    required_bytes=self.reserve_bytes,
                )
        free = self._free(dest_dir)
        if free is None:
            return DiskCheck(False, "не удалось определить свободное место во время кодирования")
        if self.estimate.known:
            # Уже записанные в рабочий файл байты уменьшают остаток оценки.
            # Иначе в конце кодирования монитор требует полный размер результата
            # ещё раз и останавливает файл за мегабайт до финиша.
            written = scratch_size or 0
            remaining = max(0, self.estimate.bytes_estimate - written)
            required = remaining + self.reserve_bytes
            kind = f"остаток оценки {remaining} + резерв {self.reserve_bytes}"
        else:
            required = self.reserve_bytes
            kind = f"резерв {self.reserve_bytes} (размер неизвестен)"
        if free < required:
            return DiskCheck(
                False,
                f"недостаточно свободного места: свободно {free} байт, требуется "
                f"{required} байт ({kind})",
                free, required,
            )
        warning = ""
        if scratch_path and self.estimate.known:
            size = scratch_size if scratch_size is not None else 0
            if size > self.estimate.bytes_estimate * self.growth_warn_factor:
                warning = (
                    f"результат вырос до {size} байт при оценке {self.estimate.bytes_estimate} байт "
                    "(VBR); свободное место контролируется"
                )
        return DiskCheck(True, "", free, required, warning)


def normalize_returncode(rc: int | None) -> int | None:
    """Приводит беззнаковый код Windows к знаковому (-28 вместо 4294967268)."""
    if rc is not None and rc >= 0x80000000:
        return rc - 0x100000000
    return rc


class PublishGate:
    """Сериализует отмену и право публикации у одного владельца задания.

    Семантика:
    * отмена до выдачи права → публикация не выполняется;
    * право уже выдано → отмена его не отзывает, файл может быть опубликован;
    * после ``release`` новый цикл начинается с чистого состояния отмены нельзя —
      отмена задания постоянна до создания нового gate.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._cancel_requested = False
        self._publish_granted = False
        self._cancelled_before_grant = False

    def request_cancel(self) -> bool:
        """Запрашивает отмену. True — публикация ещё не разрешена и будет запрещена."""
        with self._lock:
            self._cancel_requested = True
            if not self._publish_granted:
                self._cancelled_before_grant = True
                return True
            return False

    def acquire_publish(self) -> bool:
        """Пытается получить право на публикацию. False — отмена опередила."""
        with self._lock:
            if self._cancel_requested:
                return False
            self._publish_granted = True
            return True

    def release(self) -> None:
        with self._lock:
            self._publish_granted = False

    @property
    def cancelled_before_grant(self) -> bool:
        with self._lock:
            return self._cancelled_before_grant

    @property
    def cancel_requested(self) -> bool:
        with self._lock:
            return self._cancel_requested


@dataclass
class JobSummary:
    """Честный итог задания по статусам и байтам (без приписок экономии)."""

    converted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    source_bytes: int = 0
    result_bytes: int = 0
    larger_results: int = 0
    deleted_sources: list[str] = field(default_factory=list)
    deleted_bytes: int = 0
    delete_failures: list[str] = field(default_factory=list)

    @property
    def savings(self) -> int:
        return self.source_bytes - self.result_bytes

    def record(self, source: str, source_bytes: int, outcome: EncodeResult) -> None:
        if outcome.ok:
            self.converted.append(outcome.actual_path or source)  # В отчёт идёт фактический путь
            self.source_bytes += int(source_bytes)
            self.result_bytes += int(outcome.size_bytes)
            if outcome.size_bytes > source_bytes:
                self.larger_results += 1
        elif outcome.status == STATUS_CANCELLED:
            self.cancelled.append(source)
        elif outcome.status == STATUS_CONFLICT:
            self.conflicts.append(source)
        elif outcome.status == STATUS_SKIPPED:
            self.skipped.append(source)
        else:
            self.failed.append(source)

    def record_deleted(self, source: str, bytes_freed: int) -> None:
        self.deleted_sources.append(source)
        self.deleted_bytes += max(0, int(bytes_freed))

    def record_delete_failure(self, source: str, reason: str) -> None:
        self.delete_failures.append(f"{source}: {reason}")

    def counts(self) -> dict[str, int]:
        return {
            STATUS_CONVERTED: len(self.converted),
            STATUS_SKIPPED: len(self.skipped),
            STATUS_CONFLICT: len(self.conflicts),
            STATUS_FAILED: len(self.failed),
            STATUS_CANCELLED: len(self.cancelled),
        }

    def summary_line(self) -> str:
        counts = self.counts()
        line = (
            "Итог: сконвертировано {converted}, пропущено {skipped}, конфликтов {conflict}, "
            "ошибок {failed}, отменено {cancelled}".format(**counts)
        )
        if self.deleted_sources:
            line += f", удалено исходников {len(self.deleted_sources)}"
        if self.delete_failures:
            line += f", не удалено {len(self.delete_failures)}"
        return line
