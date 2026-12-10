"""Кэш проб медиафайлов и предпросмотр очереди.

Один файл читается ffprobe один раз за задание; кэш привязан к идентичности
(нормализованный путь, размер, mtime) и не хранит неуверенные/несовместимые
результаты. Модуль без Tkinter: предпросмотр доступен работнику задания.
"""

from __future__ import annotations

import os
import sys
import dataclasses
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from vo_core import storage, validation
from vo_core import encoders as media_encoders

PROBE_TIMEOUT = 30.0


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(path)))


def parse_frame_rate(value: str | None) -> float | None:
    """'30000/1001' → 29.97; '0/0' и мусор → None."""
    if not value:
        return None
    text = str(value).strip()
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            num_f, den_f = float(num), float(den)
            if den_f == 0:
                return None
            fps = num_f / den_f
        else:
            fps = float(text)
    except (TypeError, ValueError):
        return None
    if fps <= 0 or fps > 1000:
        return None
    return round(fps, 3)


@dataclass(frozen=True)
class ProbeInfo:
    """Результат пробы с идентичностью файла и оценкой кадров."""

    path: str
    size: int = 0
    mtime_ns: int = 0
    ok: bool = False
    reason: str = ""
    facts: validation.MediaFacts | None = None
    fps: float | None = None
    total_frames: int | None = None
    cached: bool = False
    cancelled: bool = False

    @property
    def width(self) -> int | None:
        return self.facts.width if self.facts else None

    @property
    def height(self) -> int | None:
        return self.facts.height if self.facts else None

    @property
    def duration(self) -> float | None:
        return self.facts.duration if self.facts else None

    @property
    def video_codec(self) -> str | None:
        return self.facts.video_codec if self.facts else None

    @property
    def video_bitrate_bps(self) -> int | None:
        return self.facts.video_bitrate_bps if self.facts else None

    @property
    def audio_streams(self) -> int:
        return self.facts.audio_streams if self.facts else 0


class ProbeCache:
    """Кэш успешных проб по (path,size,mtime); ошибки не кэшируются."""

    def __init__(self, max_entries: int = 512):
        self.max_entries = max_entries
        self._items: dict[tuple[str, int, int], ProbeInfo] = {}
        self.hits = 0
        self.misses = 0

    @staticmethod
    def identity(path: str) -> tuple[str, int, int] | None:
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return (_norm(path), int(stat.st_size), int(stat.st_mtime_ns))

    def get(self, path: str) -> ProbeInfo | None:
        identity = self.identity(path)
        if identity is None:
            return None
        info = self._items.get(identity)
        if info is None:
            self.misses += 1
            return None
        self.hits += 1
        return ProbeInfo(
            path=info.path, size=info.size, mtime_ns=info.mtime_ns, ok=info.ok,
            reason=info.reason, facts=info.facts, fps=info.fps,
            total_frames=info.total_frames, cached=True,
        )

    def put(self, info: ProbeInfo) -> None:
        if not info.ok or info.facts is None:
            return  # неуверенные/битые результаты не кэшируем
        if self.max_entries <= 0:
            return  # кэш отключён явно, а не падает на пустом хранилище
        if len(self._items) >= self.max_entries:
            self._items.pop(next(iter(self._items)))
        self._items[(_norm(info.path), info.size, info.mtime_ns)] = info

    def invalidate(self, path: str) -> None:
        identity = self.identity(path)
        if identity is not None:
            self._items.pop(identity, None)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


