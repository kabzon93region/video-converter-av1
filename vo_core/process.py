"""Владелец дочерних процессов FFmpeg/ffprobe.

Один цикл жизни процесса: старт, каналы, ограниченный stderr, watchdog по
отсутствию прогресса/дедлайну, отмена, завершение, закрытие handles. Таймауты
контролируются вне блокирующего `readline`. На Windows процесс назначается в
Job Object с `KILL_ON_JOB_CLOSE`, чтобы закрытие приложения не оставляло сирот;
если назначить не удалось, это явно отражается в результате, а не замалчивается.
На POSIX дочерний процесс запускается в своей сессии; его лидер остаётся
невостребованным до последнего сигнала группе, чтобы не переиспользовать PGID.

Модуль без Tkinter: callbacks не должны блокировать и трогать GUI. На Windows
callbacks вывода работают в потоках-читателях, на POSIX — в потоке run().
"""

from __future__ import annotations

import codecs
import ctypes
import math
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

from vo_core.storage import normalize_returncode

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_POSIX_PIPE_DRAIN = 0.5
_POSIX_REAP_TIMEOUT = 1.0
_POSIX_MAX_GRACE = 30.0
_POSIX_PROGRESS_LINE_LIMIT = 8192


class ProcessStartError(RuntimeError):
    """Процесс не удалось запустить."""


@dataclass(frozen=True)
class ProcessRequest:
    """Неизменяемый запрос на запуск одного дочернего процесса."""

    argv: tuple[str, ...]
    cwd: str | None = None
    env: dict[str, str] | None = None
    deadline_seconds: float | None = None
    no_progress_timeout: float | None = None
    stderr_limit_bytes: int = 128 * 1024
    stop_grace_seconds: float = 2.0
    tick_interval: float = 0.25
    capture_stdout: bool = False
    stdout_limit_bytes: int = 8 * 1024 * 1024
    pass_fds: tuple[int, ...] = ()  # POSIX: дескрипторы закреплённых файлов/каталогов


