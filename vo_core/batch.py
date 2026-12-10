"""Общий пакетный движок Tkinter/CLI. Импорт не создаёт GUI или файлов."""
from contextlib import ExitStack, nullcontext
import ctypes
import os
import sys
import threading
import time

from loguru import logger

if sys.platform == "win32":
    from vo_core import cleanup as output_cleanup
from vo_core import encoders as output_encoders
from vo_core import jobs as output_jobs
from vo_core import probe as output_probe
from vo_core import process as output_process
from vo_core import storage as output_storage
from vo_core import validation as output_validation

BATCH_NO_PROGRESS_TIMEOUT = 600.0  # Watchdog пакетного кодирования: 10 минут без прогресса
BATCH_FIRST_FRAME_TIMEOUT = 120.0  # Нет ни одного кадра — явная ошибка, а не бесконечные 0%

# --- Автоматический выбор уровня параллелизма (lp) кодека libsvtav1 по свободной оперативной памяти ---
# Замеры пикового потребления ОЗУ кодеком libsvtav1 (сборка ffmpeg N-118443): при авто-lp кодек строит очередь
# из ~110 картин-буферов и требует ~1,2 ГБ на 1 Мп разрешения, из-за чего падает с ошибкой -12 на 6K–8K.
# Ручной lp сокращает очередь буферов. Реальные замеры (без бенчмарка, с декодером HEVC 10-бит, пресет 6):
#   7680x3840 (29,5 Мп): lp=3 ~11,6 ГБ (замерено), авто (6) — падение с -12
#   6144x3072 (18,9 Мп): lp=1 ~5,3 ГБ, lp=2 ~6,0 ГБ, lp=3 ~11,1 ГБ (по модели), авто (6) — падение с -12
# Таблица задаёт потребность в МБ на 1 Мп разрешения для каждого lp; значения 1–3 подтверждены замерами,
# 4–6 — экстраполяция (на lp=4 наблюдалось аварийное падение ffmpeg 0xC0000005).
SVTAV1_RAM_MB_PER_MP = {1: 280, 2: 320, 3: 600, 4: 1100, 5: 1800, 6: 2400}  # МБ ОЗУ на 1 Мп разрешения по уровням параллелизма
SVTAV1_LP_MIN = 1  # Минимально допустимый lp (минимум ОЗУ, минимальная скорость)
SVTAV1_LP_MAX = 6  # Максимально допустимый lp при ручном вводе (совпадает с авто-поведением SVT-AV1 на 24-поточном CPU)
SVTAV1_LP_AUTO_MAX = 3  # Максимальный lp при автоматическом выборе: значения 4+ не измерялись и рискованны по ОЗУ
SVT_AV1_RAM_RESERVE_GB = 2.5  # Резерв ОЗУ под декодер ffmpeg, систему и другие запущенные программы
SVTAV1_RAM_SAFETY_FACTOR = 1.15  # Запас к оценке: реальный пик может превышать модель


def source_deletion_decision(outcome, source_bytes: int) -> tuple[bool, str]:
    """Можно ли удалять исходник после конвертации.

    Размер результата не сравнивается с исходником: для AV1→HEVC результат может
    быть больше, и это нормально. Удаление разрешено только после проверки
    (включая видеобитрейт с допуском) и успешной публикации.
    """
    if not outcome.ok or not getattr(outcome, "published", False):
        return False, "результат не проверен или не опубликован"
    if outcome.status != output_storage.STATUS_CONVERTED:
        return False, f"статус результата: {outcome.status}"
    if not outcome.size_bytes:
        return False, "размер результата неизвестен"
    return True, ""


def get_free_ram_gb():  # Функция определения объёма доступной физической оперативной памяти в ГБ
    """Возвращает доступную физическую память в ГБ или None, если определить не удалось."""
    try:
        if sys.platform == "win32":  # На Windows используем GlobalMemoryStatusEx через ctypes
            class MEMORYSTATUSEX(ctypes.Structure):  # Структура сведений о памяти системы
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            stat = MEMORYSTATUSEX()  # Создаём структуру для заполнения системой
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)  # Указываем размер структуры (обязательно)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # Запрашиваем сведения о памяти
                return stat.ullAvailPhys / (1024 ** 3)  # Доступная физическая память, переведённая в ГБ
            return None  # Не удалось получить сведения
        if sys.platform.startswith("linux"):  # На Linux читаем MemAvailable из /proc/meminfo
            with open("/proc/meminfo", "r", encoding="utf-8") as f:  # Открываем файл с информацией о памяти
                for line in f:  # Читаем построчно
                    if line.startswith("MemAvailable:"):  # Строка с доступной памятью
                        return int(line.split()[1]) / (1024 * 1024)  # Переводим килобайты в ГБ
            return None  # Нужная строка не найдена
    except Exception as ex:
        logger.warning(f"Не удалось определить объём свободной оперативной памяти: {ex}")  # Логируем ошибку
    return None  # Определить не удалось



def estimate_svtav1_ram_gb(megapixels, lp):  # Оценка пикового потребления ОЗУ кодеком libsvtav1 в ГБ
    """Оценивает потребление ОЗУ (ГБ) для заданного разрешения (Мп) и уровня параллелизма (lp)."""
    if not megapixels or megapixels <= 0:  # Разрешение неизвестно — берём консервативную оценку для 4K
        megapixels = 8.4  # Эквивалент 3840x2160
    mb_per_mp = SVTAV1_RAM_MB_PER_MP.get(lp, SVTAV1_RAM_MB_PER_MP[SVTAV1_LP_MAX])  # МБ на 1 Мп для данного lp
    return megapixels * mb_per_mp / 1024  # Переводим потребность из МБ в ГБ



def choose_svtav1_lp(megapixels):  # Автоматический выбор уровня параллелизма (lp) по разрешению и свободной ОЗУ
    """Подбирает максимальный lp (до 3), при котором оценка ОЗУ укладывается в доступную (быстрее — лучше)."""
    free_gb = get_free_ram_gb()  # Доступная физическая память
    if free_gb is None:  # Определить не удалось — берём безопасное среднее значение
        return 2  # lp=2 даёт ~0,16 ГБ на 1 Мп и работает на машинах от ~8 ГБ свободной памяти
    budget_gb = max(free_gb - SVT_AV1_RAM_RESERVE_GB, 0)  # Доступно кодировщику с учётом резерва
    for lp in range(SVTAV1_LP_AUTO_MAX, SVTAV1_LP_MIN - 1, -1):  # От большего lp (быстрее) к меньшему (меньше ОЗУ)
        if estimate_svtav1_ram_gb(megapixels, lp) * SVTAV1_RAM_SAFETY_FACTOR <= budget_gb:  # Оценка с запасом укладывается в бюджет
            return lp  # Выбираем этот уровень параллелизма
    return SVTAV1_LP_MIN  # Даже минимальный lp может не хватить — берём наименьший и предупреждаем позже



