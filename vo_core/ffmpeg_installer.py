"""Безопасная установка/обновление FFmpeg в тот же каталог, откуда он берётся.

Скачивается release-архив gyan.dev, проверяется SHA-256, извлекаются
ffmpeg.exe/ffprobe.exe/ffplay.exe и DLL, проверяются версии, затем каталог bin
подменяется атомарно. Корень установки (например, C:\\ffmpeg) не удаляется
целиком: соседние файлы/каталоги пользователя сохраняются. PATH и TEMP не
меняются.

Модуль не импортирует Tkinter и не запускает сеть при импорте.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

FFMPEG_RELEASE_ZIP = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
FFMPEG_RELEASE_SHA256 = FFMPEG_RELEASE_ZIP + ".sha256"
FFMPEG_RELEASE_VERSION = FFMPEG_RELEASE_ZIP + ".ver"
DOWNLOAD_TIMEOUT = 60.0
VERSION_TIMEOUT = 30.0
MAX_ARCHIVE_BYTES = 300 * 1024 * 1024
MAX_EXE_BYTES = 180 * 1024 * 1024
USER_AGENT = "VideoOrganizer-FFmpeg-Installer/1"

ProgressCallback = Callable[[str, str, Optional[int], Optional[int]], None]
CancelCallback = Callable[[], bool]
VersionRunner = Callable[[str], str]


class InstallError(RuntimeError):
    """Установка не удалась; старый FFmpeg, если был, не тронут."""


class InstallCancelled(InstallError):
    """Пользователь отменил установку."""


@dataclass(frozen=True)
class InstallResult:
    version: str
    install_dir: str
    ffmpeg_path: str
    ffprobe_path: str
    downloaded_bytes: int = 0
    updated: bool = True


def default_install_root() -> Path:
    """Корень установки по умолчанию: C:\\ffmpeg (системный диск)."""
    drive = os.environ.get("SystemDrive") or "C:"
    return Path(drive + "\\") / "ffmpeg"


def active_install_root(ffmpeg_path: str | os.PathLike[str] | None) -> Path:
    """Корень (папка с bin) по фактическому пути используемого ffmpeg."""
    if ffmpeg_path:
        path = Path(ffmpeg_path)
        if path.parent.name.lower() == "bin":
            return path.parent.parent
        return path.parent
    return default_install_root()


def tool_paths(root: Path | str | None = None) -> tuple[Path, Path]:
    base = Path(root) if root is not None else default_install_root()
    return base / "bin" / "ffmpeg.exe", base / "bin" / "ffprobe.exe"


def installed_paths(root: Path | str | None = None) -> tuple[Path, Path] | None:
    ffmpeg, ffprobe = tool_paths(root)
    if ffmpeg.is_file() and ffprobe.is_file():
        return ffmpeg, ffprobe
    return None



def _emit(progress: ProgressCallback | None, stage: str, message: str = "",
          done: int | None = None, total: int | None = None) -> None:
    if progress is not None:
        progress(stage, message, done, total)


def _check_cancel(cancel: CancelCallback | None) -> None:
    if cancel is not None and cancel():
        raise InstallCancelled("установка отменена")


def _open(url: str, timeout: float):
    request = Request(url, headers={"User-Agent": USER_AGENT})
    response = urlopen(request, timeout=timeout)
    final = str(getattr(response, "geturl", lambda: url)())
    if not final.lower().startswith("https://"):
        response.close()
        raise InstallError(f"небезопасный адрес после перенаправления: {final}")
    return response


def _read_small(url: str, *, limit: int = 1024, timeout: float = DOWNLOAD_TIMEOUT) -> bytes:
    try:
        with _open(url, timeout) as response:
            data = response.read(limit + 1)
    except (HTTPError, URLError, OSError, ValueError) as ex:
        raise InstallError(f"не удалось получить {url}: {ex}") from ex
    if len(data) > limit:
        raise InstallError(f"ответ {url} неожиданно большой")
    return data


def fetch_latest_version(*, timeout: float = DOWNLOAD_TIMEOUT) -> str:
    raw = _read_small(FFMPEG_RELEASE_VERSION, limit=128, timeout=timeout)
    version = raw.decode("utf-8", "replace").strip()
    if not version or len(version) > 64 or any(ch.isspace() for ch in version):
        raise InstallError(f"не удалось разобрать версию FFmpeg: {version!r}")
    return version


def _parse_sha256(raw: bytes) -> str:
    text = raw.decode("ascii", "replace").strip()
    digest = text.split()[0] if text else ""
    if len(digest) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in digest):
        raise InstallError("сервер вернул некорректную контрольную сумму FFmpeg")
    return digest.lower()


def fetch_expected_sha256(*, timeout: float = DOWNLOAD_TIMEOUT) -> str:
    return _parse_sha256(_read_small(FFMPEG_RELEASE_SHA256, limit=256, timeout=timeout))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download(url: str, dest: Path, *, timeout: float = DOWNLOAD_TIMEOUT,
              progress: ProgressCallback | None = None,
              cancel: CancelCallback | None = None) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _open(url, timeout) as response, dest.open("wb") as out:
            total_header = response.headers.get("Content-Length")
            try:
                total = int(total_header) if total_header else None
            except (TypeError, ValueError):
                total = None
            if total is not None and total > MAX_ARCHIVE_BYTES:
                raise InstallError(f"архив FFmpeg слишком большой: {total} байт")
            done = 0
            while True:
                _check_cancel(cancel)
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                done += len(chunk)
                if done > MAX_ARCHIVE_BYTES:
                    raise InstallError("архив FFmpeg превысил допустимый размер")
                out.write(chunk)
                _emit(progress, "download", "Скачивание FFmpeg", done, total)
    except (HTTPError, URLError, OSError, ValueError) as ex:
        raise InstallError(f"не удалось скачать FFmpeg: {ex}") from ex
    return done


def _bin_members(zf: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Все exe/dll из единственного каталога bin; без вложенных путей."""
    entries = []
    prefixes = set()
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if "/bin/" in name:
            prefixes.add(name.rsplit("/bin/", 1)[0] + "/bin/")
            entries.append((info, name))
    if len(prefixes) != 1:
        raise InstallError(f"в архиве FFmpeg неожиданная структура bin: {sorted(prefixes)}")
    prefix = next(iter(prefixes))
    if ".." in prefix.replace("\\", "/").split("/"):
        raise InstallError(f"небезопасный путь в архиве: {prefix!r}")
    members: dict[str, zipfile.ZipInfo] = {}
    for info, name in entries:
        if not name.startswith(prefix):
            continue
        rel = name[len(prefix):]
        if not rel or "/" in rel:
            continue
        lower = rel.lower()
        if (lower not in ("ffmpeg.exe", "ffprobe.exe", "ffplay.exe")
                and not lower.endswith(".dll")):
            continue
        if lower in members:
            raise InstallError(f"дубликат файла в архиве: {rel}")
        if info.file_size <= 0 or info.file_size > MAX_EXE_BYTES:
            raise InstallError(f"недопустимый размер {rel} в архиве: {info.file_size}")
        members[lower] = info
    for required in ("ffmpeg.exe", "ffprobe.exe"):
        if required not in members:
            raise InstallError(f"в архиве FFmpeg нет bin/{required}")
    return members