def probe_file(
    path: str,
    *,
    runner=None,
    cache: ProbeCache | None = None,
    probe_fn: Callable[[str], validation.MediaFacts] | None = None,
    timeout: float = PROBE_TIMEOUT,
    cancel=None,
    ffprobe_path: str | None = None,
) -> ProbeInfo:
    """Одна проба файла с кэшем. Ошибки не кэшируются и не маскируются."""
    try:
        stat = os.stat(path)
    except OSError as ex:
        return ProbeInfo(path=os.path.abspath(path), ok=False, reason=f"файл недоступен: {ex}")
    if stat.st_size <= 0:
        return ProbeInfo(path=os.path.abspath(path), size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                         ok=False, reason="файл пуст")
    if cache is not None:
        cached = cache.get(path)
        if cached is not None:
            return cached
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        return ProbeInfo(path=os.path.abspath(path), size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                         ok=False, reason="проба отменена", cancelled=True)
    try:
        if probe_fn is not None:
            facts = probe_fn(path)
        else:
            from vo_core.validation import probe_media_file

            facts = probe_media_file(path, runner=runner, timeout=timeout, cancel=cancel,
                                     ffprobe_path=ffprobe_path)
    except Exception as ex:
        cancelled = bool(cancel is not None and getattr(cancel, "is_set", lambda: False)())
        return ProbeInfo(
            path=os.path.abspath(path), size=stat.st_size, mtime_ns=stat.st_mtime_ns,
            ok=False, reason="проба отменена" if cancelled else f"проба не удалась: {ex}",
            cancelled=cancelled,
        )
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        return ProbeInfo(path=os.path.abspath(path), size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                         ok=False, reason="проба отменена", cancelled=True)
    missing = []
    if not facts.format_name:
        missing.append("контейнер")
    if not facts.video_codec:
        missing.append("видеокодек")
    if not facts.width or not facts.height:
        missing.append("геометрия")
    if not facts.duration:
        missing.append("длительность")
    fps = parse_frame_rate(facts.avg_frame_rate) or parse_frame_rate(facts.r_frame_rate)
    total_frames = None
    if facts.nb_frames and facts.nb_frames > 0:
        total_frames = int(facts.nb_frames)
    elif fps and facts.duration:
        total_frames = int(round(fps * facts.duration))
    if missing:
        return ProbeInfo(
            path=os.path.abspath(path), size=stat.st_size, mtime_ns=stat.st_mtime_ns,
            ok=False, reason="недостаточно данных: " + ", ".join(missing),
            facts=facts, fps=fps, total_frames=total_frames,
        )
    info = ProbeInfo(
        path=os.path.abspath(path), size=stat.st_size, mtime_ns=stat.st_mtime_ns,
        ok=True, facts=facts, fps=fps, total_frames=total_frames,
    )
    if cache is not None:
        cache.put(info)
    return info


def probe_many(
    paths: Iterable[str],
    *,
    runner=None,
    cache: ProbeCache | None = None,
    on_progress: Callable[[int, int, ProbeInfo], None] | None = None,
    cancel=None,
    timeout: float = PROBE_TIMEOUT,
    probe_fn: Callable[[str], validation.MediaFacts] | None = None,
    ffprobe_path: str | None = None,
) -> list[ProbeInfo]:
    """Последовательно пробует файлы; отмена прекращает работу без фейковых данных."""
    items = list(paths)
    results = []
    for index, path in enumerate(items, start=1):
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            break
        info = probe_file(path, runner=runner, cache=cache, timeout=timeout, cancel=cancel,
                          probe_fn=probe_fn, ffprobe_path=ffprobe_path)
        results.append(info)
        if on_progress:
            on_progress(index, len(items), info)
    return results


# --- Предпросмотр очереди ----------------------------------------------------


@dataclass
class QueuePreparation:
    """Общий результат сканирования/фильтрации для очереди и предпросмотра."""

    folder: str
    plans: list[storage.OutputPlan] = field(default_factory=list)
    infos: dict[str, ProbeInfo] = field(default_factory=dict)
    selected_plans: list[storage.OutputPlan] = field(default_factory=list)
    summary: storage.JobSummary = field(default_factory=storage.JobSummary)
    total_found: int = 0
    planned_total: int = 0
    checked: int = 0
    cancelled: bool = False
    skip_reasons: dict[str, str] = field(default_factory=dict)
    config_error: str = ""
    scratch_leftovers: list[str] = field(default_factory=list)


