"""V12: явное необратимое удаление исходника после успешной публикации.

Модуль не трогает Tk и не решает, *когда* удалять: решение принимает
conversion_worker только после проверенного publish. Здесь — только
безопасная операция над уже открытым файловым handle:

* исходник открывается до кодирования с правом DELETE и общими share-правами;
* удаление идёт через SetFileInformationByHandle, а не по пути после stat;
* hardlink/reparse/сетевой том и подмена пути отклоняются;
* при любой неоднозначности исходник остаётся, возвращается причина.

Windows-only; на других ОС SourceHandle.open поднимает CleanupError.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
from dataclasses import dataclass


class CleanupError(RuntimeError):
    """Исходник нельзя безопасно удалить."""


@dataclass(frozen=True)
class CleanupResult:
    deleted: bool
    reason: str = ""
    bytes_freed: int = 0


@dataclass(frozen=True)
class SourceIdentity:
    size: int
    mtime_ns: int
    inode: int
    nlink: int = 1

    @classmethod
    def capture(cls, path: str) -> "SourceIdentity":
        if os.name != "nt":
            raise CleanupError("удаление исходника поддержано только на Windows")
        if not os.path.isfile(path):
            raise CleanupError("исходник не является обычным файлом")
        stat = os.stat(path)
        return cls(int(stat.st_size), int(stat.st_mtime_ns),
                   int(getattr(stat, "st_ino", 0) or 0), int(stat.st_nlink))

    def matches(self, path: str) -> bool:
        stat = os.stat(path)
        return (int(stat.st_size) == self.size
                and int(stat.st_mtime_ns) == self.mtime_ns
                and int(stat.st_nlink) == 1
                and (not self.inode or int(getattr(stat, "st_ino", 0) or 0) == self.inode))


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

GENERIC_DELETE = 0x00010000
GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x00000080
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
FILE_DISPOSITION_INFO_CLASS = 4


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wt.DWORD),
        ("ftCreationTime", FILETIME),
        ("ftLastAccessTime", FILETIME),
        ("ftLastWriteTime", FILETIME),
        ("dwVolumeSerialNumber", wt.DWORD),
        ("nFileSizeHigh", wt.DWORD),
        ("nFileSizeLow", wt.DWORD),
        ("nNumberOfLinks", wt.DWORD),
        ("nFileIndexHigh", wt.DWORD),
        ("nFileIndexLow", wt.DWORD),
    ]


class FILE_DISPOSITION_INFO(ctypes.Structure):
    _fields_ = [("DeleteFile", ctypes.c_ubyte)]


_kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID,
                                  wt.DWORD, wt.DWORD, wt.HANDLE]
_kernel32.CreateFileW.restype = wt.HANDLE
_kernel32.GetFileInformationByHandle.argtypes = [wt.HANDLE,
                                                  ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
_kernel32.GetFileInformationByHandle.restype = wt.BOOL
_kernel32.GetFinalPathNameByHandleW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
_kernel32.GetFinalPathNameByHandleW.restype = wt.DWORD
_kernel32.SetFileInformationByHandle.argtypes = [wt.HANDLE, ctypes.c_int,
                                                  wt.LPVOID, wt.DWORD]
_kernel32.SetFileInformationByHandle.restype = wt.BOOL
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.CloseHandle.restype = wt.BOOL
_kernel32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
_kernel32.GetDriveTypeW.restype = wt.UINT


def _filetime_ns(value: FILETIME) -> int:
    ticks = (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
    return (ticks - 116444736000000000) * 100


def _is_local_path(path: str) -> bool:
    # realpath раскрывает junction/symlink-предков: иначе локальная буква
    # диска могла вести на UNC-шару через промежуточный junction.
    resolved = os.path.realpath(os.path.abspath(path))
    drive, _ = os.path.splitdrive(resolved)
    if not drive or drive.startswith("\\\\"):
        return False
    return _kernel32.GetDriveTypeW(drive + "\\") in (DRIVE_FIXED, DRIVE_REMOVABLE)


def _handle_path(handle) -> str:
    """Фактический путь уже открытого handle (после всех junction)."""
    size = 512
    while size < 32768:
        buffer = ctypes.create_unicode_buffer(size)
        needed = _kernel32.GetFinalPathNameByHandleW(handle, buffer, size, 0)
        if needed == 0:
            raise CleanupError(f"не удалось получить путь handle: "
                               f"{ctypes.WinError(ctypes.get_last_error())}")
        if needed < size:
            path = buffer.value
            if path.startswith("\\\\?\\"):
                path = path[4:]
            if path.startswith("\\\\"):
                raise CleanupError("handle указывает на сетевой путь")
            return path
        size = int(needed) + 1
    raise CleanupError("слишком длинный путь handle")


class SourceHandle:
    """Открытый исходник; удаление выполняется только через этот handle."""

    def __init__(self, path: str, handle, info: BY_HANDLE_FILE_INFORMATION,
                 expected: SourceIdentity | None = None):
        self.path = os.path.abspath(path)
        self._handle = handle
        self._info = info
        self._expected = expected
        self._closed = False

    @classmethod
    def open(cls, path: str, expected: SourceIdentity | None = None) -> "SourceHandle":
        absolute = os.path.abspath(path)
        if os.name != "nt":
            raise CleanupError("удаление исходника поддержано только на Windows")
        if not os.path.isfile(absolute):
            raise CleanupError("исходник не является обычным файлом")
        if not _is_local_path(absolute):
            raise CleanupError("исходник не на локальном томе")
        if expected is not None:
            try:
                if not expected.matches(absolute):
                    raise CleanupError("исходник изменился до удаления")
            except OSError as ex:
                raise CleanupError(f"исходник недоступен: {ex}") from ex
        handle = _kernel32.CreateFileW(
            absolute,
            GENERIC_DELETE | FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
        if handle in (None, INVALID_HANDLE_VALUE):
            raise CleanupError(f"не удалось открыть исходник для удаления: "
                               f"{ctypes.WinError(ctypes.get_last_error())}")
        info = BY_HANDLE_FILE_INFORMATION()
        try:
            if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise CleanupError(f"не удалось прочитать идентичность исходника: "
                                   f"{ctypes.WinError(ctypes.get_last_error())}")
            actual_path = _handle_path(handle)
            if not _is_local_path(actual_path):
                raise CleanupError("исходник после раскрытия junction не на локальном томе")
        except Exception:
            _kernel32.CloseHandle(handle)
            raise
        instance = cls(absolute, handle, info, expected)
        try:
            instance._validate_identity()
        except Exception:
            instance.close()
            raise
        return instance

    @property
    def size(self) -> int:
        return (int(self._info.nFileSizeHigh) << 32) | int(self._info.nFileSizeLow)

    @property
    def volume_serial(self) -> int:
        return int(self._info.dwVolumeSerialNumber)

    @property
    def file_index(self) -> int:
        return (int(self._info.nFileIndexHigh) << 32) | int(self._info.nFileIndexLow)

    def _validate_identity(self) -> None:
        attrs = int(self._info.dwFileAttributes)
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            raise CleanupError("исходник является reparse-путём")
        if int(self._info.nNumberOfLinks) != 1:
            raise CleanupError("исходник имеет hardlink; удаление отклонено")
        stat = os.stat(self.path)
        if int(stat.st_size) != self.size:
            raise CleanupError("размер исходника изменился до удаления")
        if stat.st_nlink != 1:
            raise CleanupError("у исходника появилась жёсткая ссылка")
        if stat.st_ino and int(stat.st_ino) != self.file_index:
            raise CleanupError("идентичность исходника не совпала")
        if _filetime_ns(self._info.ftLastWriteTime) != int(stat.st_mtime_ns):
            raise CleanupError("mtime исходника изменился до удаления")
        if self._expected is not None and not self._expected.matches(self.path):
            raise CleanupError("исходник изменился с момента планирования")

    def _validate_final(self, final_path: str, expected_size: int = 0) -> None:
        final = os.path.abspath(final_path)
        if not final or not os.path.isfile(final):
            raise CleanupError("опубликованный результат не найден")
        if not _is_local_path(final):
            raise CleanupError("опубликованный результат не на локальном томе")
        if os.path.getsize(final) <= 0:
            raise CleanupError("опубликованный результат пуст")
        if expected_size > 0 and os.path.getsize(final) != expected_size:
            raise CleanupError("размер опубликованного результата изменился")
        if os.path.normcase(final) == os.path.normcase(self.path):
            raise CleanupError("результат совпадает с исходником")
        attrs = int(getattr(os.lstat(final), "st_file_attributes", 0))
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            raise CleanupError("результат является reparse-путём")

    def _pin_final(self, final_path: str, expected_size: int = 0):
        """Держим результат открытым без share-delete, пока удаляем исходник."""
        final = os.path.abspath(final_path)
        handle = _kernel32.CreateFileW(
            final, GENERIC_READ, FILE_SHARE_READ, None, OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT, None)
        if handle in (None, INVALID_HANDLE_VALUE):
            raise CleanupError(f"не удалось открыть результат: "
                               f"{ctypes.WinError(ctypes.get_last_error())}")
        info = BY_HANDLE_FILE_INFORMATION()
        try:
            if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise CleanupError(f"не удалось прочитать результат: "
                                   f"{ctypes.WinError(ctypes.get_last_error())}")
            actual = _handle_path(handle)
            if not _is_local_path(actual):
                raise CleanupError("результат после раскрытия junction не на локальном томе")
            size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
            if size <= 0:
                raise CleanupError("опубликованный результат пуст")
            if expected_size > 0 and size != expected_size:
                raise CleanupError("размер опубликованного результата изменился")
            if int(info.dwFileAttributes) & FILE_ATTRIBUTE_REPARSE_POINT:
                raise CleanupError("результат является reparse-путём")
            return handle
        except Exception:
            _kernel32.CloseHandle(handle)
            raise

    def delete_after(self, final_path: str, expected_size: int = 0) -> CleanupResult:
        if self._closed:
            return CleanupResult(False, "handle уже закрыт")
        final_handle = None
        try:
            self._validate_final(final_path, expected_size)
            final_handle = self._pin_final(final_path, expected_size)
            self._validate_identity()
            info = FILE_DISPOSITION_INFO(1)
            if not _kernel32.SetFileInformationByHandle(
                    self._handle, FILE_DISPOSITION_INFO_CLASS,
                    ctypes.byref(info), ctypes.sizeof(info)):
                raise CleanupError(f"Windows не разрешила удаление: "
                                   f"{ctypes.WinError(ctypes.get_last_error())}")
            size = self.size
            self.close()
            if os.path.exists(self.path):
                return CleanupResult(False, "исходник остался после запроса удаления")
            return CleanupResult(True, bytes_freed=size)
        except OSError as ex:
            return CleanupResult(False, f"ошибка файловой системы: {ex}")
        except Exception as ex:
            return CleanupResult(False, str(ex))
        finally:
            if final_handle not in (None, INVALID_HANDLE_VALUE):
                _kernel32.CloseHandle(final_handle)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            _kernel32.CloseHandle(self._handle)
        except Exception:
            pass

    def __enter__(self) -> "SourceHandle":
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