def _extract_tools(archive: Path, out_dir: Path, *,
                   progress: ProgressCallback | None = None,
                   cancel: CancelCallback | None = None) -> tuple[Path, Path]:
    try:
        with zipfile.ZipFile(archive) as zf:
            members = _bin_members(zf)
            out_dir.mkdir(parents=True, exist_ok=True)
            for rel, info in members.items():
                _check_cancel(cancel)
                target = out_dir / rel
                with zf.open(info) as src, target.open("wb") as dst:
                    copied = 0
                    while True:
                        _check_cancel(cancel)
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        copied += len(chunk)
                        if copied > MAX_EXE_BYTES:
                            raise InstallError(f"{rel}: превышен допустимый размер")
                        dst.write(chunk)
                _emit(progress, "extract", f"Распакован {rel}", copied, copied)
    except (zipfile.BadZipFile, OSError) as ex:
        raise InstallError(f"не удалось распаковать архив FFmpeg: {ex}") from ex
    return out_dir / "ffmpeg.exe", out_dir / "ffprobe.exe"


def _run_version(exe: Path, *, timeout: float = VERSION_TIMEOUT) -> str:
    kwargs = {}
    if sys.platform == "win32" and getattr(subprocess, "CREATE_NO_WINDOW", None) is not None:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        completed = subprocess.run(
            [str(exe), "-version"], capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace", **kwargs,
        )
    except (OSError, subprocess.SubprocessError) as ex:
        raise InstallError(f"не удалось запустить {exe.name}: {ex}") from ex
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "").strip().splitlines()[-1:]
        raise InstallError(f"{exe.name} -version rc={completed.returncode}: {' | '.join(tail)}")
    first = (completed.stdout or "").strip().splitlines()
    if not first:
        raise InstallError(f"{exe.name} -version не вернул версию")
    return first[0].strip()


def _validate_tools(ffmpeg: Path, ffprobe: Path, *, version_runner: VersionRunner | None = None) -> tuple[str, str]:
    run = version_runner or _run_version
    try:
        ffmpeg_version = run(str(ffmpeg))
        ffprobe_version = run(str(ffprobe))
    except InstallError:
        raise
    except Exception as ex:
        raise InstallError(f"проверка новых ffmpeg/ffprobe не удалась: {ex}") from ex
    if "ffmpeg version" not in ffmpeg_version.lower():
        raise InstallError(f"неожиданный ответ ffmpeg -version: {ffmpeg_version!r}")
    if "ffprobe version" not in ffprobe_version.lower():
        raise InstallError(f"неожиданный ответ ffprobe -version: {ffprobe_version!r}")
    return ffmpeg_version, ffprobe_version