SUPPORTED_EXTENSIONS = ('.mp4', '.avi', '.mkv', '.webm', '.m4v', '.flv')


def _iter_candidates(folder: str, allowed_exts=SUPPORTED_EXTENSIONS,
                     cancel=None, scratch_sink: list[str] | None = None,
                     output_dir: str | None = None):
    for dir_path, dirs, files in os.walk(folder):
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            return
        dirs[:] = [name for name in dirs if not storage.is_scratch_directory(name)]
        if output_dir:
            dirs[:] = [name for name in dirs if not (
                storage.is_inside(os.path.join(dir_path, name), output_dir)
                or (sys.platform.startswith("linux") and storage.is_same_file(
                    os.path.join(dir_path, name), output_dir)))]
        if sys.platform.startswith("linux"):
            dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(dir_path, name))]
        for filename in files:
            if cancel is not None and getattr(cancel, "is_set", lambda: False)():
                return
            if not filename.lower().endswith(allowed_exts):
                continue
            if storage.is_own_scratch(filename):
                if scratch_sink is not None:
                    scratch_sink.append(os.path.join(dir_path, filename))
                continue
            candidate = os.path.join(dir_path, filename)
            if not sys.platform.startswith("linux") or not os.path.islink(candidate):
                yield candidate


def prepare_queue(
    folder: str,
    suffix: str,
    *,
    height_filter: int = 0,
    codec_filter: str = "",
    min_bitrate: float = 0,
    max_bitrate: float = 0,
    runner=None,
    cache: ProbeCache | None = None,
    cancel=None,
    on_progress: Callable[[int, int], None] | None = None,
    probe_fn: Callable[[str], validation.MediaFacts] | None = None,
    ffprobe_path: str | None = None,
    output_dir: str | None = None,
) -> QueuePreparation:
    """Скан, одна проба на файл, единые фильтры очереди; без Tk и FFmpeg-кодирования."""
    cache = cache if cache is not None else ProbeCache()
    prep = QueuePreparation(folder=folder, total_found=0)
    if min_bitrate < 0 or max_bitrate < 0:
        prep.config_error = "Фильтры битрейта не могут быть отрицательными."
        return prep
    if min_bitrate > 0 and max_bitrate > 0 and min_bitrate > max_bitrate:
        prep.config_error = "Минимальный битрейт не может быть больше максимального."
        return prep
    if sys.platform.startswith("linux") and os.path.isdir(folder):
        # os.walk следует симлинку в корне, хотя не следует дочерним ссылкам.
        folder = os.path.realpath(folder)
    source_root = os.path.abspath(folder)
    if os.path.isfile(folder):
        source_root = os.path.dirname(source_root)
        if (not folder.lower().endswith(SUPPORTED_EXTENSIONS)
                or storage.is_own_scratch(folder)
                or (sys.platform.startswith("linux") and os.path.islink(folder))):
            prep.config_error = "Неподдерживаемый входной файл."
            return prep
        candidates = [os.path.abspath(folder)]
    elif os.path.isdir(folder):
        if output_dir and os.path.realpath(folder) == os.path.realpath(output_dir):
            prep.config_error = "Каталоги источника и назначения должны различаться."
            return prep
        candidates = sorted(_iter_candidates(folder, cancel=cancel,
                                             scratch_sink=prep.scratch_leftovers,
                                             output_dir=output_dir))
    else:
        prep.config_error = "Входной файл или каталог не найден."
        return prep
    prep.total_found = len(candidates)
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        prep.cancelled = True  # отмена во время обхода/планирования
        return prep
    prep.plans = storage.plan_outputs(candidates, suffix, cancel=cancel,
                                      source_root=source_root, output_dir=output_dir)
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        prep.cancelled = True  # отмена во время планирования путей
        prep.plans = []
        return prep
    skipped_plans = [plan for plan in prep.plans if not plan.ready]
    for plan in skipped_plans:
        if plan.status is storage.PlanStatus.CONFLICT:
            prep.summary.conflicts.append(plan.source)
            prep.skip_reasons[plan.source] = plan.reason or "конфликт назначения"
        elif plan.status in (storage.PlanStatus.INVALID, storage.PlanStatus.BLOCKED):
            prep.summary.failed.append(plan.source)  # не выдаём ошибку за «пропуск»
            prep.skip_reasons[plan.source] = plan.reason or "файл непригоден/назначение заблокировано"
        else:
            prep.summary.skipped.append(plan.source)
            prep.skip_reasons[plan.source] = plan.reason or "пропуск"
    ready_plans = [plan for plan in prep.plans if plan.ready]
    prep.planned_total = len(ready_plans)
    allowed_codecs = [c.strip().lower() for c in (codec_filter or "").split(",") if c.strip()]
    for plan in ready_plans:
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            prep.cancelled = True
            break
        prep.checked += 1
        if on_progress:
            on_progress(prep.checked, prep.planned_total)
        try:
            size = os.path.getsize(plan.source)
        except OSError:
            size = 0
        if 0 < size < 3000:  # Дешёвый фильтр размера не требует пробы
            prep.summary.skipped.append(plan.source)
            prep.skip_reasons[plan.source] = "размер меньше 3 КБ"
            continue
        info = probe_file(plan.source, runner=runner, cache=cache, cancel=cancel,
                          probe_fn=probe_fn, ffprobe_path=ffprobe_path)
        if info.cancelled or (cancel is not None and getattr(cancel, "is_set", lambda: False)()):
            prep.cancelled = True
            prep.checked -= 1
            break
        prep.infos[plan.source] = info
        if not info.ok:
            prep.summary.failed.append(plan.source)
            prep.skip_reasons[plan.source] = info.reason or "проба не удалась"
            prep.plans[prep.plans.index(plan)] = storage.OutputPlan(
                plan.source, plan.final, storage.PlanStatus.INVALID, info.reason or "проба не удалась",
                plan.suffix, plan.matched_suffix,
            )
            continue
        if info.height is None:
            prep.summary.skipped.append(plan.source)
            prep.skip_reasons[plan.source] = "не удалось определить высоту"
            continue
        if info.height < height_filter:
            prep.summary.skipped.append(plan.source)
            prep.skip_reasons[plan.source] = f"высота {info.height} меньше {height_filter}"
            continue
        if allowed_codecs:
            codec = (info.video_codec or "").lower()
            if codec not in allowed_codecs:
                prep.summary.skipped.append(plan.source)
                prep.skip_reasons[plan.source] = f"кодек {info.video_codec} не в списке"
                continue
        bitrate_mbps = (info.video_bitrate_bps / 1_000_000) if info.video_bitrate_bps else None
        if min_bitrate > 0 and (bitrate_mbps is None or bitrate_mbps < min_bitrate):
            prep.summary.skipped.append(plan.source)
            prep.skip_reasons[plan.source] = (
                "битрейт неизвестен" if bitrate_mbps is None else f"битрейт {bitrate_mbps} < {min_bitrate}"
            )
            continue
        if max_bitrate > 0 and (bitrate_mbps is None or bitrate_mbps > max_bitrate):
            prep.summary.skipped.append(plan.source)
            prep.skip_reasons[plan.source] = (
                "битрейт неизвестен" if bitrate_mbps is None else f"битрейт {bitrate_mbps} > {max_bitrate}"
            )
            continue
        prep.selected_plans.append(plan)
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        prep.cancelled = True  # Отмена после последней пробы не должна выглядеть ошибкой
    return prep