def preflight_memory_check(infos, encoder, lp_override=None):  # Оценка нехватки оперативной памяти до старта пакета
    """
    Оценивает пиковое потребление ОЗУ для отобранных файлов по уже собранным
    пробам (без повторного чтения медиа).

    Возвращает текст предупреждения для UI или None. Tk здесь не вызывается:
    работник задания публикует предупреждение событием.
    """
    if encoder != "libsvtav1":  # Оценка сделана для кодека libsvtav1
        return None
    max_mp = 0
    worst_file = None
    for info in infos:
        if info.width and info.height:
            mp = round(info.width * info.height / 1e6, 1)
            if mp > max_mp:
                max_mp = mp
                worst_file = info.path
    if worst_file is None:
        return None
    lp = lp_override or choose_svtav1_lp(max_mp)
    need_gb = estimate_svtav1_ram_gb(max_mp, lp)
    free_gb = get_free_ram_gb()
    logger.info(f"Пре-флайт ОЗУ: макс. разрешение {max_mp} Мп ({os.path.basename(worst_file)}), lp={lp}, "
                f"требуется ~{need_gb:.1f} ГБ, свободно {('неизвестно' if free_gb is None else f'{free_gb:.1f} ГБ')}")
    if free_gb is not None and need_gb * SVTAV1_RAM_SAFETY_FACTOR > max(free_gb - SVT_AV1_RAM_RESERVE_GB, 0):
        text = (f"libsvtav1 при разрешении до {max_mp} Мп требует ~{need_gb:.1f} ГБ ОЗУ (lp={lp}), "
                f"свободно ~{free_gb:.1f} ГБ.\n"
                f"Кодирование может завершаться ошибкой «-12 / не хватило памяти».\n"
                f"Закройте лишние программы или задайте меньший LP в поле «LP SVT».")
        logger.warning(f"Пре-флайт ОЗУ: {text}")
        return text
    return None



def output_suffix_for_encoder(encoder):  # Определяет суффикс выходного файла по выбранному кодеку
    if encoder == "libx264":
        return "_x264"
    if encoder == "libx265" or (isinstance(encoder, str) and encoder.startswith("hevc_")):
        return "_hevc"
    return "_av1"



def is_hevc_encoder(encoder):  # Проверяет, относится ли кодек к семейству HEVC
    return encoder == "libx265" or (isinstance(encoder, str) and encoder.startswith("hevc_"))



