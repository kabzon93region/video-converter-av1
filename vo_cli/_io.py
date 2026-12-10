"""Неблокирующий вывод CLI и передача POSIX-сигналов координатору."""

from __future__ import annotations

import errno
import io
import json
import os
import queue
import signal
import stat
import threading
import time
from collections import deque
from typing import Callable, TextIO


class SignalLatch:
    """Обработчик только запоминает первый сигнал, отмену выполняет координатор."""

    def __init__(self) -> None:
        self.signum: int | None = None
        self._previous: dict[int, object] = {}

    def capture(self, signum: int, _frame) -> None:
        if self.signum is None:
            self.signum = signum

    def __enter__(self) -> SignalLatch:
        if threading.current_thread() is threading.main_thread():
            for name in ("SIGINT", "SIGTERM", "SIGHUP"):
                sig = getattr(signal, name, None)
                if sig is not None:
                    self._previous[sig] = signal.signal(sig, self.capture)
        return self

    def __exit__(self, *_exc) -> None:
        for sig, handler in self._previous.items():
            signal.signal(sig, handler)
        self._previous.clear()


def json_line(payload: dict) -> bytes:
    # ASCII-экранирование также сохраняет Linux-имена с surrogateescaped bytes.
    return (json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            + "\n").encode("ascii")


class BestEffortStderr:
    """Потери диагностики допустимы; stderr никогда не удерживает работу.

    Производители не пишут в fd и не ждут места в ограниченной очереди.
    POSIX-каналы неблокирующие; для файлов/терминалов отдельный daemon,
    чтобы задержка устройства не блокировала остановку или итоговый отчёт.
    """

    def __init__(self, stream: TextIO):
        self._memory = stream if isinstance(stream, io.StringIO) else None
        self._pending: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self._closing = threading.Event()
        self._thread: threading.Thread | None = None
        if self._memory is not None:
            return
        fd = None
        restore = None
        try:
            fd = os.dup(stream.fileno())
            mode = os.fstat(fd).st_mode
            if os.name == "posix" and (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
                restore = os.get_blocking(fd)
                os.set_blocking(fd, False)
        except (AttributeError, OSError, ValueError):
            if fd is not None:
                os.close(fd)
            return
        self._thread = threading.Thread(target=self._write, args=(fd, restore),
                                        name="vo-cli-stderr", daemon=True)
        self._thread.start()

    def write(self, data: bytes) -> None:
        if self._closing.is_set():
            return
        if len(data) > 4096:
            data = data[:4095].decode("utf-8", errors="ignore").encode("utf-8") + b"\n"
        if self._memory is not None:
            try:
                self._memory.write(data.decode("utf-8"))
            except (OSError, ValueError):
                pass
        elif self._thread is not None:
            try:
                self._pending.put_nowait(data)
            except queue.Full:
                pass

    def _write(self, fd: int, restore: bool | None) -> None:
        try:
            while True:
                try:
                    data = self._pending.get(timeout=0.02)
                except queue.Empty:
                    if self._closing.is_set():
                        return
                    continue
                try:
                    os.write(fd, data)
                except OSError:
                    # EAGAIN/EPIPE/любой сбой диагностического вывода не фатален.
                    pass
        finally:
            if restore is not None:
                try:
                    os.set_blocking(fd, restore)
                except OSError:
                    pass
            os.close(fd)

    def close(self) -> None:
        self._closing.set()
        if self._thread is not None:
            # Только возможность дописать здоровому получателю, без join навсегда.
            self._thread.join(timeout=0.1)


class OutputWriter:
    """Один владелец fd и FIFO. Прогресс можно отбросить, обязательные события — нет.

    `pump` не ждёт получателя. Таймаут — время без продвижения записи, а не
    время кодирования. Без fd поддерживается StringIO для тестов, но не
    произвольный синхронный stream с потенциально блокирующим `write`.
    """

    def __init__(self, stream: TextIO, *, stall_seconds: float = 5.0,
                 limit: int = 256 * 1024, clock: Callable[[], float] = time.monotonic):
        self._stream = stream
        self._stall_seconds = stall_seconds
        self._limit = limit
        self._clock = clock
        self._chunks: deque[bytes] = deque()
        self._offset = self._pending = 0
        self._last_write = clock()
        self._fd: int | None = None
        self._was_blocking: bool | None = None
        self.error: str | None = None
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            if not isinstance(stream, io.StringIO):
                self.error = "поток вывода не поддерживает неблокирующую запись"
        else:
            try:
                blocking = os.get_blocking(fd)
                os.set_blocking(fd, False)
            except (OSError, ValueError):
                self.error = "не удалось включить неблокирующий вывод"
            else:
                self._fd = fd
                self._was_blocking = blocking

    @property
    def pending(self) -> bool:
        return bool(self._chunks)

    def close(self) -> None:
        self._chunks.clear()
        self._pending = self._offset = 0
        if self._fd is not None and self._was_blocking is not None:
            try:
                os.set_blocking(self._fd, self._was_blocking)
            except (OSError, ValueError):
                pass
            self._fd = None

    def _fail(self, reason: str) -> None:
        self.error = reason
        self._chunks.clear()
        self._pending = self._offset = 0

    def pump(self) -> None:
        # Budget per tick: leave time for signals and controller events.
        for _ in range(16):
            if self.error or not self._chunks:
                return
            data = self._chunks[0]
            try:
                if self._fd is None:
                    self._stream.write(data[self._offset:].decode("utf-8"))
                    self._stream.flush()
                    count = len(data) - self._offset
                else:
                    count = os.write(self._fd, memoryview(data)[self._offset:])
            except InterruptedError:
                continue
            except BlockingIOError:
                count = 0
            except (OSError, ValueError) as ex:
                closed = isinstance(ex, OSError) and ex.errno == errno.EPIPE
                self._fail("получатель вывода закрыл канал" if closed
                           else "ошибка записи в поток вывода")
                return
            if not count:
                if self._clock() - self._last_write >= self._stall_seconds:
                    self._fail("получатель вывода слишком долго не читает канал")
                return
            self._offset += count
            self._pending -= count
            self._last_write = self._clock()
            if self._offset == len(data):
                self._chunks.popleft()
                self._offset = 0

    def enqueue(self, data: bytes, *, optional: bool = False,
                on_wait: Callable[[], None] | None = None) -> bool:
        if not data:
            return not self.error
        if len(data) > self._limit:
            if not optional:
                self._fail("одно событие превысило лимит потока вывода")
            return False
        self.pump()
        # Не накапливаем телеметрию, если получатель отстаёт.
        if optional and self._pending:
            return False
        while not self.error and self._pending + len(data) > self._limit:
            if on_wait:
                on_wait()
            time.sleep(0.01)
            self.pump()
        if self.error:
            return False
        if not self._chunks:
            self._last_write = self._clock()
        self._chunks.append(data)
        self._pending += len(data)
        self.pump()
        return not self.error

    def finish(self, on_wait: Callable[[], None] | None = None) -> bool:
        while self._chunks and not self.error:
            if on_wait:
                on_wait()
            self.pump()
            if self._chunks:
                time.sleep(0.01)
        return not self.error


def write_once(stream: TextIO, data: bytes) -> bool:
    writer = OutputWriter(stream, limit=max(len(data), 1))
    try:
        return writer.enqueue(data) and writer.finish()
    finally:
        writer.close()