@dataclass(frozen=True)
class PreviewEntry:
    source: str
    final: str | None
    status: str
    reason: str = ""
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    size_bytes: int = 0
    estimate_known: bool = False
    estimate_bytes: int | None = None
    disk_ok: bool = True
    disk_reason: str = ""


@dataclass
class QueuePreview:
    folder: str
    entries: list[PreviewEntry] = field(default_factory=list)
    total_found: int = 0
    ready: int = 0
    conflicts: int = 0
    skipped: int = 0
    failed: int = 0
    blocked: int = 0
    estimate_known_bytes: int = 0
    estimate_unknown: int = 0
    disk_ok: bool = True
    disk_reason: str = ""
    cancelled: bool = False

    def counts_line(self) -> str:
        return (f"Файлов найдено: {self.total_found}; к конвертации: {self.ready}; "
                f"конфликтов: {self.conflicts}; пропущено: {self.skipped}; "
                f"ошибок: {self.failed}; заблокировано (диск/политика): {self.blocked}")

    def as_text(self, limit: int = 200) -> str:
        lines = [self.counts_line()]
        for entry in self.entries[:limit]:
            mark = {"ready": "OK", "conflict": "КОНФЛИКТ", "skipped": "ПРОПУСК",
                    "blocked": "БЛОК", "invalid": "ОШИБКА"}.get(entry.status, entry.status)
            size = f"{entry.size_bytes / (1024 * 1024):.1f} MB" if entry.size_bytes else "?"
            estimate = (f"~{entry.estimate_bytes / (1024 * 1024):.0f} MB"
                        if entry.estimate_known and entry.estimate_bytes else "размер ?")
            dims = f"{entry.width}x{entry.height}" if entry.width and entry.height else "—"
            lines.append(f"[{mark}] {os.path.basename(entry.source)} -> "
                         f"{os.path.basename(entry.final) if entry.final else '—'} | "
                         f"{dims} {entry.codec or '?'} | {size} -> {estimate}"
                         + (f" | {entry.reason}" if entry.reason else "")
                         + (f" | диск: {entry.disk_reason}" if not entry.disk_ok else ""))
        if len(self.entries) > limit:
            lines.append(f"… и ещё {len(self.entries) - limit}")
        return "\n".join(lines)