def convert_file(ctx, runner, file_path, preset, crf, encoder, plan=None, svtav1_lp=None, bitrate=0,
                 source_facts=None, *, tools, gate, output_dir=None, gpu_binding=None,
                 reserve_check=None, publish_lock=None):  # Конвертация одного видеофайла во временный рабочий файл
    """
    Конвертирует один файл через FFmpeg под управлением ProcessRunner.

    Не трогает Tk: прогресс и предупреждения публикуются событиями в очередь
    задания. Перед публикацией результат проверяется ffprobe-политикой;
    публикация — переименованием без замены через PublishGate. Исходник не
    изменяется и не удаляется, чужой результат не перезаписывается.
    Возвращает ``EncodeResult``.
    """
    def emit(kind, **payload):
        ctx.emit(output_jobs.PHASE_ENCODING, kind=kind, source=file_path,
                 gpu_uuid=gpu_binding.uuid if gpu_binding else None, **payload)

    ffmpeg_path, ffprobe_path = tools.ffmpeg, tools.ffprobe
    if plan is None:  # Обычно план приходит из очереди; отдельный вызов тоже допустим
        plan = output_storage.plan_output(file_path, output_suffix_for_encoder(encoder), output_dir=output_dir)
    if not plan.ready or not plan.final:  # Конфликт/готовый файл: ничего не пишем и не удаляем
        logger.error(f"Файл {file_path} не будет конвертирован: {plan.reason or plan.status.value}")
        if plan.status is output_storage.PlanStatus.CONFLICT:
            outcome_status = output_storage.STATUS_CONFLICT
        elif plan.status in (
            output_storage.PlanStatus.ALREADY_TARGET,
            output_storage.PlanStatus.BLOCKED,
            output_storage.PlanStatus.INVALID,
        ):
            outcome_status = output_storage.STATUS_SKIPPED
        else:
            outcome_status = output_storage.STATUS_FAILED
        return output_storage.EncodeResult(
            False, reason=f"план не готов: {plan.reason or plan.status.value}", status=outcome_status
        )
    output_file = plan.final  # Финальное имя: FFmpeg пишет не сюда
    # Ожидания результата строятся по исходнику до запуска FFmpeg: если исходник
    # не читается, кодировать и публиковать нельзя (fail-closed). Проба из очереди
    # переиспользуется: один файл читается один раз за задание.
    bitrate_val = 0
    bitrate_reason = "quality"
    try:
        if source_facts is None:
            source_facts = output_validation.probe_media_file(
                file_path, runner=runner, cancel=ctx.cancel, ffprobe_path=ffprobe_path or None)
        if bitrate and is_hevc_encoder(encoder):
            height_for_bitrate = getattr(source_facts, "height", None)
            source_bps = getattr(source_facts, "video_bitrate_bps", None)
            source_codec = getattr(source_facts, "video_codec", "") or ""
            bitrate_val, bitrate_reason = output_encoders.choose_bitrate_for_source(
                bitrate, height_for_bitrate, source_bps,
                source_codec=source_codec, target_codec=encoder)
            logger.info(
                f"Битрейт {file_path}: база {int(bitrate)} Мбит/с для "
                f"{output_encoders.REFERENCE_BITRATE_HEIGHT}p -> {bitrate_val} Мбит/с "
                f"при высоте {height_for_bitrate or 'неизвестна'}, исходный кодек "
                f"{source_codec or '?'}, источник "
                f"{(source_bps / 1_000_000 if source_bps else 'неизвестен')} Мбит/с, "
                f"решение: {bitrate_reason}"
            )
            if bitrate_reason == "av1_uplift":
                emit("status", text=f"AV1→{encoder}: к исходному битрейту +20 %, "
                                    f"итог {bitrate_val} Мбит/с")
            elif bitrate_reason == "av1_ceiling":
                emit("status", text=f"AV1→{encoder}: +20 % упирается в потолок, "
                                    f"итог {bitrate_val} Мбит/с")
            elif bitrate_reason == "source":
                emit("status", text=f"Целевой битрейт снижен до исходного: "
                                    f"{bitrate_val} Мбит/с (чтобы не раздувать файл)")
            else:
                emit("status", text=f"Битрейт для текущего кадра: {bitrate_val} Мбит/с "
                                    f"(потолок {int(bitrate)} для 3840p)")
        emit("target", encoder=encoder, bitrate_mbps=bitrate_val,
             capped=(bitrate_reason == "source"),
             note=("AV1 +20%" if bitrate_reason == "av1_uplift" else
                   "потолок" if bitrate_reason == "av1_ceiling" else ""))
        expected_media = output_validation.expected_from_source(
            source_facts, encoder,
            target_bitrate_bps=bitrate_val * 1_000_000 if bitrate_val else None)
    except Exception as ex:
        logger.error(f"Не удалось проверить исходник {file_path}: {ex}")
        return output_storage.EncodeResult(False, reason=f"не удалось проверить исходник: {ex}")
    policy_error = output_encoders.stream_policy_reason(source_facts, output_file, encoder)
    if policy_error:
        logger.error(f"Политика потоков/контейнера для {file_path}: {policy_error}")
        return output_storage.EncodeResult(False, reason=f"политика потоков: {policy_error}")

    # Linux does not reserve the unscaled ceiling for every low-resolution input.
    target_bps = int(bitrate) * 1_000_000 if bitrate else None
    linux = sys.platform.startswith("linux")
    if linux and bitrate and is_hevc_encoder(encoder):
        target_mbps, _ = output_encoders.choose_bitrate_for_source(
            bitrate, source_facts.height, source_facts.video_bitrate_bps,
            source_codec=source_facts.video_codec, target_codec=encoder)
        target_bps = target_mbps * 1_000_000
    estimate = output_storage.estimate_output_bytes(
        video_bitrate_bps=target_bps or (None if linux else source_facts.video_bitrate_bps),
        audio_bitrates_bps=source_facts.audio_bitrates_bps,
        duration_s=source_facts.duration,
        audio_streams=source_facts.audio_streams,
    )
    if not estimate.known:  # Неизвестный размер: требуем резерв и следим за ростом
        warning = f"Оценка размера результата для {file_path} неизвестна: {estimate.reason}"
        logger.warning(warning)
        emit("warning", message=warning)
    ownership = ExitStack()
    owned_scratch = None
    destination = None
    scratch_fds = ()
    try:
        if linux:
            if not output_dir:
                raise ValueError("в Linux требуется отдельный каталог назначения")
            destination = ownership.enter_context(output_storage.open_linux_destination(
                output_file, output_dir=output_dir, create=True))
            free = destination.free_bytes()
            space = output_storage.preflight_space(os.path.dirname(output_file), estimate,
                                                    free_bytes=free)
        else:
            space = output_storage.preflight_space(os.path.dirname(output_file), estimate)
        if not space.ok:
            ownership.close()
            logger.error(f"Недостаточно места для {file_path}: {space.reason}")
            emit("warning", message=f"Недостаточно места для {os.path.basename(file_path)}: {space.reason}")
            return output_storage.EncodeResult(False, reason=f"недостаточно места: {space.reason}",
                                                block_volume=True)
        if linux:
            owned_scratch = ownership.enter_context(destination.create_scratch())
            scratch_file, scratch_fds = owned_scratch.writer_target()
        else:
            scratch_file = output_storage.scratch_path(output_file)
    except Exception as ex:
        ownership.close()
        logger.error(f"Не удалось подготовить рабочий файл для {file_path}: {ex}")
        return output_storage.EncodeResult(False, reason=f"не удалось подготовить рабочий файл: {ex}")
    monitor = output_storage.DiskMonitor(
        estimate, free_bytes_getter=(lambda _path: destination.free_bytes()) if destination else None)
    if reserve_check is not None and not reserve_check(destination, scratch_file):
        ownership.close()
        return output_storage.EncodeResult(False, reason="общий резерв тома исчерпан", block_volume=True)
    keep_scratch = False  # Windows оставляет валидный, но не опубликованный результат для ручной обработки.

    def _execute():
        nonlocal keep_scratch
        # Разрешение нужно для выбора уровня параллелизма SVT-AV1; берём из пробы.
        video_megapixels = None
        if source_facts.width and source_facts.height:
            video_megapixels = round(source_facts.width * source_facts.height / 1e6, 1)

        # Уровень параллелизма SVT-AV1: явно переданный, затем ручной из GUI, иначе авто по свободной ОЗУ
        if svtav1_lp:
            resolved_lp = int(svtav1_lp)
        else:
            resolved_lp = choose_svtav1_lp(video_megapixels)
        if encoder == "libsvtav1":
            logger.info(f"SVT-AV1: lp={resolved_lp}, разрешение "
                        f"{video_megapixels if video_megapixels else '?'} Мп, оценка ОЗУ "
                        f"{estimate_svtav1_ram_gb(video_megapixels, resolved_lp):.1f} ГБ, "
                        f"свободно {('неизвестно' if get_free_ram_gb() is None else f'{get_free_ram_gb():.1f} ГБ')}")

        total_frames_holder: list[int | None] = [None]  # Общее число кадров, если оценка удалась
        initial_total_frames = None
        avg_fps = (output_probe.parse_frame_rate(source_facts.avg_frame_rate)
                   or output_probe.parse_frame_rate(source_facts.r_frame_rate))
        if source_facts.nb_frames and source_facts.nb_frames > 0:
            initial_total_frames = int(source_facts.nb_frames)
        elif avg_fps and source_facts.duration:
            initial_total_frames = int(round(avg_fps * source_facts.duration))
        elif source_facts.duration:
            initial_total_frames = int(source_facts.duration * 30)
        total_frames_holder[0] = initial_total_frames
        emit("metrics", fps=None, frames=0, total_frames=initial_total_frames)

        # Единый builder: проверенные presets/качество, все аудио/субтитры, без resize.
        try:
            cmd = list(output_encoders.build_ffmpeg_command(
                tools, file_path, scratch_file,
                encoder=encoder, preset=preset, crf=crf,
                bitrate_mbps=bitrate_val, svtav1_lp=resolved_lp,
                strict_unofficial=bool(source_facts.side_data_types),
                color_metadata=(source_facts.color_primaries, source_facts.color_transfer,
                                source_facts.color_space),
                **({"gpu_binding": gpu_binding} if gpu_binding is not None else {}),
            ))
        except (output_encoders.EncoderError, output_encoders.ToolError) as ex:
            logger.error(f"Профиль {encoder} не запускается для {file_path}: {ex}")
            return output_storage.EncodeResult(False, reason=f"профиль энкодера: {ex}")
        logger.info(f"Начало конвертации файла: {file_path}")
        logger.debug(f"Команда конвертации: {' '.join(cmd)}")

        last_disk_check = [time.monotonic()]
        disk_stop = [""]
        last_frame_holder = [0]
        encode_started = time.monotonic()
        first_frame_seen = [False]
        zero_frame_warned = [False]

        def on_progress(frames, fps):
            last_frame_holder[0] = int(frames)
            if frames and not first_frame_seen[0]:
                first_frame_seen[0] = True
                logger.info(f"Первый кадр получен: {file_path} (frame={frames})")
                emit("status", text="FFmpeg выдал первый кадр, кодирование пошло.")
            total = total_frames_holder[0]
            eta = None
            if fps and frames and total and fps > 0:
                eta = round((total - frames) / fps)
            percent = None
            if total and total > 0:
                percent = min(max(frames / total * 100, 0.0), 100.0)
            emit("metrics", fps=fps, frames=frames, total_frames=total, eta=eta)
            if percent is not None:
                emit("file_progress", percent=percent)

        def on_tick():
            now = time.monotonic()
            if last_frame_holder[0] <= 0:
                waited = now - encode_started
                if waited >= BATCH_FIRST_FRAME_TIMEOUT:
                    logger.error(f"Нет первого кадра за {waited:.0f} с: {file_path}")
                    emit("warning", message="FFmpeg не выдал ни одного кадра за "
                         f"{BATCH_FIRST_FRAME_TIMEOUT:.0f} с; кодирование остановлено. "
                         "Проверьте диск/драйвер/антивирус и повторите.")
                    return (f"нет первого кадра за {BATCH_FIRST_FRAME_TIMEOUT:.0f} с; "
                            "возможно, завис декодер/NVENC или диск не отвечает")
                if waited >= 30 and not zero_frame_warned[0]:
                    zero_frame_warned[0] = True
                    logger.warning(f"FFmpeg запущен, но первых кадров нет {waited:.0f} с: {file_path}")
                    emit("status", text=f"FFmpeg запущен, первых кадров нет {waited:.0f} с "
                                        "(идёт чтение/инициализация)")
            if now - last_disk_check[0] < output_storage.DISK_CHECK_INTERVAL_SECONDS:
                return None
            last_disk_check[0] = now
            if destination is not None:
                try:
                    owned_scratch.observe_writer()
                    disk_check = monitor.check(os.path.dirname(output_file), scratch_file)
                    if reserve_check is not None and not reserve_check(destination, scratch_file):
                        return "disk: общий резерв тома исчерпан"
                except (OSError, ValueError, output_storage.StorageError) as ex:
                    if reserve_check is not None:
                        reserve_check(destination, scratch_file)
                    return f"disk: назначение недоступно ({ex})"
            else:
                disk_check = monitor.check(os.path.dirname(output_file), scratch_file)
            if disk_check.growth_warning:
                logger.warning(f"{file_path}: {disk_check.growth_warning}")
            if not disk_check.ok:
                disk_stop[0] = disk_check.reason
                logger.error(f"Кодирование {file_path} остановлено: {disk_check.reason}")
                return f"disk: {disk_check.reason}"
            return None

        request = output_process.ProcessRequest(
            argv=tuple(cmd),
            no_progress_timeout=BATCH_NO_PROGRESS_TIMEOUT,
            stderr_limit_bytes=128 * 1024,
            tick_interval=0.25,
            stop_grace_seconds=2.0,
            env=gpu_binding.env if gpu_binding is not None else None,
            pass_fds=scratch_fds,
        )
        result = runner.run(request, cancel=ctx.cancel, on_progress=on_progress, on_tick=on_tick)
        if result.cancelled or result.timed_out or result.stopped_reason:
            tail = [line.strip() for line in (result.stderr_tail or "").splitlines()
                    if line.strip()][-6:]
            if tail:
                logger.warning("FFmpeg stderr (последние строки): " + " | ".join(tail))
        if result.job_error and not result.kill_on_close:
            logger.warning(f"Job Object недоступен для {file_path}: {result.job_error}; "
                           f"закрытие приложения может не завершить дочерний процесс")
        emit("metrics", fps=None, frames=result.frames, total_frames=total_frames_holder[0], eta=None)
        if result.cancelled:
            logger.info(f"Конвертация {file_path} отменена до публикации")
            return output_storage.EncodeResult(
                False, reason="остановлено до публикации", scratch_path=scratch_file,
                status=output_storage.STATUS_CANCELLED,
            )
        if result.start_error:
            logger.error(f"Не удалось запустить FFmpeg для {file_path}: {result.start_error}")
            return output_storage.EncodeResult(False, reason=result.start_error, scratch_path=scratch_file)
        if result.timed_out or result.stopped_reason:
            reason = result.stopped_reason or "превышено время без прогресса"
            block_volume = reason.startswith("disk:")
            if block_volume:
                reason = "остановлено из-за нехватки места: " + reason[len("disk:"):].strip()
            logger.error(f"Конвертация {file_path} остановлена: {reason}")
            return output_storage.EncodeResult(
                False, reason=reason, scratch_path=scratch_file,
                status=output_storage.STATUS_FAILED, block_volume=block_volume,
            )
        rc = result.normalized_rc
        if rc == 0:  # Процесс завершился успешно — проверяем результат и публикуем без замены
            if not os.path.isfile(scratch_file) or os.path.getsize(scratch_file) <= 0:
                logger.error(f"FFmpeg вернул rc=0, но рабочий файл отсутствует или пуст: {scratch_file}")
                return output_storage.EncodeResult(
                    False, reason="FFmpeg вернул rc=0, но рабочий файл пуст или отсутствует", scratch_path=scratch_file
                )
            check_path, check_fds = (owned_scratch.reader_target() if owned_scratch is not None
                                      else (scratch_file, ()))
            verdict = output_validation.validate_output(
                check_path, expected_media, runner=runner, cancel=ctx.cancel,
                ffprobe_path=ffprobe_path or None, ffmpeg_path=ffmpeg_path or None,
                **({"pass_fds": check_fds} if check_fds else {}),
            )
            if ctx.cancelled:
                return output_storage.EncodeResult(False, reason="остановлено при проверке",
                                                    status=output_storage.STATUS_CANCELLED)
            if not verdict.ok:
                logger.error(f"Результат {file_path} не прошёл проверку: {verdict.reason}")
                return output_storage.EncodeResult(False, reason=verdict.reason, scratch_path=scratch_file)
            with publish_lock if publish_lock is not None else nullcontext():
                if reserve_check is not None and not reserve_check(destination, scratch_file):
                    return output_storage.EncodeResult(False, reason="общий резерв тома исчерпан",
                                                        block_volume=True)
                if gate is not None and not gate.acquire_publish():
                    logger.info(f"Отмена опередила публикацию {file_path}: результат не публикуется")
                    return output_storage.EncodeResult(
                        False, reason="остановлено до публикации", scratch_path=scratch_file,
                        status=output_storage.STATUS_CANCELLED,
                    )
                try:
                    published = output_storage.publish_no_replace(
                        owned_scratch.path if owned_scratch is not None else scratch_file, output_file,
                        **({"owned_scratch": owned_scratch} if owned_scratch is not None else {}))
                finally:
                    if gate is not None:
                        gate.release()
            if published.ok:
                size_bytes = os.path.getsize(output_file) if os.path.isfile(output_file) else 0
                emit("file_progress", percent=100.0)  # Файл дошёл до 100% и опубликован
                logger.info(f"Конвертация завершена и опубликована: {file_path} -> {output_file} ({size_bytes} байт)")
                return output_storage.EncodeResult(
                    True, actual_path=published.final, size_bytes=size_bytes,
                    published=True, published_path=published.final,
                    status=output_storage.STATUS_CONVERTED,
                )
            if linux:
                return output_storage.EncodeResult(
                    False, reason=published.reason,
                    status=(output_storage.STATUS_CONFLICT if published.conflict
                            else output_storage.STATUS_FAILED))
            keep_scratch = True  # Валидный результат, но не опубликован — оставляем, чужой файл не трогаем
            logger.error(f"Результат {file_path} не опубликован: {published.reason}. "
                         f"Готовый файл оставлен как {scratch_file}")
            return output_storage.EncodeResult(
                False, reason=f"{published.reason}; готовый рабочий файл оставлен: {scratch_file}",
                scratch_path=scratch_file, status=output_storage.STATUS_CONFLICT,
            )
        # Код -12 означает ENOMEM и разрешает повтор с меньшим LP;
        # 0xC0000005 диагностируется отдельно и не выдаётся за нехватку памяти.
        retry_lp = (output_encoders.svtav1_retry_lp(encoder, rc, resolved_lp, ctx.cancelled)
                    if sys.platform == "win32" else None)
        if retry_lp is not None:
            logger.warning(f"libsvtav1: не хватило памяти при lp={resolved_lp} (код {rc}); повтор с lp={retry_lp}")
            output_storage.discard_scratch(scratch_file)
            keep_scratch = True  # finally не должен трогать уже удалённый scratch
            return convert_file(ctx, runner, file_path, preset, crf, encoder, plan=plan,
                                svtav1_lp=retry_lp, bitrate=bitrate, source_facts=source_facts,
                                tools=tools, gate=gate, output_dir=output_dir, gpu_binding=gpu_binding,
                                reserve_check=reserve_check)
        if sys.platform == "win32" and encoder == "libsvtav1" and rc in (-12, -1073741819) and ctx.cancelled:
            output_storage.discard_scratch(scratch_file)
            keep_scratch = True
            return output_storage.EncodeResult(
                False, reason="остановлено до повтора после нехватки памяти",
                status=output_storage.STATUS_CANCELLED,
            )
        enospc = ("no space left on device" in result.stderr_tail.casefold() or
                  (sys.platform == "win32" and rc == -28))
        block_volume = enospc
        if enospc:
            reason = "нет места на диске (диск заполнен)"
        elif rc == -1073741818:
            reason = ("сбой ввода-вывода/страницы (0xC0000006 / STATUS_IN_PAGE_ERROR); "
                      "проверьте диск с исходником, кабель/питание и драйвер; "
                      "после устранения запустите файл заново")
        elif rc == -1073741819:
            reason = ("аварийное завершение FFmpeg (0xC0000005 / access violation); "
                      "это отдельный сбой, не обязательно ENOMEM — смотрите stderr и LP")
        elif sys.platform == "win32" and rc == -12:
            reason = (f"не хватило оперативной памяти (SVT-AV1: требуется ~"
                      f"{estimate_svtav1_ram_gb(video_megapixels, resolved_lp):.1f} ГБ при lp={resolved_lp}; "
                      f"освободите память или уменьшите LP)")
        elif linux and rc is not None and rc < 0:
            reason = f"FFmpeg завершён сигналом {-rc}"
        else:
            reason = f"код возврата {rc}"
        stderr_tail = result.stderr_tail[-4000:]
        logger.error(f"Ошибка конвертации файла {file_path} ({reason}); кадры={result.frames}, "
                     f"stderr={'(усечён)' if result.stderr_truncated else ''}\n{stderr_tail}")
        return output_storage.EncodeResult(
            False, reason=reason, scratch_path=scratch_file,
            status=output_storage.STATUS_FAILED, block_volume=block_volume,
        )

    try:
        return _execute()
    finally:
        ownership.close()
        if owned_scratch is not None and owned_scratch.cleanup_error:
            message = f"Рабочий файл оставлен для проверки: {owned_scratch.path}: {owned_scratch.cleanup_error}"
            logger.warning(message)
            emit("warning", message=message)
        if not linux and not keep_scratch:  # Очищаем только собственный рабочий файл; исходник и чужой результат не трогаем
            output_storage.discard_scratch(scratch_file)



