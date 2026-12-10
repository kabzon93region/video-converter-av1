"""Контроллер одного активного задания: снимок параметров и очередь событий.

Модуль без Tkinter. Работник получает неизменяемый `JobContext` и только
публикует события; UI читает очередь через `poll()` и сам обновляет виджеты.
Один активный job: новый `start` до terminal-состояния запрещён. Отмена
переводит job в `cancelled`, а не в ложное «готово».
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

PHASE_IDLE = "idle"
PHASE_SCANNING = "scanning"
PHASE_ENCODING = "encoding"
PHASE_TESTING = "testing"
PHASE_STOPPING = "stopping"
PHASE_DONE = "done"
PHASE_CANCELLED = "cancelled"
PHASE_ERROR = "error"

TERMINAL_PHASES = (PHASE_DONE, PHASE_CANCELLED, PHASE_ERROR)
ACTIVE_PHASES = (PHASE_SCANNING, PHASE_ENCODING, PHASE_TESTING, PHASE_STOPPING)


class JobBusy(RuntimeError):
    """Предыдущее задание ещё не завершилось."""


@dataclass(frozen=True)
class JobSpec:
    """Неизменяемый снимок параметров на момент запуска."""

    folder: str
    encoder: str
    preset: int | str
    crf: int
    height_filter: int
    bitrate: int = 0
    codec_filter: str = ""
    min_bitrate: int = 0
    max_bitrate: int = 0
    svtav1_lp: int | None = None
    kind: str = "conversion"
    cleanup_source: bool = False
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    output_dir: str = ""


@dataclass(frozen=True)
class JobEvent:
    job_id: str
    phase: str
    payload: dict = field(default_factory=dict)
    seq: int = 0
    at: float = 0.0


@dataclass
class JobContext:
    """Контекст работника: снимок параметров, отмена и публикация событий."""

    job_id: str
    spec: JobSpec
    cancel: threading.Event
    _emit: Callable[[str, dict], None]
    _controller: "JobController" | None = None

    def emit(self, phase: str, **payload) -> None:
        if phase in TERMINAL_PHASES:  # terminal-состояние выставляет только контроллер
            return
        self._emit(phase, payload)

    @property
    def cancelled(self) -> bool:
        return self.cancel.is_set()

    def check_cancel(self) -> bool:
        return self.cancel.is_set()


class JobController:
    """Один активный job, очередь событий и гарантированный terminal-переход."""

    def __init__(self, name: str = "job") -> None:
        self.name = name
        self._lock = threading.RLock()
        self._queue: queue.Queue[JobEvent] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._job_id: str | None = None
        self._phase = PHASE_IDLE
        self._cancel = threading.Event()
        self._terminal = threading.Event()
        self._terminal.set()
        self._seq = 0

    @property
    def active(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._terminal.is_set()

    @property
    def phase(self) -> str:
        with self._lock:
            return self._phase

    @property
    def job_id(self) -> str | None:
        with self._lock:
            return self._job_id

    def start(self, spec: JobSpec, worker: Callable[[JobContext], None]) -> str:
        with self._lock:
            if self.active:
                raise JobBusy(f"задание {self._job_id} ещё выполняется ({self._phase})")
            self._job_id = uuid.uuid4().hex[:12]
            self._cancel = threading.Event()
            self._terminal.clear()
            self._phase = PHASE_SCANNING
            self._seq = 0
            context = JobContext(
                job_id=self._job_id,
                spec=spec,
                cancel=self._cancel,
                _emit=self._emit_internal,
                _controller=self,
            )
            thread = threading.Thread(
                target=self._run, args=(worker, context), name=f"vo-{self.name}-{self._job_id}",
                daemon=True,
            )
            self._thread = thread
            self._emit_internal(PHASE_SCANNING, {"kind": "started", "spec": spec})
            thread.start()
            return self._job_id

    def _run(self, worker: Callable[[JobContext], None], context: JobContext) -> None:
        error_text = ""
        try:
            worker(context)
        except Exception as ex:  # любое исключение работника становится честной ошибкой
            error_text = f"{type(ex).__name__}: {ex}"
        with self._lock:
            cancelled = self._cancel.is_set()
            if cancelled:
                self._phase = PHASE_CANCELLED
            elif error_text:
                self._phase = PHASE_ERROR
            else:
                self._phase = PHASE_DONE
            payload: dict = {"kind": "terminal", "phase": self._phase}
            if error_text:
                payload["error"] = error_text
            self._emit_internal(self._phase, payload)
            self._terminal.set()
            self._thread = None

    def _emit_internal(self, phase: str, payload: dict) -> None:
        with self._lock:
            if self._job_id is None:
                return
            self._seq += 1
            event = JobEvent(
                job_id=self._job_id,
                phase=phase,
                payload=dict(payload),
                seq=self._seq,
                at=time.monotonic(),
            )
            self._queue.put_nowait(event)  # сохраняем порядок seq при нескольких работниках

    def poll(self) -> list[JobEvent]:
        events = []
        while True:
            try:
                events.append(self._queue.get_nowait())
            except queue.Empty:
                return events

    @property
    def pending(self) -> int:
        """Сколько событий ещё лежит в очереди (UI не должен терять terminal)."""
        return self._queue.qsize()

    def is_current(self, event: JobEvent) -> bool:
        """True, если событие относится к текущему job (stale-фильтр для UI)."""
        with self._lock:
            return event.job_id == self._job_id

    def current_events(self, events: list[JobEvent]) -> list[JobEvent]:
        with self._lock:
            current = self._job_id
        return [event for event in events if event.job_id == current]

    def request_cancel(self) -> bool:
        with self._lock:
            if not self.active:
                return False
            self._cancel.set()
            self._phase = PHASE_STOPPING
        self._emit_internal(PHASE_STOPPING, {"kind": "cancel_requested"})
        return True

    def wait(self, timeout: float | None = None) -> bool:
        return self._terminal.wait(timeout)

    def cancel_and_wait(self, timeout: float = 5.0) -> bool:
        self.request_cancel()
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            return not thread.is_alive()
        return True

    def join(self, timeout: float | None = None) -> bool:
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            return not thread.is_alive()
        return True