def build_preview(
    folder: str,
    plans: Sequence[storage.OutputPlan],
    infos: Sequence[ProbeInfo],
    *,
    skip_reasons: dict[str, str] | None = None,
    target_bitrate_mbps: int = 0,
    reserve_bytes: int = storage.DEFAULT_RESERVE_BYTES,
    free_space_getter: Callable[[str], int | None] | None = None,
    cancel=None,
    encoder: str | None = None,
) -> QueuePreview:
    """Строит предпросмотр теми же расчётами, что и отчёт/очередь."""
    info_by_source = {_norm(info.path): info for info in infos}
    skip_reasons = skip_reasons or {}
    preview = QueuePreview(folder=folder, total_found=len(plans))
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        preview.cancelled = True
        return preview
    linux = sys.platform.startswith("linux")
    free_by_volume = {}

    def pool(final):
        return (storage.destination_pool(os.path.dirname(final)) if linux
                else storage.split_drive(final))

    for plan in plans:
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            preview.cancelled = True
            return preview
        info = info_by_source.get(_norm(plan.source))
        status = plan.status.value
        reason = plan.reason
        if plan.status is storage.PlanStatus.ALREADY_TARGET:
            status, reason = "skipped", reason or "файл уже имеет целевой суффикс"
        elif plan.status is storage.PlanStatus.BLOCKED:
            status = "blocked"
        elif plan.status is storage.PlanStatus.INVALID:
            status = "invalid"
        if plan.status is storage.PlanStatus.READY and plan.source in skip_reasons:
            status = "skipped"
            reason = skip_reasons[plan.source]
        entry = PreviewEntry(
            source=plan.source, final=plan.final, status=status, reason=reason,
            width=info.width if info else None, height=info.height if info else None,
            codec=info.video_codec if info else None, size_bytes=info.size if info else 0,
        )
        if status == storage.PlanStatus.READY.value and plan.final and info and info.ok and encoder:
            policy_reason = media_encoders.stream_policy_reason(info.facts, plan.final, encoder)
            if policy_reason:
                entry = dataclasses.replace(
                    entry, status="blocked", reason=policy_reason,
                )
                status = "blocked"
        if status == storage.PlanStatus.READY.value and plan.final and info and info.ok:
            # Режим качества Linux не обещает размер из битрейта входа.
            effective = target_bitrate_mbps
            if linux and encoder and effective:
                effective, _ = media_encoders.choose_bitrate_for_source(
                    effective, info.height, info.video_bitrate_bps,
                    source_codec=info.video_codec, target_codec=encoder)
            estimate = storage.estimate_output_bytes(
                effective * 1_000_000 if effective else (None if linux else info.video_bitrate_bps),
                info.facts.audio_bitrates_bps if info.facts else (),
                info.duration,
                audio_streams=info.audio_streams,
            )
            entry = dataclasses.replace(entry, estimate_known=estimate.known,
                                        estimate_bytes=estimate.bytes_estimate)
            if estimate.known and estimate.bytes_estimate:
                preview.estimate_known_bytes += estimate.bytes_estimate
            elif not estimate.known:
                preview.estimate_unknown += 1
            volume = pool(plan.final)
            if volume not in free_by_volume:
                free_by_volume[volume] = (free_space_getter or storage.free_space_bytes)(os.path.dirname(plan.final))
            verdict = storage.preflight_space(
                os.path.dirname(plan.final), estimate, reserve_bytes=reserve_bytes,
                free_bytes=free_by_volume[volume],
            )
            if not verdict.ok:
                entry = dataclasses.replace(
                    entry, status="blocked", disk_ok=False,
                    disk_reason=verdict.reason,
                    reason=(entry.reason + "; " if entry.reason else "") + "недостаточно места",
                )
                preview.disk_ok = False
                preview.disk_reason = verdict.reason
        preview.entries.append(entry)
    # Суммарная оценка по тому: 10 файлов по 10 ГБ не должны выглядеть ready при 15 ГБ free.
    if cancel is not None and getattr(cancel, "is_set", lambda: False)():
        preview.cancelled = True
        return preview
    volume_estimates: dict[str, int] = {}
    for entry in preview.entries:
        if entry.status == storage.PlanStatus.READY.value and entry.disk_ok and entry.estimate_known and entry.final:
            volume = pool(entry.final)
            volume_estimates[volume] = volume_estimates.get(volume, 0) + int(entry.estimate_bytes or 0)
    blocked_volumes = set()
    for volume, total in volume_estimates.items():
        free = free_by_volume.get(volume)
        if free is not None and total + reserve_bytes > free:
            blocked_volumes.add(volume)
            preview.disk_ok = False
            preview.disk_reason = (f"суммарная оценка {total} + резерв {reserve_bytes} "
                                   f"превышает свободное место {free} на томе {volume}")
    if blocked_volumes:
        preview.entries = [
            dataclasses.replace(
                entry, status="blocked", disk_ok=False, disk_reason=preview.disk_reason,
                reason=(entry.reason + "; " if entry.reason else "") + "недостаточно места суммарно",
            ) if (entry.status == storage.PlanStatus.READY.value and entry.disk_ok and entry.final
                  and storage.split_drive(entry.final) in blocked_volumes) else entry
            for entry in preview.entries
        ]
    for entry in preview.entries:
        if entry.status == storage.PlanStatus.READY.value and entry.disk_ok:
            preview.ready += 1
        elif entry.status == storage.PlanStatus.CONFLICT.value:
            preview.conflicts += 1
        elif entry.status == "blocked":
            preview.blocked += 1
        elif entry.status == "invalid":
            preview.failed += 1
        else:
            preview.skipped += 1
    return preview