def truncate_filename(filename, max_length=30):  # Функция для усечения длинных имен файлов, если они превышают заданную длину
    if len(filename) > max_length:  # Если длина имени файла превышает max_length
        return "..." + filename[-(max_length-3):]  # Возвращается усеченное имя файла с ведущими многоточиями
    return filename  # Если имя файла не превышает max_length, возвращается оно без изменений



def conversion_worker(ctx, runner, *, tools, gate, bindings=(), preflight=None):  # Фоновый работник задания без Tk: скан, фильтры, кодирование, сводка
    """
    Выполняет одно задание: сканирует папку, планирует результаты, фильтрует,
    кодирует/публикует по одному файлу и публикует события задания.

    Не трогает Tk: все обновления интерфейса идут через очередь контроллера.
    """
    spec = ctx.spec
    folder = spec.folder
    preset = spec.preset
    crf = spec.crf
    height_filter = spec.height_filter
    encoder = spec.encoder
    bitrate = spec.bitrate
    cleanup_source = spec.cleanup_source and sys.platform == "win32"
    summary = output_storage.JobSummary()
    codec_filter = spec.codec_filter
    min_bitrate = spec.min_bitrate
    max_bitrate = spec.max_bitrate

    def emit(phase, kind, **payload):
        if kind == "summary":
            payload.update(converted=len(summary.converted), skipped=len(summary.skipped),
                           conflict=len(summary.conflicts), failed=len(summary.failed),
                           cancelled=len(summary.cancelled))
        ctx.emit(phase, kind=kind, **payload)

    logger.info(f"Запуск конвертации для папки: {folder}")
    cache = output_probe.ProbeCache()  # Одна проба на файл за задание

    def scan_progress(checked, total):
        emit(output_jobs.PHASE_SCANNING, "status", text=f"Проверка файлов: {checked}/{total}")

    prep = output_probe.prepare_queue(
        folder,
        output_suffix_for_encoder(encoder),
        height_filter=height_filter,
        codec_filter=codec_filter,
        min_bitrate=min_bitrate,
        max_bitrate=max_bitrate,
        runner=runner,
        cache=cache,
        cancel=ctx.cancel,
        on_progress=scan_progress,
        ffprobe_path=tools.ffprobe,
        output_dir=spec.output_dir or None,
    )
    summary = prep.summary
    if prep.config_error:  # min>max/отрицательные значения не должны выглядеть пустой папкой
        summary.failed.append(folder)
        emit(output_jobs.PHASE_SCANNING, "summary", title="Ошибка очереди",
             message=prep.config_error, severity="warning")
        return summary
    if prep.scratch_leftovers:
        logger.warning(f"Найдены остатки рабочих файлов .vo-… ({len(prep.scratch_leftovers)}); "
                       f"они не удаляются автоматически и пропущены при сканировании.")
    total_found = prep.total_found
    plans = prep.plans
    skipped_plans = [plan for plan in plans if not plan.ready]
    summary = prep.summary
    selected_plans = prep.selected_plans
    total_files = len(selected_plans)
    failed_details = []  # Причины ошибок/конфликтов/блокировок для честного отчёта
    for plan in skipped_plans:
        if plan.status in (
            output_storage.PlanStatus.CONFLICT,
            output_storage.PlanStatus.INVALID,
            output_storage.PlanStatus.BLOCKED,
        ):
            failed_details.append(
                f"{truncate_filename(os.path.basename(plan.source), 60)}: {plan.reason or plan.status.value}"
            )
        logger.info(f"Файл {plan.source} пропущен при планировании: {plan.reason}")
    source_info_map = {
        source: (info.video_codec,
                 round(info.video_bitrate_bps / 1_000_000, 2) if info.video_bitrate_bps else None)
        for source, info in prep.infos.items() if info.ok
    }
    logger.info(f"Найдено {total_found} видео файлов; пригодно после планирования: {prep.planned_total}; "
                f"отобрано после фильтров: {total_files}")
    if prep.cancelled or ctx.cancelled:
        summary.cancelled.extend(plan.source for plan in selected_plans)
        emit(output_jobs.PHASE_SCANNING, "status", text="Сканирование отменено.")
        emit(output_jobs.PHASE_SCANNING, "summary", title="Остановлено",
             message=f"Сканирование остановлено.\n\n{summary.summary_line()}\n", severity="warning")
        return summary

    if total_files > 0:
        infos = [prep.infos[plan.source] for plan in selected_plans if plan.source in prep.infos]
        memory_warning = preflight_memory_check(infos, encoder, lp_override=spec.svtav1_lp)
        if memory_warning:
            emit(output_jobs.PHASE_SCANNING, "warning", message=memory_warning)

    if total_files == 0:
        detail_list = "\n".join(failed_details[:10])
        if summary.failed:
            empty_text = (f"Завершено с ошибками: ошибок {len(summary.failed)}, "
                          f"конфликтов {len(summary.conflicts)}, пропущено {len(summary.skipped)} "
                          f"из {total_found} найденных файлов.\n\n"
                          f"Проблемные файлы:\n{detail_list or '—'}\n\n"
                          f"Подробности — в логе (logs/).")
            emit(output_jobs.PHASE_SCANNING, "status", text="Завершено с ошибками.")
            emit(output_jobs.PHASE_SCANNING, "summary", title="Завершено с ошибками",
                 message=empty_text, severity="warning", failed=len(summary.failed))
        elif summary.conflicts:
            empty_text = (f"Конвертировать нечего: конфликтов {len(summary.conflicts)} "
                          f"из {total_found} найденных файлов.\n\n"
                          f"Проблемные файлы:\n{detail_list or '—'}")
            emit(output_jobs.PHASE_SCANNING, "status", text="Конвертировать нечего.")
            emit(output_jobs.PHASE_SCANNING, "summary", title="Нет пригодных файлов",
                 message=empty_text, severity="warning", failed=0,
                 status_text="Конвертировать нечего: конфликты.")
        else:
            # Файлы могут быть, но все отсеяны фильтрами/уже сконвертированы:
            # «Нет файлов» допустимо только для действительно пустой выборки.
            reasons: list[str] = []
            selected_sources = {plan.source for plan in selected_plans}
            for plan in plans:
                if plan.source in selected_sources:
                    continue
                reason = (prep.skip_reasons.get(plan.source) or plan.reason
                          or plan.status.value)
                if reason:
                    reasons.append(f"{truncate_filename(os.path.basename(plan.source), 60)}: {reason}")
                    logger.info(f"Файл {plan.source} не отобран: {reason}")
            if total_found == 0:
                empty_text = ("Нет файлов для конвертации: папка пуста или не содержит "
                              "поддерживаемых видео.")
                title = "Информация"
                status_text = "Нет файлов."
            else:
                shown = "\n".join(reasons[:10]) or "причины записаны в лог"
                empty_text = (f"Конвертировать нечего: 0 из {total_found} найденных файлов "
                              f"прошли фильтры или уже сконвертированы.\n\n"
                              f"Причины:\n{shown}\n\n"
                              f"Подробности — в логе (logs/).")
                title = "Нет пригодных файлов"
                status_text = "Нет файлов после фильтров."
            emit(output_jobs.PHASE_SCANNING, "status", text=status_text)
            emit(output_jobs.PHASE_SCANNING, "summary", title=title,
                 message=empty_text, severity="info", status_text=status_text)
        return summary

    if preflight is not None:
        try:
            preflight(prep)
        except Exception as ex:
            if ctx.cancelled:
                summary.cancelled.extend(plan.source for plan in selected_plans)
            else:
                summary.failed.extend(plan.source for plan in selected_plans)
            emit(output_jobs.PHASE_SCANNING, "summary", title="Проверка энкодера",
                 message=str(ex), severity="warning")
            return summary
    if len(bindings) > 1:
        from vo_core import scheduler

        if (not sys.platform.startswith("linux") or encoder != "hevc_nvenc"
                or not spec.output_dir or gate is None
                or len(bindings) > 3 or len({item.uuid for item in bindings}) != len(bindings)):
            raise ValueError("Некорректная конфигурация параллельных GPU.")
        budget = scheduler.DiskBudget(spec.output_dir)
        publish_lock = threading.Lock()
        items = []
        for plan in selected_plans:
            facts = prep.infos[plan.source].facts
            target, _ = output_encoders.choose_bitrate_for_source(
                bitrate, facts.height, facts.video_bitrate_bps,
                source_codec=facts.video_codec, target_codec=encoder) if bitrate else (0, "quality")
            estimate = output_storage.estimate_output_bytes(
                video_bitrate_bps=(target * 1_000_000 if target else None),
                audio_bitrates_bps=facts.audio_bitrates_bps, duration_s=facts.duration,
                audio_streams=facts.audio_streams)
            items.append(scheduler.WorkItem(plan, estimate))
        completed_count = 0

        def start(item, binding):
            source = item.plan.source
            emit(output_jobs.PHASE_ENCODING, "file_start", source=source,
                 name=truncate_filename(os.path.basename(source)), gpu_uuid=binding.uuid)

        def run(item, binding):
            source = item.plan.source
            gpu_runner = output_process.ProcessRunner(job_name=f"gpu-{binding.uuid[-8:]}")
            try:
                return convert_file(
                    ctx, gpu_runner, source, preset, crf, encoder, plan=item.plan,
                    svtav1_lp=spec.svtav1_lp, bitrate=bitrate, source_facts=prep.infos[source].facts,
                    tools=tools, gate=gate, output_dir=spec.output_dir, gpu_binding=binding,
                    reserve_check=lambda dest, scratch: budget.observe(source, dest, scratch),
                    publish_lock=publish_lock)
            finally:
                gpu_runner.close()

        def finish(item, binding, outcome):
            nonlocal completed_count
            source = item.plan.source
            summary.record(source, prep.infos[source].size or 0, outcome)
            completed_count += 1
            if not outcome.ok:
                failed_details.append(f"{os.path.basename(source)}: {outcome.reason}")
            emit(output_jobs.PHASE_ENCODING, "file_finished", source=source, file=outcome.actual_path,
                 gpu_uuid=binding.uuid if binding else None, result=outcome.status, reason=outcome.reason)
            emit(output_jobs.PHASE_ENCODING, "overall_progress", done=completed_count, total=total_files,
                 percent=completed_count / total_files * 100)

        scheduler.dispatch(items, bindings, budget, cancelled=lambda: ctx.cancelled,
                           start=start, run=run, finish=finish)
        selected_plans = []  # Сводку публикует общий блок ниже, повторного кодирования нет.

    blocked_volumes = set()
    for i, plan in enumerate(selected_plans):
        source_file = plan.source
        if ctx.cancelled:
            summary.cancelled.extend(item.source for item in selected_plans[i:])
            emit(output_jobs.PHASE_ENCODING, "status", text="Конвертация отменена.")
            message_text = f"Конвертация остановлена.\n\n{summary.summary_line()}\n"
            logger.info(message_text)
            emit(output_jobs.PHASE_ENCODING, "summary", title="Остановлено",
                 message=message_text, severity="warning", cancelled=len(summary.cancelled))
            return summary
        volume = (spec.output_dir if sys.platform.startswith("linux") else
                  output_storage.split_drive(plan.final))
        if volume in blocked_volumes:
            summary.failed.append(source_file)
            logger.warning(f"Файл {source_file} пропущен: том {volume} заблокирован после ошибки места")
            emit(output_jobs.PHASE_ENCODING, "overall_progress",
                 percent=(i + 1) / total_files * 100, done=i + 1, total=total_files)
            continue

        binding = bindings[0] if bindings else None
        gpu_uuid = binding.uuid if binding else None
        src_codec, src_br = source_info_map.get(source_file, (None, None))
        emit(output_jobs.PHASE_ENCODING, "file_start",
             name=truncate_filename(os.path.basename(source_file)), source=source_file, gpu_uuid=gpu_uuid,
             source_label=f"Исходный: {src_codec or '?'} | {src_br if src_br else '?'} Мбит/с")
        try:
            orig_size = os.path.getsize(source_file)
        except Exception:
            orig_size = 0

        source_identity = None
        cleanup_open_error = ""
        if cleanup_source:
            try:
                source_identity = output_cleanup.SourceIdentity.capture(source_file)
            except output_cleanup.CleanupError as ex:
                cleanup_open_error = str(ex)
                logger.warning(f"Удаление исходника {source_file} недоступно: {ex}")
                emit(output_jobs.PHASE_ENCODING, "warning",
                     message=f"Исходник {os.path.basename(source_file)} не будет удалён: {ex}")
        try:
            outcome = convert_file(ctx, runner, source_file, preset, crf, encoder, plan=plan,
                                   svtav1_lp=spec.svtav1_lp, bitrate=bitrate,
                                   source_facts=prep.infos.get(source_file).facts if prep.infos.get(source_file) else None,
                                   tools=tools, gate=gate, output_dir=spec.output_dir or None,
                                    gpu_binding=binding)
            if outcome.ok and cleanup_source:
                allowed, keep_reason = source_deletion_decision(outcome, orig_size)
                if not allowed:
                    summary.record_delete_failure(source_file, keep_reason)
                    logger.info(f"Исходник сохранён: {source_file}: {keep_reason}")
                elif source_identity is None:
                    summary.record_delete_failure(source_file, cleanup_open_error or "identity не получена")
                elif ctx.cancelled:
                    summary.record_delete_failure(source_file, "отмена до удаления")
                else:
                    try:
                        with output_cleanup.SourceHandle.open(
                                source_file, expected=source_identity) as source_handle:
                            cleanup_result = source_handle.delete_after(
                                outcome.actual_path or "", expected_size=outcome.size_bytes)
                    except output_cleanup.CleanupError as ex:
                        cleanup_result = output_cleanup.CleanupResult(False, str(ex))
                    if cleanup_result.deleted:
                        summary.record_deleted(source_file, cleanup_result.bytes_freed)
                        logger.info(f"Исходник удалён после успешной публикации: {source_file} "
                                    f"({cleanup_result.bytes_freed} байт)")
                    else:
                        summary.record_delete_failure(source_file, cleanup_result.reason)
                        logger.warning(f"Исходник оставлен: {source_file}: {cleanup_result.reason}")
                        emit(output_jobs.PHASE_ENCODING, "warning",
                             message=f"Исходник не удалён: {os.path.basename(source_file)}: "
                                     f"{cleanup_result.reason}")
        except Exception as ex:
            outcome = output_storage.EncodeResult(
                False, reason=f"исключение конвертации: {type(ex).__name__}: {ex}")
            logger.exception(f"Конвертация {source_file} завершилась исключением: {ex}")
        summary.record(source_file, orig_size, outcome)
        emit(output_jobs.PHASE_ENCODING, "file_finished", source=source_file, file=outcome.actual_path,
             gpu_uuid=gpu_uuid, result=outcome.status, reason=outcome.reason)
        if outcome.block_volume:
            blocked_volumes.add(volume)
            logger.error(f"Том {volume} заблокирован для следующих файлов: {outcome.reason}")
        if not outcome.ok:
            failed_details.append(
                f"{truncate_filename(os.path.basename(source_file), 60)}: "
                f"{outcome.reason or 'причина не определена'}"
            )
            logger.warning(f"Файл не сконвертирован: {source_file} ({outcome.reason or 'причина не определена'})")
            if cleanup_source:
                logger.info(f"Исходник сохранён (проверка не пройдена, удаления не было): {source_file}")
        elif outcome.actual_path:
            logger.info(f"Опубликован фактический путь: {outcome.actual_path} ({outcome.size_bytes} байт)")
        emit(output_jobs.PHASE_ENCODING, "overall_progress",
             percent=(i + 1) / total_files * 100, done=i + 1, total=total_files)

    if summary.source_bytes > 0:
        percent_saved = summary.savings / summary.source_bytes * 100
    else:
        percent_saved = 0
    stats_text = (
        f"Размер исходников успешно сконвертированных файлов: "
        f"{summary.source_bytes / (1024 * 1024):.2f} MB\n"
        f"Размер результатов: {summary.result_bytes / (1024 * 1024):.2f} MB\n"
    )
    if summary.deleted_sources:
        stats_text += (
            f"Разница размеров по успешным файлам: {summary.savings / (1024 * 1024):.2f} MB\n"
            f"Освобождено удалением исходников: {summary.deleted_bytes / (1024 * 1024):.2f} MB "
            f"(безвозвратно; только успешно проверенные файлы)\n"
        )
    else:
        stats_text += f"Сэкономлено: {summary.savings / (1024 * 1024):.2f} MB ({percent_saved:.2f}%)\n"
    if summary.skipped:
        reason_counts = {}
        for path in summary.skipped:
            reason = prep.skip_reasons.get(path, "уже подходит или конфликт назначения")
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        top = sorted(reason_counts.items(), key=lambda item: (-item[1], item[0]))[:3]
        stats_text += "Пропущено: " + "; ".join(f"{count}× {reason}" for reason, count in top) + "\n"
    if summary.converted:
        shown = ", ".join(truncate_filename(os.path.basename(p), 60) for p in summary.converted[:5])
        if len(summary.converted) > 5:
            shown += f" и ещё {len(summary.converted) - 5}"
        stats_text += f"Опубликовано файлов: {len(summary.converted)}: {shown}\n"
    if summary.larger_results:
        stats_text += (f"Результат больше исходника: {summary.larger_results} "
                       f"(допустимо для AV1→HEVC; результат прошёл проверку битрейта)\n")
    if cleanup_source:
        stats_text += ("Удаление исходников: включено; удаляются только файлы с успешной "
                       "проверкой (включая видеобитрейт).\n")
    if summary.failed:
        stats_text += (f"Исходники файлов с ошибкой сохранены: {len(summary.failed)} "
                       f"(проверка не пройдена — удаления не было).\n")
    if summary.delete_failures:
        shown_kept = "; ".join(os.path.basename(item.split(":", 1)[0])
                               for item in summary.delete_failures[:3])
        stats_text += (f"Исходники не удалены: {len(summary.delete_failures)} "
                       f"(причины в логе; например: {shown_kept})\n")
    stats_text += summary.summary_line() + "\n"

    failed_total = len(summary.failed) + len(summary.conflicts)
    if failed_total:
        detail_list = "\n".join(failed_details[:10])
        if len(failed_details) > 10:
            detail_list += f"\n... и ещё {len(failed_details) - 10}"
        message_text = (
            f"Завершено с ошибками: ошибок {len(summary.failed)}, "
            f"конфликтов {len(summary.conflicts)}, пропущено {len(summary.skipped)} "
            f"из {total_found} найденных файлов.\n\n"
            f"Проблемные файлы:\n{detail_list or '—'}\n\n"
            f"Подробности — в логе (logs/).\n{stats_text}"
        )
        logger.error(message_text)
        emit(output_jobs.PHASE_ENCODING, "summary", title="Завершено с ошибками",
             message=message_text, severity="warning", failed=failed_total)
    elif summary.cancelled:
        detail_list = "\n".join(failed_details[:10])
        message_text = (f"Конвертация отменена: {len(summary.cancelled)} файлов не опубликовано.\n\n"
                        f"{detail_list}\n\n{stats_text}")
        logger.warning(message_text)
        emit(output_jobs.PHASE_ENCODING, "summary", title="Остановлено",
             message=message_text, severity="warning", cancelled=len(summary.cancelled))
    else:
        message_text = f"Конвертация завершена для всех файлов.\n\n{stats_text}"
        logger.info(message_text)
        emit(output_jobs.PHASE_ENCODING, "summary", title="Готово",
             message=message_text, severity="info")

    return summary
