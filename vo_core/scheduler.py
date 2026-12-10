"""Пакетное распределение файлов между закреплёнными GPU Linux."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
import os
import threading

from vo_core import storage


@dataclass(frozen=True)
class WorkItem:
    plan: storage.OutputPlan
    estimate: storage.OutputEstimate


class DiskBudget:
    """Общий резерв одного выходного пула; уже записанные байты не резервируются дважды."""

    def __init__(self, output_dir, *, reserve_bytes=storage.DEFAULT_RESERVE_BYTES):
        self.output_dir = output_dir
        self.reserve_bytes = reserve_bytes
        self._lock = threading.Lock()
        self._active = {}
        self._blocked = False
        self._pool = storage.destination_pool(output_dir, output_dir=output_dir)

    @property
    def blocked(self):
        with self._lock:
            return self._blocked

    def block(self):
        with self._lock:
            self._blocked = True

    def _remaining(self):
        required = 0
        for byte_estimate, scratch in self._active.values():
            if byte_estimate is None:
                continue
            try:
                written = os.path.getsize(scratch) if scratch else 0
            except OSError:
                written = 0
            required += max(0, byte_estimate - written)
        return required

    def acquire(self, item):
        """Return 'ready', 'wait', or 'blocked'. One coordinator dispatches work."""
        path = item.plan.source
        parent = str(Path(item.plan.final).parent)
        estimate = item.estimate.bytes_estimate if item.estimate.known else None
        with self._lock:
            if self._blocked or self._pool is None:
                return 'blocked'
            if storage.destination_pool(parent, output_dir=self.output_dir) != self._pool:
                return 'blocked'
            if self._active and (estimate is None or any(size is None for size, _ in self._active.values())):
                return 'wait'
            free = storage.free_space_bytes(parent)
            if free is None:
                self._blocked = True
                return 'blocked'
            if free < self.reserve_bytes + self._remaining() + (estimate or 0):
                return 'wait' if self._active else 'blocked'
            self._active[path] = (estimate, None)
            return 'ready'

    def observe(self, source, destination, scratch):
        with self._lock:
            if self._blocked:
                return False
            if destination.pool_id != self._pool or source not in self._active:
                self._blocked = True
                return False
            self._active[source] = (self._active[source][0], scratch)
            try:
                safe = destination.free_bytes() >= self.reserve_bytes + self._remaining()
            except (OSError, ValueError, storage.StorageError):
                safe = False
            if not safe:
                self._blocked = True
            return safe

    def release(self, source):
        with self._lock:
            self._active.pop(source, None)


def dispatch(items, bindings, budget, *, cancelled, start, run, finish):
    """Один координатор выдаёт задания; работники возвращают итог, не меняют сводку."""
    waiting = list(items)
    free = list(bindings)
    active = {}
    with ThreadPoolExecutor(max_workers=len(free), thread_name_prefix='vo-gpu') as pool:
        while waiting or active:
            while waiting and free and not cancelled() and not budget.blocked:
                item = waiting[0]
                status = budget.acquire(item)
                if status == 'wait':
                    break
                waiting.pop(0)
                if status == 'blocked':
                    finish(item, None, storage.EncodeResult(False, reason='Недостаточно места или том недоступен.'))
                    continue
                binding = free.pop(0)
                start(item, binding)
                active[pool.submit(run, item, binding)] = item, binding
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED, timeout=0.2)
            for future in done:
                item, binding = active.pop(future)
                try:
                    outcome = future.result()
                except Exception as exc:
                    outcome = storage.EncodeResult(False, reason=f'{type(exc).__name__}: {exc}')
                finally:
                    budget.release(item.plan.source)
                if outcome.block_volume:
                    budget.block()
                if outcome.status in (storage.STATUS_CONVERTED, storage.STATUS_CONFLICT, storage.STATUS_SKIPPED):
                    free.append(binding)
                finish(item, binding, outcome)
    for item in waiting:
        if cancelled():
            outcome = storage.EncodeResult(False, reason='Отменено до запуска.', status=storage.STATUS_CANCELLED)
        else:
            reason = ('Резерв диска исчерпан.' if budget.blocked else
                      'Нет оставшихся доступных GPU после отказа; файл не был запущен.')
            outcome = storage.EncodeResult(False, reason=reason)
        finish(item, None, outcome)
