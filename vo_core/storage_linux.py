"""Linux: проверка управляемого дерева, владение scratch и renameat2 без замены."""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
import uuid
from dataclasses import dataclass
from functools import lru_cache

if sys.platform.startswith("linux"):
    import fcntl

LOCAL_FILESYSTEMS = frozenset({"ext4", "xfs", "btrfs"})
RENAME_NOREPLACE = 1
BTRFS_IOC_FS_INFO = 0x8400941F  # _IOR(0x94, 31, struct btrfs_ioctl_fs_info_args)
FS_IOC_GETFLAGS = 0x80000001 | (ctypes.sizeof(ctypes.c_long) << 16) | (ord("f") << 8)
FS_CASEFOLD_FL = 0x40000000


class StorageError(RuntimeError):
    """Назначение или временный результат не прошли проверку безопасности."""


@lru_cache(maxsize=1)
def _rename_function():
    try:
        function = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as ex:
        raise StorageError("в libc нет renameat2; публикация запрещена") from ex
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                         ctypes.c_uint]
    function.restype = ctypes.c_int
    return function


def _rename_no_replace(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
    if _rename_function()(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), RENAME_NOREPLACE):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), dst)


def _directory_flags() -> int:
    if not sys.platform.startswith("linux"):
        raise StorageError("управляемое назначение доступно только на Linux")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _fd_mount_id(fd: int) -> int:
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                try:
                    return int(line.partition(":")[2].strip())
                except ValueError:
                    break
    raise StorageError("не удалось определить mount ID каталога")


def _mount_record(mount_id: int) -> tuple[str, str, str]:
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as records:
        for line in records:
            left, _, right = line.partition(" - ")
            fields = left.split()
            tail = right.split()
            if fields and fields[0] == str(mount_id) and len(fields) >= 6 and len(tail) >= 3:
                return tail[0], fields[5], tail[2]
    raise StorageError(f"mount ID {mount_id} не найден в mountinfo")


def _not_casefold(fd: int, filesystem: str) -> None:
    # В ext4 имена могут сравниваться без учёта регистра только в отдельных
    # каталогах. XFS и Btrfs на поддерживаемой конфигурации не используют этот флаг.
    if filesystem != "ext4":
        return
    flags = bytearray(ctypes.sizeof(ctypes.c_long))
    fcntl.ioctl(fd, FS_IOC_GETFLAGS, flags, True)
    if int.from_bytes(flags[:4], sys.byteorder) & FS_CASEFOLD_FL:
        raise StorageError("каталог ext4 использует casefold; назначение не поддерживается")


def _btrfs_fsid(fd: int) -> str:
    # st_dev может меняться между subvolume даже при общем свободном месте.
    info = bytearray(1024)
    fcntl.ioctl(fd, BTRFS_IOC_FS_INFO, info, True)
    fsid = bytes(info[16:32])
    if not any(fsid):
        raise StorageError("не удалось определить FSID пула Btrfs")
    return fsid.hex()


@dataclass(frozen=True)
class Mount:
    mount_id: int
    device: int
    filesystem: str
    pool_id: str


def _mount_for_fd(fd: int) -> Mount:
    mount_id = _fd_mount_id(fd)
    filesystem, mount_options, super_options = _mount_record(mount_id)
    if filesystem not in LOCAL_FILESYSTEMS:
        raise StorageError(f"ФС {filesystem!r} не поддерживается для публикации Linux")
    if "ro" in mount_options.split(",") or "ro" in super_options.split(","):
        raise StorageError("файловая система назначения доступна только для чтения")
    device = os.fstat(fd).st_dev
    pool = _btrfs_fsid(fd) if filesystem == "btrfs" else f"{os.major(device)}:{os.minor(device)}"
    return Mount(mount_id, device, filesystem, f"{filesystem}:{pool}")


def _check_stable(fd: int, *, managed: bool = False) -> None:
    info = os.fstat(fd)
    uid = os.geteuid()
    mode = info.st_mode
    # /tmp root:root 1777 допустим только как предок: sticky bit защищает
    # принадлежащего пользователю потомка от перемещения другим UID.
    sticky_system = info.st_uid == 0 and bool(mode & stat.S_ISVTX)
    if info.st_uid not in (0, uid) or (mode & 0o022 and (managed or not sticky_system)):
        raise StorageError("путь назначения проходит через каталог, изменяемый другим пользователем")
    if managed and (info.st_uid != uid or mode & 0o300 != 0o300):
        raise StorageError("каталог назначения должен принадлежать текущему UID и быть доступен для записи")


def _normalized_root(directory: str, output_dir: str | None) -> str:
    root = os.path.abspath(output_dir) if output_dir is not None else directory
    if os.path.commonpath((root, directory)) != root:
        raise StorageError("каталог назначения находится вне заданного корня вывода")
    return root