def _replace_bin(new_dir: Path, target: Path, *, backup: Path) -> None:
    old_existed = target.exists()
    if old_existed:
        if backup.exists():
            shutil.rmtree(backup)
        try:
            os.replace(target, backup)
        except OSError as ex:
            raise InstallError(
                "не удалось заменить FFmpeg: каталог bin занят "
                "(закройте конвертацию/тест и другие программы, использующие FFmpeg)") from ex
    try:
        os.replace(new_dir, target)
    except OSError as ex:
        if old_existed and backup.exists() and not target.exists():
            try:
                os.replace(backup, target)
            except OSError:
                pass
        raise InstallError(f"не удалось установить FFmpeg в {target}: {ex}") from ex
    if old_existed and backup.exists():
        try:
            shutil.rmtree(backup)
        except OSError:
            pass


def install_latest(*, install_root: Path | str | None = None,
                   progress: ProgressCallback | None = None,
                   cancel: CancelCallback | None = None,
                   version_runner: VersionRunner | None = None,
                   timeout: float = DOWNLOAD_TIMEOUT) -> InstallResult:
    """Скачивает и устанавливает последний release FFmpeg в тот же корень.

    Заменяется только подкаталог ``bin``; соседние файлы корня (например,
    ``C:\\ffmpeg\\vo.exe`` и ``logs``) не удаляются. ``version_runner`` нужен
    только тестам. При любой ошибке старый bin остаётся на месте.
    """
    root = Path(install_root) if install_root is not None else default_install_root()
    target = root / "bin"
    root.mkdir(parents=True, exist_ok=True)
    staging = root / f".ffmpeg-install-{uuid.uuid4().hex[:12]}"
    archive = staging / "ffmpeg.zip"
    new_bin = staging / "bin"
    backup = root / f".ffmpeg-bin-old-{uuid.uuid4().hex[:12]}"
    downloaded = 0
    try:
        _check_cancel(cancel)
        _emit(progress, "version", "Проверка последней версии FFmpeg", 0, None)
        version = fetch_latest_version(timeout=timeout)
        _emit(progress, "latest", version, 0, None)
        expected = fetch_expected_sha256(timeout=timeout)
        _check_cancel(cancel)

        existing = installed_paths(root)
        if existing is not None:
            try:
                current = _run_version(existing[0])
                if current.lower().startswith(f"ffmpeg version {version.lower()}"):
                    _emit(progress, "done", f"FFmpeg {version} уже установлен", 0, 0)
                    return InstallResult(version, str(root), str(existing[0]),
                                         str(existing[1]), 0, updated=False)
            except InstallError:
                pass  # повреждённую установку переустанавливаем

        _emit(progress, "download", "Скачивание FFmpeg", 0, None)
        downloaded = _download(FFMPEG_RELEASE_ZIP, archive, timeout=timeout,
                               progress=progress, cancel=cancel)
        _check_cancel(cancel)

        _emit(progress, "verify", "Проверка SHA-256", downloaded, downloaded)
        actual = _sha256_file(archive)
        if actual.lower() != expected.lower():
            raise InstallError("контрольная сумма FFmpeg не совпала; архив удалён")

        _check_cancel(cancel)
        ffmpeg_new, ffprobe_new = _extract_tools(archive, new_bin,
                                                 progress=progress, cancel=cancel)
        _check_cancel(cancel)
        _emit(progress, "validate", "Проверка новых ffmpeg/ffprobe", 0, None)
        ffmpeg_line, _ = _validate_tools(ffmpeg_new, ffprobe_new, version_runner=version_runner)

        _check_cancel(cancel)
        _emit(progress, "install", "Установка FFmpeg", 0, None)
        _replace_bin(new_bin, target, backup=backup)
        _emit(progress, "done", f"FFmpeg {version} установлен", downloaded, downloaded)
        return InstallResult(
            version, str(root), str(target / "ffmpeg.exe"),
            str(target / "ffprobe.exe"), downloaded, updated=True,
        )
    except InstallCancelled:
        _emit(progress, "cancelled", "Установка отменена", downloaded, None)
        raise
    except Exception as ex:
        if isinstance(ex, InstallError):
            raise
        raise InstallError(f"установка FFmpeg не удалась: {ex}") from ex
    finally:
        # Убираем только собственный staging; target/backup не трогаем.
        try:
            if staging.exists():
                shutil.rmtree(staging)
        except OSError:
            pass


def ffmpeg_version_line(exe: Path | str) -> str:
    """Первая строка ffmpeg -version (для отображения/сравнения)."""
    return _run_version(Path(exe))