@dataclass
class ProcessResult:
    """Фактический результат процесса: rc, причина остановки, хвост stderr.

    На POSIX rc и normalized_rc равны; отрицательное значение — номер сигнала
    со знаком минус, не код ошибки FFmpeg (например, -12 — SIGUSR2 в Linux).
    """

    rc: int | None = None
    normalized_rc: int | None = None
    cancelled: bool = False
    timed_out: bool = False
    stopped_reason: str = ""
    start_error: str = ""
    frames: int = 0
    elapsed: float = 0.0
    stderr_tail: str = ""
    stderr_truncated: bool = False
    kill_on_close: bool = False
    job_error: str = ""
    stdout_text: str = ""
    stdout_truncated: bool = False

    @property
    def ok(self) -> bool:
        return (self.normalized_rc == 0 and not self.cancelled and not self.timed_out
                and not self.start_error and not self.stopped_reason)


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class ProcessRunner:
    """Владелец процессов задания: Job Object, отмена, watchdog, закрытие handles."""

    def __init__(self, job_name: str = "video-organizer") -> None:
        self._job_handle: int | None = None
        self.job_available = False
        self.job_error = ""
        self._lock = threading.Lock()
        self._current_process: subprocess.Popen | None = None
        self._current_pid: int | None = None
        if sys.platform == "win32":
            self._create_job_object(job_name)

    # --- Job Object ---------------------------------------------------------
    def _create_job_object(self, name: str) -> None:
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                self.job_error = "CreateJobObjectW вернул NULL"
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                ctypes.c_void_p(handle),
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                self.job_error = f"SetInformationJobObject не удался (код {ctypes.GetLastError()})"
                kernel32.CloseHandle(ctypes.c_void_p(handle))
                return
            self._job_handle = int(handle)
            self.job_available = True
        except Exception as ex:  # Job Object — защитная граница, не повод падать
            self.job_error = f"Job Object недоступен: {ex}"

    def _assign_to_job(self, process: subprocess.Popen) -> bool:
        if not self.job_available or self._job_handle is None:
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            ok = kernel32.AssignProcessToJobObject(
                ctypes.c_void_p(self._job_handle), ctypes.c_void_p(int(process._handle))
            )
            if not ok:
                self.job_error = f"AssignProcessToJobObject не удался (код {ctypes.GetLastError()})"
                return False
            return True
        except Exception as ex:
            self.job_error = f"AssignProcessToJobObject: {ex}"
            return False

    def close(self) -> None:
        """Закрывает Job Object: при kill-on-close дочерние процессы завершаются."""
        with self._lock:
            handle = self._job_handle
            self._job_handle = None
        if handle is not None:
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass
        self.job_available = False

    @property
    def current_pid(self) -> int | None:
        return self._current_pid

    # --- Запуск -------------------------------------------------------------
    def run(
        self,
        request: ProcessRequest,
        cancel: threading.Event | None = None,
        on_progress: Callable[[int, float | None], None] | None = None,
        on_tick: Callable[[], str | None] | None = None,
        on_stderr_line: Callable[[str], None] | None = None,
    ) -> ProcessResult:
        """Запускает процесс и доводит его до terminal-состояния."""
        if os.name == "posix":
            return self._run_posix(request, cancel, on_progress, on_tick, on_stderr_line)
        started = time.monotonic()
        result = ProcessResult()
        argv = [str(part) for part in request.argv]
        env = os.environ.copy()
        if request.env:
            env.update({str(k): str(v) for k, v in request.env.items()})
        try:
            process = subprocess.Popen(
                argv,
                cwd=request.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except OSError as ex:
            result.start_error = f"не удалось запустить {argv[0]}: {ex}"
            result.elapsed = time.monotonic() - started
            return result
        with self._lock:
            self._current_process = process
            self._current_pid = process.pid
        result.kill_on_close = self._assign_to_job(process)
        result.job_error = "" if result.kill_on_close else self.job_error

        state = {
            "frames": 0,
            "fps": None,
            "last_activity": time.monotonic(),
            "stderr": bytearray(),
            "stderr_total": 0,
            "stderr_truncated": False,
            "stdout": [],
            "stdout_size": 0,
            "stdout_truncated": False,
        }
        stop_reason = {"value": ""}
        stop_lock = threading.Lock()

        def stop_with(reason: str) -> None:
            with stop_lock:
                if not stop_reason["value"] and reason:
                    stop_reason["value"] = reason

        def stdout_reader() -> None:
            try:
                if request.capture_stdout:
                    limit = max(int(request.stdout_limit_bytes), 1024)
                    for chunk in iter(lambda: process.stdout.read(4096), ""):
                        if not chunk:
                            break
                        state["last_activity"] = time.monotonic()
                        encoded = chunk.encode("utf-8", "replace")
                        state["stdout_size"] += len(encoded)
                        if state["stdout_size"] <= limit:
                            state["stdout"].append(chunk)
                        else:
                            state["stdout_truncated"] = True
                    return
                for line in process.stdout or []:
                    stripped = line.strip()
                    if stripped.startswith("frame="):
                        try:
                            frames = int(stripped.split("=", 1)[1].split()[0])
                            state["frames"] = frames
                            state["last_activity"] = time.monotonic()  # прогресс кодирования
                            if on_progress:
                                on_progress(frames, state["fps"])
                        except (ValueError, IndexError):
                            pass
                    elif stripped.startswith("fps="):
                        try:
                            state["fps"] = float(stripped.split("=", 1)[1].split()[0])
                        except (ValueError, IndexError):
                            pass
            except Exception:
                pass

        def stderr_reader() -> None:
            limit = max(int(request.stderr_limit_bytes), 1024)
            try:
                for chunk in iter(lambda: process.stderr.read(4096), ""):
                    if not chunk:
                        break
                    encoded = chunk.encode("utf-8", "replace")
                    state["stderr_total"] += len(encoded)
                    state["stderr"] += encoded
                    if len(state["stderr"]) > limit:
                        state["stderr"] = state["stderr"][-limit:]
                        state["stderr_truncated"] = True
                    if on_stderr_line:
                        on_stderr_line(chunk.rstrip())
            except Exception:
                pass

        stdout_thread = threading.Thread(target=stdout_reader, name="vo-stdout", daemon=True)
        stderr_thread = threading.Thread(target=stderr_reader, name="vo-stderr", daemon=True)
        stdout_thread.start()
        stderr_thread.start()

        def stop_process() -> None:
            if process.poll() is not None:
                return
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=max(float(request.stop_grace_seconds), 0.1))
                return
            except subprocess.TimeoutExpired:
                pass
            try:
                process.kill()
            except OSError:
                pass

        deadline_at = started + request.deadline_seconds if request.deadline_seconds else None
        last_tick = started
        while True:
            rc = process.poll()
            if rc is not None:
                break
            now = time.monotonic()
            if cancel is not None and cancel.is_set():
                stop_with("cancelled")
                stop_process()
                break
            no_progress = request.no_progress_timeout
            if no_progress is not None and now - state["last_activity"] >= float(no_progress):
                stop_with(f"watchdog: нет прогресса дольше {no_progress:g} с")
                stop_process()
                break
            if deadline_at is not None and now >= deadline_at:
                stop_with(f"deadline: превышен дедлайн {request.deadline_seconds:g} с")
                stop_process()
                break
            if on_tick is not None:  # Вызывается в каждом цикле: контроль диска сам решает, когда проверять
                try:
                    reason = on_tick()
                except Exception as ex:
                    reason = f"ошибка контроля: {ex}"
                if reason:
                    stop_with(str(reason))
                    stop_process()
                    break
            time.sleep(min(max(float(request.tick_interval), 0.01), 0.1))

        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            process.wait(timeout=5)
        stdout_thread.join(timeout=2)
        stderr_thread.join(timeout=2)
        for stream in (process.stdout, process.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        result.rc = process.returncode
        result.normalized_rc = normalize_returncode(result.rc)
        result.frames = int(state["frames"])
        result.elapsed = time.monotonic() - started
        reason = stop_reason["value"]
        result.cancelled = reason == "cancelled"
        result.timed_out = reason.startswith(("watchdog:", "deadline:"))
        result.stopped_reason = "" if reason in ("", "cancelled") else reason
        result.stderr_truncated = bool(state["stderr_truncated"])
        tail = bytes(state["stderr"]).decode("utf-8", "replace")
        result.stderr_tail = tail
        if request.capture_stdout:
            result.stdout_text = "".join(state["stdout"])
            result.stdout_truncated = bool(state["stdout_truncated"])
        with self._lock:
            self._current_process = None
            self._current_pid = None
        return result

    def _run_posix(self, request, cancel, on_progress, on_tick, on_stderr_line) -> ProcessResult:
        started = time.monotonic()
        result = ProcessResult()
        if cancel is not None and cancel.is_set():
            result.cancelled = True
            return result
        # A live or unreaped child is the ownership anchor for this numeric PGID.
        if (not all(hasattr(os, name) for name in (
                "waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT", "killpg"))
                or signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN):
            result.start_error = "недоступно безопасное владение POSIX process group (waitid/SIGCHLD)"
            return result

        argv = [str(part) for part in request.argv]
        env = os.environ.copy()
        if request.env:
            env.update({str(k): str(v) for k, v in request.env.items()})
        try:
            with selectors.DefaultSelector() as streams:
                try:
                    process = subprocess.Popen(
                        argv, cwd=request.cwd, env=env, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        bufsize=0, start_new_session=True, pass_fds=request.pass_fds,
                    )
                except (OSError, IndexError, ValueError) as ex:
                    result.start_error = f"не удалось запустить {argv[0] if argv else '?'}: {ex}"
                    return result
                with self._lock:
                    self._current_process = process
                    self._current_pid = process.pid
                try:
                    _PosixSupervision(process, streams, request, result, started,
                                      on_progress, on_stderr_line).run(cancel, on_tick)
                finally:
                    for stream in (process.stdout, process.stderr):
                        stream.close()  # Raw FileIO: no reader thread can hold a lock.
                    with self._lock:
                        if self._current_process is process:
                            self._current_process = None
                            self._current_pid = None
        except OSError as ex:
            result.start_error = f"ошибка POSIX монитора процессов: {ex}"
        finally:
            result.elapsed = time.monotonic() - started
        return result


class _PosixSupervision:
    """Один владелец сессии, её лидера и неблокирующих каналов до reap."""

    def __init__(self, process, streams, request, result, started, on_progress, on_stderr_line):
        self.process = process
        self.streams = streams
        self.request = request
        self.result = result
        self.started = started
        self.interval = min(max(float(request.tick_interval), 0.01), 0.1)
        grace = float(request.stop_grace_seconds)
        self.grace = min(max(grace, 0.1), _POSIX_MAX_GRACE) if math.isfinite(grace) else 2.0
        self.anchor_owned = True
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.stdout_limit = max(int(request.stdout_limit_bytes), 1024)
        self.stderr_limit = max(int(request.stderr_limit_bytes), 1024)
        self.pending_line = bytearray()
        self.dropping_line = False
        self.stderr_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.fps = None
        self.last_activity = started
        self.on_progress = on_progress
        self.on_stderr_line = on_stderr_line

    def _leader_exited(self) -> bool:
        while True:
            try:
                info = os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                return info is not None and info.si_pid == self.process.pid
            except InterruptedError:
                continue
            except OSError:
                self.anchor_owned = False
                raise

    def _signal_group(self, signum: int) -> None:
        # Do not poll()/wait() before the last signal. If ownership was lost
        # (e.g. another waiter already reaped our child), never signal this PGID.
        self._leader_exited()
        try:
            os.killpg(self.process.pid, signum)
        except ProcessLookupError:
            pass

    def _progress_line(self, line: bytes) -> None:
        line = line.strip()
        try:
            if line.startswith(b"frame="):
                self.result.frames = int(line[6:].split()[0])
                self.last_activity = time.monotonic()
                if self.on_progress:
                    self.on_progress(self.result.frames, self.fps)
            elif line.startswith(b"fps="):
                self.fps = float(line[4:])
        except (ValueError, IndexError):
            pass

    def _feed_stdout(self, chunk: bytes) -> None:
        if self.request.capture_stdout:
            self.last_activity = time.monotonic()
            left = self.stdout_limit - len(self.stdout)
            self.stdout.extend(chunk[:left])
            self.result.stdout_truncated |= len(chunk) > left
            return
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if not self.dropping_line:
                if len(self.pending_line) + len(part) > _POSIX_PROGRESS_LINE_LIMIT:
                    self.dropping_line = True
                    self.pending_line.clear()
                else:
                    self.pending_line.extend(part)
            if index < len(parts) - 1:
                if not self.dropping_line:
                    self._progress_line(bytes(self.pending_line))
                self.pending_line.clear()
                self.dropping_line = False

    def _pump(self, wait: float) -> None:
        if not self.streams.get_map():
            time.sleep(wait)
            return
        for key, _ in self.streams.select(wait):
            try:
                chunk = os.read(key.fd, 65536)
            except (BlockingIOError, InterruptedError):
                continue
            if not chunk:
                self.streams.unregister(key.fileobj)
                if key.data == "stdout" and self.pending_line and not self.dropping_line:
                    self._progress_line(bytes(self.pending_line))
                if key.data == "stderr" and self.on_stderr_line:
                    tail = self.stderr_decoder.decode(b"", final=True)
                    if tail:
                        self.on_stderr_line(tail.rstrip())
            elif key.data == "stderr":
                self.stderr.extend(chunk)
                overflow = len(self.stderr) - self.stderr_limit
                if overflow > 0:
                    del self.stderr[:overflow]
                    self.result.stderr_truncated = True
                if self.on_stderr_line:
                    text = self.stderr_decoder.decode(chunk)
                    if text:
                        self.on_stderr_line(text.rstrip())
            else:
                self._feed_stdout(chunk)

    def _pump_until(self, deadline: float, *, wait_for_leader: bool) -> None:
        while time.monotonic() < deadline:
            if not self.streams.get_map() and (not wait_for_leader or self._leader_exited()):
                return
            self._pump(max(0.0, min(self.interval, deadline - time.monotonic())))

    def _monitor(self, cancel, on_tick) -> str:
        deadline = self.request.deadline_seconds
        deadline_at = self.started + deadline if deadline else None
        drain_until = None
        while True:
            now = time.monotonic()
            if cancel is not None and cancel.is_set():
                return "cancelled"
            if self._leader_exited():
                if not self.streams.get_map():
                    return ""
                if drain_until is None:
                    drain_until = now + _POSIX_PIPE_DRAIN
                if now >= drain_until:
                    return "pipe: лидер завершился, но не все каналы закрылись"
            elif deadline_at is not None and now >= deadline_at:
                return f"deadline: превышен дедлайн {deadline:g} с"
            elif (self.request.no_progress_timeout is not None
                  and now - self.last_activity >= self.request.no_progress_timeout):
                return f"watchdog: нет прогресса дольше {self.request.no_progress_timeout:g} с"
            elif on_tick is not None:
                try:
                    reason = on_tick()
                except Exception as ex:
                    return f"ошибка контроля: {ex}"
                if reason:
                    return reason
            self._pump(self.interval)

    def _finish(self, stopped: bool) -> None:
        if self.anchor_owned and stopped:
            try:
                self._signal_group(signal.SIGTERM)
                self._pump_until(time.monotonic() + self.grace, wait_for_leader=True)
            except Exception as ex:
                self.result.job_error = f"ошибка SIGTERM/drain: {ex}"
        if self.anchor_owned:
            try:
                # Also clean up descendants that closed their pipes. In the normal
                # path the unreaped leader has already exited; its rc cannot change.
                self._signal_group(signal.SIGKILL)
            except OSError as ex:
                self.result.job_error = f"ошибка SIGKILL: {ex}"
        if not self.anchor_owned:
            if not self.result.job_error:
                self.result.job_error = "владение лидером POSIX потеряно; сигналы группе не отправлены"
        else:
            try:
                self.result.rc = self.process.wait(timeout=_POSIX_REAP_TIMEOUT)
            except subprocess.TimeoutExpired:
                self.result.job_error = "лидер не завершился в срок после SIGKILL"
                # Uninterruptible kernel I/O: reap later without blocking this
                # caller and without sending any further group signals.
                threading.Thread(target=self.process.wait, name="vo-posix-reap", daemon=True).start()
        self._pump_until(time.monotonic() + _POSIX_PIPE_DRAIN, wait_for_leader=False)

    def run(self, cancel, on_tick) -> None:
        reason = ""
        try:
            for stream, name in ((self.process.stdout, "stdout"), (self.process.stderr, "stderr")):
                os.set_blocking(stream.fileno(), False)
                self.streams.register(stream, selectors.EVENT_READ, name)
            reason = self._monitor(cancel, on_tick)
        except Exception as ex:
            reason = f"POSIX монитор процесса: {ex}"
        except (KeyboardInterrupt, SystemExit):
            reason = "cancelled"
            raise
        finally:
            try:
                self._finish(bool(reason))
            except Exception as ex:
                if not self.result.job_error:
                    self.result.job_error = f"ошибка завершения POSIX процесса: {ex}"

        if not reason and cancel is not None and cancel.is_set():
            reason = "cancelled"
        self.result.normalized_rc = self.result.rc
        self.result.cancelled = reason == "cancelled"
        self.result.timed_out = reason.startswith(("watchdog:", "deadline:", "pipe:"))
        self.result.stopped_reason = "" if self.result.cancelled else (reason or self.result.job_error)
        self.result.stderr_tail = self.stderr.decode("utf-8", "replace")
        if self.request.capture_stdout:
            self.result.stdout_text = self.stdout.decode("utf-8", "replace")