def _walk(directory: str, output_dir: str | None, *, create: bool,
          allow_missing: bool) -> tuple[int, Mount]:
    """Возвращает fd каталога либо существующего предка. Закрытие — у вызывающего."""
    directory = os.path.abspath(directory)
    root = _normalized_root(directory, output_dir)
    root_depth = len([part for part in root.split(os.sep) if part])
    parts = [part for part in directory.split(os.sep) if part]
    flags = _directory_flags()
    _rename_function()
    fd = os.open(os.sep, flags)
    anchor_id: int | None = None
    try:
        _check_stable(fd)
        if root_depth == 0:
            anchor_id = _mount_for_fd(fd).mount_id
            _check_stable(fd, managed=True)
        for depth, name in enumerate(parts, 1):
            try:
                child = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                mount = _mount_for_fd(fd)
                _not_casefold(fd, mount.filesystem)
                _check_stable(fd, managed=True)
                if anchor_id is not None and anchor_id != mount.mount_id:
                    raise StorageError("вложенный mount/bind в корне вывода запрещён")
                if not create:
                    if allow_missing:
                        return os.dup(fd), mount
                    raise
                if anchor_id is None:
                    anchor_id = mount.mount_id
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass  # другая задача создала его; всё равно проверяем через O_NOFOLLOW
                child = os.open(name, flags, dir_fd=fd)
            except OSError as ex:
                if ex.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise StorageError(f"ссылка или не каталог в пути назначения: {name}") from ex
                raise
            os.close(fd)
            fd = child
            _check_stable(fd, managed=depth >= root_depth)
            if depth >= root_depth or anchor_id is not None:
                current_id = _fd_mount_id(fd)
                if anchor_id is None:
                    anchor_id = current_id
                elif anchor_id != current_id:
                    raise StorageError("вложенный mount/bind в корне вывода запрещён")
                # Проверяем каждый каталог внутри дерева, чтобы планировщик
                # не сопоставлял два алиаса имени как независимые пути.
                _not_casefold(fd, _mount_record(current_id)[0])
        mount = _mount_for_fd(fd)
        _check_stable(fd, managed=True)
        _not_casefold(fd, mount.filesystem)
        if anchor_id is not None and mount.mount_id != anchor_id:
            raise StorageError("mount каталога назначения изменился")
        return os.dup(fd), mount
    finally:
        os.close(fd)


def inspect_directory(directory: str, *, output_dir: str | None = None) -> Mount:
    """Только чтение: вернуть mount/пул существующего каталога или его предка."""
    fd, mount = _walk(directory, output_dir, create=False, allow_missing=True)
    os.close(fd)
    return mount


def free_bytes_for_directory(directory: str) -> int:
    fd, _ = _walk(directory, None, create=False, allow_missing=True)
    try:
        info = os.fstatvfs(fd)
        return max(info.f_bavail, 0) * info.f_frsize
    finally:
        os.close(fd)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _version(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (*_identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class LinuxDestination:
    """Владеет fd родителя результата. Сначала закрывать дочерние scratch."""

    def __init__(self, final: str, *, output_dir: str | None = None,
                 create: bool = False) -> None:
        self.final = os.path.abspath(final)
        self.directory, self._name = os.path.split(self.final)
        if not self._name:
            raise StorageError("не задано имя результата")
        self._root = output_dir
        self._fd, self._mount = _walk(self.directory, output_dir, create=create, allow_missing=False)
        self._create = create

    def __enter__(self) -> LinuxDestination:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    @property
    def pool_id(self) -> str:
        return self._mount.pool_id

    def _verify(self) -> int:
        if self._fd is None:
            raise StorageError("каталог назначения уже закрыт")
        check, mount = _walk(self.directory, self._root, create=False, allow_missing=False)
        try:
            if mount != self._mount or _identity(os.fstat(check)) != _identity(os.fstat(self._fd)):
                raise StorageError("каталог назначения или его mount изменился")
        finally:
            os.close(check)
        return self._fd

    def free_bytes(self) -> int:
        info = os.fstatvfs(self._verify())
        return max(info.f_bavail, 0) * info.f_frsize

    def create_scratch(self) -> LinuxScratch:
        if not self._create:
            raise StorageError("рабочий файл разрешено создать только в режиме записи")
        return LinuxScratch(self)


class LinuxScratch:
    """Эксклюзивная приватная директория, содержащая ровно один рабочий файл."""

    def __init__(self, destination: LinuxDestination) -> None:
        self.destination = destination
        parent = destination._verify()
        self._file_fd: int | None = None
        self._sealed: tuple[int, int, int, int, int] | None = None
        self._writer_identity: tuple[int, int] | None = None
        self._published = False
        self.cleanup_error = ""
        # Размер имени и формат совпадают со scan-exclusion существующего
        # .vo-префикса там, где перечисляются именно файлы; каталог должен
        # исключить потребитель очереди. Имя FFmpeg ещё не существует (-n).
        for _ in range(8):
            self._directory_name = f".vo-{uuid.uuid4().hex[:12]}"
            try:
                os.mkdir(self._directory_name, 0o700, dir_fd=parent)
                break
            except FileExistsError:
                continue
        else:
            raise StorageError("не удалось зарезервировать приватный scratch")
        self._directory_fd: int | None = os.open(self._directory_name, _directory_flags(), dir_fd=parent)
        self._name = "result" + os.path.splitext(destination.final)[1]
        self.path = os.path.join(destination.directory, self._directory_name, self._name)
        try:
            self._verify()
        except (StorageError, OSError):
            self.close()
            raise

    def __enter__(self) -> LinuxScratch:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _verify(self) -> tuple[int, int]:
        parent = self.destination._verify()
        private = self._directory_fd
        if private is None:
            raise StorageError("scratch уже закрыт")
        info = os.fstat(private)
        current = os.stat(self._directory_name, dir_fd=parent, follow_symlinks=False)
        if (_identity(info) != _identity(current) or not stat.S_ISDIR(current.st_mode)
                or current.st_uid != os.geteuid() or stat.S_IMODE(current.st_mode) != 0o700
                or _fd_mount_id(private) != self.destination._mount.mount_id):
            raise StorageError("приватный каталог scratch изменился")
        return parent, private

    def _own_file(self, private: int) -> os.stat_result:
        info = os.stat(self._name, dir_fd=private, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o022):
            raise StorageError("scratch не является собственным обычным файлом")
        return info

    def seal(self) -> int:
        """После завершения писателя: закрепить не пустой файл перед ffprobe."""
        _, private = self._verify()
        info = self._own_file(private)
        self._remember_writer(info)
        if not info.st_size:
            raise StorageError("рабочий файл результата пуст")
        if self._sealed is not None:
            if _version(info) != self._sealed:
                raise StorageError("рабочий файл изменился после проверки")
            return info.st_size
        pinned = self._pin_writer(private, info)
        if _version(os.fstat(pinned)) != _version(info):
            raise StorageError("рабочий файл изменился перед проверкой")
        self._sealed = _version(info)
        return info.st_size

    def _remember_writer(self, info: os.stat_result) -> None:
        identity = _identity(info)
        if self._writer_identity is not None and self._writer_identity != identity:
            raise StorageError("inode рабочего файла изменился во время записи")
        self._writer_identity = identity

    def _pin_writer(self, private: int, info: os.stat_result) -> int:
        if self._file_fd is None:
            fd = os.open(self._name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=private)
            if _identity(os.fstat(fd)) != _identity(info):
                os.close(fd)
                raise StorageError("inode рабочего файла изменился при открытии")
            self._file_fd = fd
        return self._file_fd

    def observe_writer(self) -> int:
        """Зафиксировать появившийся в закрытом каталоге файл FFmpeg для уборки при отмене."""
        _, private = self._verify()
        try:
            info = self._own_file(private)
        except FileNotFoundError:
            return 0
        self._remember_writer(info)
        self._pin_writer(private, info)
        return info.st_size

    def writer_target(self) -> tuple[str, tuple[int, ...]]:
        """Путь FFmpeg привязан к дескриптору каталога, а не к перемещаемым предкам."""
        _, private = self._verify()
        return f"/proc/self/fd/{private}/{self._name}", (private,)

    def reader_target(self) -> tuple[str, tuple[int, ...]]:
        """Валидация читает тот же inode, который будет публиковаться."""
        self.seal()
        fd = self._file_fd
        assert fd is not None
        return f"/proc/self/fd/{fd}", (fd,)

    def write_bytes(self, data: bytes) -> None:
        """Эксклюзивный writer для отчётов; FFmpeg сам создаёт свой файл."""
        _, private = self._verify()
        fd = os.open(self._name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=private)
        with os.fdopen(fd, "wb") as stream:
            self._remember_writer(os.fstat(stream.fileno()))
            self._file_fd = os.dup(stream.fileno())
            stream.write(data)

    def publish(self, before_rename=None) -> None:
        """Публикует только запечатанный результат; EEXIST отдаёт вызывающему."""
        if self._sealed is None or self._file_fd is None or self._published:
            raise StorageError("scratch не закреплён для публикации")
        self._verify()
        if before_rename is not None:
            before_rename()
        parent, private = self._verify()
        if (_version(self._own_file(private)) != self._sealed
                or _version(os.fstat(self._file_fd)) != self._sealed):
            raise StorageError("рабочий файл изменился после проверки")
        _rename_no_replace(private, self._name, parent, self.destination._name)
        self._published = True

    def close(self) -> None:
        if self._directory_fd is None:
            return
        try:
            parent, private = self._verify()
            if not self._published:
                try:
                    info = self._own_file(private)
                except FileNotFoundError:
                    pass
                else:
                    if self._writer_identity is None or _identity(info) != self._writer_identity:
                        raise StorageError("владение inode scratch не подтверждено; оставлен для ручной проверки")
                    os.unlink(self._name, dir_fd=private)
            os.rmdir(self._directory_name, dir_fd=parent)
        except (StorageError, OSError) as ex:
            self.cleanup_error = str(ex)
        finally:
            if self._file_fd is not None:
                os.close(self._file_fd)
                self._file_fd = None
            os.close(self._directory_fd)
            self._directory_fd = None


def is_scratch_directory(name: str) -> bool:
    """Исключение из сканирования (по имени нельзя подтверждать владение)."""
    return (len(name) == 16 and name.startswith(".vo-")
            and all(char in "0123456789abcdef" for char in name[4:]))
