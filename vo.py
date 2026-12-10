import os                # Импортируется модуль os для работы с операционной системой и выполнения операций с файлами
from pathlib import Path  # Пути установщика FFmpeg
import sys               # Импортируется модуль sys для доступа к системным функциям и переменным интерпретатора
import subprocess        # Импортируется модуль subprocess для выполнения внешних команд и запуска процессов
import threading         # Импортируется модуль threading для работы с потоками и параллельного выполнения кода
import time              # Импортируется модуль time для работы со временем, измерения задерзок и отсчетов
import queue             # Очередь команд трея в UI-поток (без Tk из чужих потоков)
import tkinter as tk     # Импортируется библиотека tkinter для создания графического интерфейса
from tkinter import filedialog, messagebox  # Импортируются диалоговые окна для выбора файлов и вывода сообщений пользователю
from tkinter import ttk  # Импортируется ttk для использования расширенных виджетов (например, Progressbar) с улучшенной стилизацией
from loguru import logger  # Импортируется библиотека loguru для ведения логирования и отладки
import datetime  # Импортируется модуль datetime для работы с датой и временем, используется при формировании имени лога
from functools import partial  # Импортируется функция partial для создания частично применяемых функций, упрощающих вызовы
import json               # Для парсинга вывода ffprobe (кодек и битрейт исходного видео)
import re                 # Импортируется модуль re для работы с регулярными выражениями и поиска шаблонов
import ctypes             # Для определения объёма свободной оперативной памяти (Windows)
from vo_core import batch as output_batch
from vo_core.batch import output_suffix_for_encoder, is_hevc_encoder, truncate_filename
from vo_core import storage as output_storage  # Единый расчёт пути результата и публикация без замены
from vo_core import validation as output_validation  # Проверка результата перед публикацией
from vo_core import jobs as output_jobs  # Контроллер задания и очередь событий
from vo_core import process as output_process  # Владелец дочерних процессов и watchdog
from vo_core import probe as output_probe  # Кэш проб и предпросмотр очереди
from vo_core import encoders as output_encoders  # Реестр энкодеров и argv FFmpeg
from vo_core import diagnostics as output_diagnostics  # Пробы/кэш диагностики кодеков
from vo_core import cleanup as output_cleanup  # V12: удаление исходника через handle
from vo_core import ffmpeg_installer as output_ffmpeg_installer  # Установка/обновление FFmpeg
from vo_ui import codec_dialog as output_codec_dialog  # Таблица диагностики в UI-потоке
from vo_ui import tray as output_tray  # Адаптер трея (NullTray при отсутствии pystray)
from vo_ui import main_window as output_main_window  # Настройки/видимость фильтров

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))  # Каталог скрипта для путей относительно программы
# Ключевые аргументы для subprocess.Popen: скрытие консоли на Windows, на других ОС не передаём
SUBPROCESS_KWARGS = {}
if sys.platform == "win32" and getattr(subprocess, "CREATE_NO_WINDOW", None) is not None:
    SUBPROCESS_KWARGS["creationflags"] = subprocess.CREATE_NO_WINDOW

log_dir = "logs"  # Задается имя директории для хранения логов
try:
    os.makedirs(log_dir, exist_ok=True)  # Создается директория для логов, если она еще не существует
    log_filename = os.path.join(log_dir, "vo_" + datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".log")  # Формируется имя файла лога с текущей датой и временем
    logger.add(log_filename, rotation="1 MB", compression="zip")  # Добавляется файл логирования с ротацией при достижении 1 МБ и сжатием в zip
except Exception as e:  # Если нет прав на запись или директория недоступна — работаем без файлового лога
    sys.stderr.write(f"Не удалось создать лог-файл ({e}). Логирование в файл отключено.\n")
# Глобальные переменные для управления процессом конвертации, таймером и флагом завершения
conversion_start_time = None  # Переменная для хранения времени начала конвертации
conversion_finished = False  # Флаг, показывающий, что процесс конвертации завершен
timer_id = None  # Идентификатор запланированного обновления таймера
current_publish_gate = None  # Сериализация отмены и права публикации (V03)
current_job_controller = None  # Активное задание (V04)
current_process_runner = None  # Владелец процессов активного задания (V04)
current_job_summary = None  # Отчёт, который покажет UI при terminal-переходе
current_job_kind = "conversion"  # Тип активного задания: conversion или test
job_event_poll_id = None  # root.after-идентификатор чтения очереди событий
SVTAV1_LP_MIN = output_batch.SVTAV1_LP_MIN
SVTAV1_LP_MAX = output_batch.SVTAV1_LP_MAX
svtav1_lp_override = None  # Ручное переопределение lp (поле GUI); None — автоматический выбор
_toolchain_cache = None  # Проверенная пара ffmpeg/ffprobe на сеанс
_verified_encoders = set()  # Энкодеры, для которых проверены сборка/help
diagnostics_cache = output_diagnostics.DiagnosticsCache()  # Кэш диагностики до конца сеанса


def _discover_toolchain():
    """VO_FFMPEG_DIR, затем C:\\ffmpeg\\bin (куда ставит кнопка), затем PATH."""
    env_dir = os.environ.get("VO_FFMPEG_DIR")
    if env_dir:
        try:
            return output_encoders.discover_toolchain(explicit_dir=env_dir)
        except output_encoders.ToolError:
            pass
    try:
        return output_encoders.discover_toolchain(
            explicit_dir=str(output_ffmpeg_installer.default_install_root() / "bin"))
    except output_encoders.ToolError:
        return output_encoders.discover_toolchain()


def get_toolchain(force=False):  # Проверенная пара ffmpeg+ffprobe (абсолютные пути)
    global _toolchain_cache
    if force or _toolchain_cache is None:
        try:
            _toolchain_cache = _discover_toolchain()
        except output_encoders.ToolError:
            # Один повтор: кратковременный таймаут -version не должен отключать кнопки
            _toolchain_cache = _discover_toolchain()
    return _toolchain_cache


def _short_version(value):
    parts = str(value).split()
    return parts[2] if len(parts) > 2 else parts[0] if parts else ""


def _tools_label_text(tools):
    return (f"FFmpeg: {_short_version(tools.ffmpeg_version)} | "
            f"ffprobe: {_short_version(tools.ffprobe_version)}")


def tools_from_spec(spec):  # Снимок путей задания; версии — из проверенной пары
    if spec.ffmpeg_path and spec.ffprobe_path:
        base = get_toolchain()
        if (os.path.normcase(spec.ffmpeg_path) == os.path.normcase(base.ffmpeg)
                and os.path.normcase(spec.ffprobe_path) == os.path.normcase(base.ffprobe)):
            return output_encoders.Toolchain(spec.ffmpeg_path, spec.ffprobe_path,
                                             base.ffmpeg_version, base.ffprobe_version)
        return output_encoders.Toolchain(spec.ffmpeg_path, spec.ffprobe_path, "", "")
    return get_toolchain()


def require_toolchain():  # UI: проверенная пара или понятная ошибка без молчаливого fallback
    try:
        tools = get_toolchain()
    except output_encoders.ToolError as ex:
        logger.error(f"FFmpeg/ffprobe недоступны: {ex}")
        messagebox.showerror("FFmpeg не найден", str(ex))
        return None
    logger.info(output_encoders.format_toolchain(tools))
    return tools


def require_encoder(tools, encoder):  # Проверка выбранного энкодера до запуска задания
    if encoder in _verified_encoders:
        return True
    try:
        output_encoders.verify_encoder_available(tools, encoder)
    except (output_encoders.EncoderError, output_encoders.ToolError) as ex:
        logger.error(f"Кодек {encoder} недоступен: {ex}")
        messagebox.showerror("Кодек недоступен", str(ex))
        return False
    _verified_encoders.add(encoder)
    return True




def update_estimated_time_label(time_sec):  # Функция обновления метки с оценочным временем конвертации
    total_seconds = int(time_sec)  # Преобразуем значение времени в секундах в целое число
    if total_seconds < 60:  # Если общее время меньше 60 секунд
        display = f"{total_seconds}с"  # Формируем строку, отображающую только секунды, с суффиксом 'с'
    elif total_seconds < 3600:  # Если время меньше 3600 секунд (менее часа)
        minutes = total_seconds // 60  # Вычисляем целое число минут
        seconds = total_seconds % 60  # Вычисляем остаток секунд после извлечения минут
        display = f"{minutes:02d} м {seconds:02d} с"  # Форматируем строку, отображающую минуты и секунды в двухзначном формате
    else:  # Если время составляет 3600 секунд и более (один час или более)
        hours = total_seconds // 3600  # Вычисляем количество полных часов
        minutes = (total_seconds % 3600) // 60  # Вычисляем количество оставшихся минут после вычитания часов
        seconds = total_seconds % 60  # Вычисляем оставшиеся секунды после вычитания часов и минут
        display = f"{hours:02d}ч {minutes:02d}м {seconds:02d}с"  # Форматируем строку, отображающую часы, минуты и секунды в двухзначном формате
    estimated_time_label.config(text=f"Оценочное время: {display}")  # Обновляем метку интерфейса, выводя сформированное оценочное время


def update_total_frames_label(current, total):  # Функция обновления метки, показывающей текущее и общее количество кадров
    total_frames_label.config(text=f"Количество кадров: {current}/{total}")  # Установка нового текста метки с информацией о количестве обработанных и общих кадрах




def disable_settings():  # Функция для отключения (деактивации) элементов интерфейса во время выполнения конвертации
    folder_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")  # Деактивация поля ввода папки с изменением цвета фона и текста
    folder_button.config(state="disabled", bg="#3c3c3c")  # Деактивация кнопки выбора папки
    preset_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")  # Деактивация поля ввода параметра preset
    crf_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")  # Деактивация поля ввода параметра CRF
    height_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")  # Деактивация поля ввода фильтра по высоте
    lp_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")  # Деактивация поля ввода уровня параллелизма SVT-AV1
    bitrate_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")  # Деактивация поля ввода битрейта HEVC
    codec_filter_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")
    min_bitrate_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")
    max_bitrate_entry.config(state="disabled", disabledbackground="#3c3c3c", disabledforeground="#d4d4d4")
    encoder_dropdown.config(state="disabled")  # Выбор кодека фиксируется снимком JobSpec
    test_button.config(state="disabled", bg="#3c3c3c")  # Тест кодеков не запускается параллельно заданию
    preview_button.config(state="disabled", bg="#3c3c3c")  # Предпросмотр не запускается параллельно
    ffmpeg_button.config(state="disabled", bg="#3c3c3c")  # Установка FFmpeg — не во время задания
    cleanup_source_check.config(state="disabled")
    start_button.config(state="disabled", bg="#3c3c3c")  # Деактивация кнопки запуска конвертации


def enable_settings():  # Функция для включения (активации) элементов интерфейса после завершения конвертации
    folder_entry.config(state="normal")  # Активация поля ввода папки
    folder_button.config(state="normal", bg="#0e639c")  # Активация кнопки выбора папки
    preset_entry.config(state="normal")  # Активация поля ввода preset
    crf_entry.config(state="normal")  # Активация поля ввода CRF
    height_entry.config(state="normal")  # Активация поля ввода фильтра по высоте
    lp_entry.config(state="normal")  # Активация поля ввода уровня параллелизма SVT-AV1
    bitrate_entry.config(state="normal")  # Активация поля ввода битрейта HEVC
    codec_filter_entry.config(state="normal")
    min_bitrate_entry.config(state="normal")
    max_bitrate_entry.config(state="normal")
    encoder_dropdown.config(state="normal")
    test_button.config(state="normal", bg="#0e639c")  # Тест кодеков снова доступен
    preview_button.config(state="normal", bg="#3c3c3c")  # Предпросмотр снова доступен
    ffmpeg_button.config(state="normal", bg="#3c3c3c")  # Установка FFmpeg снова доступна
    cleanup_source_check.config(state="normal")
    start_button.config(state="normal", bg="#0e639c")  # Активация кнопки запуска конвертации


def conversion_worker(ctx, runner):
    return output_batch.conversion_worker(ctx, runner, tools=tools_from_spec(ctx.spec),
                                          gate=current_publish_gate)


def browse_folder():  # Функция для выбора папки с видеофайлами через диалоговое окно
    folder = filedialog.askdirectory(title="Выберите папку с видео")  # Открытие диалога выбора директории с заголовком
    if folder:  # Если пользователь выбрал папку
        folder_entry.delete(0, tk.END)  # Очистка поля ввода папки
        folder_entry.insert(0, folder)  # Вставка выбранного пути в поле ввода
        logger.info(f"Пользователь выбрал папку: {folder}")  # Скан/пробы выполняются работником задания, не UI-потоком


def get_test_reference_file(folder=None, ffprobe_path=None, cancel=None):  # Выбор файла-образца для тестирования кодеков
    """
    Возвращает кортеж (путь к файлу, разрешение в Мп или None, смещение в секундах, признак что это реальный файл).
    Предпочтение отдаётся самому большому по разрешению файлу из выбранной папки: тест на нём показывает
    реальную скорость и выявляет нехватку оперативной памяти (на маленьком test.mp4 это не видно).
    Папка передаётся параметром: функция не читает Tk и может вызываться из работника.
    """
    test_video = os.path.join(SCRIPT_DIR, "test_video", "test.mp4")
    path, mp, seek, is_real = output_diagnostics.choose_reference(
        folder,
        probe_fn=lambda item: output_validation.probe_media_file(
            item, ffprobe_path=ffprobe_path),
        cancel=cancel, fallback=test_video,
    )
    if is_real:
        logger.info(f"Тест кодеков: используется реальный файл {path} ({mp} Мп) вместо {test_video}")
    else:
        logger.info(f"Тест кодеков: реальные файлы не найдены, используется {test_video} (низкое разрешение)")
    return path, mp, seek, is_real


CODEC_TEST_METHODS = list(output_encoders.encoder_names())  # единый реестр, без второго списка


def codec_test_worker(ctx, runner):  # Диагностика кодеков под контроллером, без Tk
    """Короткие пробы энкодеров через diagnostics; Tk не трогается."""
    emit = lambda kind, **payload: ctx.emit(output_jobs.PHASE_TESTING, kind=kind, **payload)
    emit("status", text="Тестирование кодеков...")
    try:
        tools = tools_from_spec(ctx.spec)
    except output_encoders.ToolError as ex:
        emit("summary", title="Ошибка теста", message=f"FFmpeg/ffprobe недоступны: {ex}",
             severity="warning")
        return
    folder = ctx.spec.folder if ctx.spec.folder and os.path.isdir(ctx.spec.folder) else None
    test_video, ref_mp, _seek_seconds, is_real_file = get_test_reference_file(
        folder, ffprobe_path=tools.ffprobe, cancel=ctx.cancel)
    if ctx.cancelled:
        emit("status", text="Тест кодеков отменён.")
        emit("summary", title="Остановлено", message="Тест кодеков остановлен.", severity="warning")
        return
    if not os.path.exists(test_video):
        emit("summary", title="Ошибка теста",
             message="Тестовое видео не найдено. Поместите test.mp4 в test_video рядом с программой.",
             severity="warning")
        return
    if not is_real_file:
        logger.warning("Тест кодеков выполняется на test_video/test.mp4 (низкое разрешение): "
                       "для видео 4K–8K результат может не отражать реальную пригодность кодека")
    def on_result(item, index, total):
        emit("status", text=f"Тестирование: {item.encoder} ({index}/{total})")
        logger.info(f"Диагностика {item.encoder}: {item.status}, "
                    f"{item.fps or 0:.2f} fps, {item.detail}")

    results, best = output_diagnostics.run_dual(
        tools, test_video, runner=runner, names=CODEC_TEST_METHODS,
        cancel=ctx.cancel, output_dir=folder or SCRIPT_DIR,
        cache=diagnostics_cache, duration=10.0,
        seek=_seek_seconds if _seek_seconds > 0 else None,
        on_result=on_result,
    )
    if ctx.cancelled or any(item.status == "cancelled" for item in results):
        emit("status", text="Тест кодеков отменён.")
        emit("summary", title="Остановлено", message="Тест кодеков остановлен.", severity="warning")
        return
    if is_real_file:
        source_note = (f"Тест выполнен на файле {os.path.basename(test_video)} ({ref_mp} Мп) — "
                       f"результат применим к вашим видео.")
    else:
        source_note = ("Тест выполнен на test_video/test.mp4 (низкое разрешение). "
                       "Для видео 4K–8K выберите папку и повторите тест.")
    message = (f"Тест завершён.\n\n{source_note}\n\n"
               f"{output_diagnostics.report_text(results)}")
    emit("summary", title="Результат теста", message=message, severity="info",
         diagnostics=results, best_encoder=best.encoder if best else None,
         source_note=source_note, diagnostics_report=message)
    emit("status", text="Тест завершён")


def test_conversion():  # Запуск диагностики кодеков как задания контроллера
    global current_job_controller, current_process_runner, current_publish_gate
    global current_job_summary, job_event_poll_id, current_job_kind, conversion_start_time, conversion_finished
    if current_job_controller is not None and current_job_controller.active:
        messagebox.showwarning("Занято", "Текущее задание ещё выполняется.")
        return
    tools = require_toolchain()
    if tools is None:
        return
    current_publish_gate = None  # Диагностика ничего не публикует
    if current_process_runner is not None:
        current_process_runner.close()
    current_process_runner = output_process.ProcessRunner("codec-test")
    if not current_process_runner.job_available:
        logger.warning(f"Job Object недоступен ({current_process_runner.job_error}): "
                       f"тест кодеков не гарантирует отсутствие сирот при закрытии")
    current_job_controller = output_jobs.JobController("codec-test")
    spec = output_jobs.JobSpec(
        folder=folder_entry.get().strip(),
        encoder=encoder_var.get(),
        preset=0,
        crf=0,
        height_filter=0,
        kind="test",
        ffmpeg_path=tools.ffmpeg,
        ffprobe_path=tools.ffprobe,
    )
    runner = current_process_runner
    current_job_summary = None
    current_job_kind = "test"
    try:
        current_job_controller.start(spec, lambda ctx: codec_test_worker(ctx, runner))
    except output_jobs.JobBusy as ex:
        messagebox.showwarning("Занято", str(ex))
        return
    status_label.config(text="Тестирование кодеков...")
    disable_settings()
    stop_button.config(state="normal", bg="#0e639c")
    conversion_start_time = time.time()
    conversion_finished = False
    root.after(0, update_timer)
    job_event_poll_id = root.after(100, drain_job_events)
    logger.info("Пользователь запустил тест кодеков.")


def _parse_int_or(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _preview_int(entry, label, min_value=0):
    """Разбирает необязательное целое поле предпросмотра; возвращает (value, error)."""
    text = entry.get().strip()
    if not text:
        return 0, None
    try:
        value = int(text)
    except (TypeError, ValueError):
        return None, f"{label}: требуется целое число."
    if value < min_value:
        return None, f"{label}: значение не меньше {min_value}."
    return value, None


def preview_worker(ctx, runner):  # Предпросмотр очереди без Tk: скан/пробы/расчёты
    spec = ctx.spec
    cache = output_probe.ProbeCache()
    tools = tools_from_spec(spec)

    def progress(checked, total):
        ctx.emit(output_jobs.PHASE_SCANNING, kind="status", text=f"Предпросмотр: проба {checked}/{total}")

    prep = output_probe.prepare_queue(
        spec.folder,
        output_suffix_for_encoder(spec.encoder),
        height_filter=spec.height_filter,
        codec_filter=spec.codec_filter,
        min_bitrate=spec.min_bitrate,
        max_bitrate=spec.max_bitrate,
        runner=runner,
        cache=cache,
        cancel=ctx.cancel,
        on_progress=progress,
        ffprobe_path=tools.ffprobe,
    )
    if prep.cancelled or ctx.cancelled:
        ctx.emit(output_jobs.PHASE_SCANNING, kind="summary", title="Остановлено",
                 message="Предпросмотр отменён.", severity="warning")
        return
    if prep.scratch_leftovers:
        logger.warning(f"Предпросмотр: найдены остатки рабочих файлов .vo-… "
                       f"({len(prep.scratch_leftovers)}); они не удаляются.")
    preview = output_probe.build_preview(
        spec.folder, prep.plans, list(prep.infos.values()),
        skip_reasons=prep.skip_reasons, target_bitrate_mbps=spec.bitrate,
        cancel=ctx.cancel, encoder=spec.encoder,
    )
    if preview.cancelled or ctx.cancelled:
        ctx.emit(output_jobs.PHASE_SCANNING, kind="summary", title="Остановлено",
                 message="Предпросмотр отменён.", severity="warning")
        return
    if prep.config_error:
        ctx.emit(output_jobs.PHASE_SCANNING, kind="summary", title="Ошибка фильтров",
                 message=prep.config_error, severity="warning")
        return
    text = preview.as_text()
    ctx.emit(output_jobs.PHASE_SCANNING, kind="summary", title="Предпросмотр очереди",
             message=text, severity="info", preview_text=text,
             ready=preview.ready, conflicts=preview.conflicts, total_found=preview.total_found,
             disk_ok=preview.disk_ok)
    ctx.emit(output_jobs.PHASE_SCANNING, kind="status", text="Предпросмотр готов.")


def preview_queue_gui():  # Запуск предпросмотра как задания контроллера
    global current_job_controller, current_process_runner, current_publish_gate
    global current_job_summary, job_event_poll_id, current_job_kind, conversion_start_time, conversion_finished
    if current_job_controller is not None and current_job_controller.active:
        messagebox.showwarning("Занято", "Текущее задание ещё выполняется.")
        return
    folder = folder_entry.get().strip()
    if not folder or not os.path.isdir(folder):
        messagebox.showerror("Ошибка", "Укажите корректную папку с видео файлами.")
        return
    height_filter, error = _preview_int(height_entry, "Высота", 1)
    if error:
        messagebox.showerror("Ошибка", error)
        return
    bitrate, error = _preview_int(bitrate_entry, "Битрейт", 0)
    if error:
        messagebox.showerror("Ошибка", error)
        return
    min_bitrate, error = _preview_int(min_bitrate_entry, "Мин. битрейт", 0)
    if error:
        messagebox.showerror("Ошибка", error)
        return
    max_bitrate, error = _preview_int(max_bitrate_entry, "Макс. битрейт", 0)
    if error:
        messagebox.showerror("Ошибка", error)
        return
    if min_bitrate > 0 and max_bitrate > 0 and min_bitrate > max_bitrate:
        messagebox.showerror("Ошибка", "Минимальный битрейт не может быть больше максимального.")
        return
    tools = require_toolchain()
    if tools is None:
        return
    current_publish_gate = None
    if current_process_runner is not None:
        current_process_runner.close()
    current_process_runner = output_process.ProcessRunner("preview")
    current_job_controller = output_jobs.JobController("preview")
    spec = output_jobs.JobSpec(
        folder=folder,
        encoder=encoder_var.get(),
        preset=0,
        crf=0,
        height_filter=height_filter,
        bitrate=bitrate,
        codec_filter=codec_filter_entry.get().strip(),
        min_bitrate=min_bitrate,
        max_bitrate=max_bitrate,
        kind="preview",
        ffmpeg_path=tools.ffmpeg,
        ffprobe_path=tools.ffprobe,
    )
    runner = current_process_runner
    current_job_summary = None
    current_job_kind = "preview"
    try:
        current_job_controller.start(spec, lambda ctx: preview_worker(ctx, runner))
    except output_jobs.JobBusy as ex:
        messagebox.showwarning("Занято", str(ex))
        return
    status_label.config(text="Предпросмотр очереди...")
    disable_settings()
    stop_button.config(state="normal", bg="#0e639c")  # Предпросмотр можно отменить
    conversion_start_time = time.time()
    conversion_finished = False
    root.after(0, update_timer)
    job_event_poll_id = root.after(100, drain_job_events)
    logger.info("Пользователь запустил предпросмотр очереди.")


def show_summary_window(title, message, severity="info"):
    """Немодальная финальная сводка: не блокирует UI и не требует закрытия для работы."""
    window = tk.Toplevel(root)
    window.title(title)
    window.geometry("760x520")
    frame = ttk.Frame(window, padding=8)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text=title, font=("", 10, "bold")).pack(anchor="w")
    text = tk.Text(frame, wrap="word", height=20)
    text.insert("1.0", message)
    text.config(state="disabled")
    text.pack(fill="both", expand=True, pady=(6, 6))
    ttk.Button(frame, text="Закрыть", command=window.destroy).pack(anchor="e")
    return window


def show_preview_window(text):  # Окно предпросмотра (UI-поток)
    window = tk.Toplevel(root)
    window.title("Предпросмотр очереди")
    window.geometry("900x520")
    frame = ttk.Frame(window, padding=8)
    frame.pack(fill="both", expand=True)
    scrollbar = tk.Scrollbar(frame)
    scrollbar.pack(side="right", fill="y")
    text_widget = tk.Text(frame, wrap="none", yscrollcommand=scrollbar.set, bg="#1e1e1e", fg="#d4d4d4")
    text_widget.pack(side="left", fill="both", expand=True)
    scrollbar.config(command=text_widget.yview)
    text_widget.insert("1.0", text)
    text_widget.config(state="disabled")
    tk.Button(window, text="Закрыть", command=window.destroy, bg="#0e639c", fg="#ffffff").pack(pady=6)


def _source_delete_candidates(folder, limit=20):
    """Быстрый список имён для подтверждения удаления (без probe и медиа-операций)."""
    suffixes = output_probe.SUPPORTED_EXTENSIONS
    found = []
    truncated = False
    for dir_path, _dirs, files in os.walk(folder):
        for filename in files:
            if filename.lower().endswith(suffixes):
                found.append(os.path.join(dir_path, filename))
                if len(found) >= limit:
                    truncated = True
                    return found, truncated
    return found, truncated


def start_conversion_gui():  # Функция, вызываемая при нажатии кнопки запуска конвертации через графический интерфейс
    folder = folder_entry.get()  # Получение текста из поля ввода папки
    if not folder or not os.path.isdir(folder):  # Проверка корректности выбранной папки
        messagebox.showerror("Ошибка", "Укажите корректную папку с видео файлами.")  # Отображение сообщения об ошибке, если папка некорректна
        return  # Завершение функции при ошибке
    try:
        preset_value = preset_entry.get().strip()  # Число или имя; проверка ниже по реестру
        height_filter = int(height_entry.get())  # Преобразование введенного значения фильтра по высоте в целое число
    except ValueError:
        messagebox.showerror("Ошибка", "Параметры конвертации и фильтра должны быть целыми числами.")
        return

    try:
        preset_value = output_encoders.normalize_preset(encoder_var.get(), preset_value)
    except output_encoders.EncoderError as ex:
        messagebox.showerror("Ошибка", str(ex))
        return

    bitrate_raw = bitrate_entry.get().strip()  # Целевой битрейт HEVC в Мбит/с (0 — режим CRF/CQ)
    bitrate_value = 0
    if bitrate_raw:
        try:
            bitrate_value = int(bitrate_raw)
        except ValueError:
            messagebox.showerror("Ошибка", "Битрейт HEVC должен быть целым числом (0 = CRF/CQ).")
            return
        if bitrate_value < 0 or bitrate_value > 500:
            messagebox.showerror("Ошибка", "Битрейт HEVC должен быть от 0 до 500 Мбит/с (0 = CRF/CQ).")
            return
    bitrate_mode = bitrate_value > 0
    if bitrate_mode and not is_hevc_encoder(encoder_var.get()):
        messagebox.showerror("Ошибка", "Битрейт HEVC доступен только для HEVC-кодеков; "
                                      "для AV1/H.264 используйте CRF/CQ.")
        return

    if bitrate_mode:
        crf_value = 0  # В режиме -b:v CRF/CQ не используется
    else:
        try:
            crf_value = int(crf_entry.get())
        except ValueError:
            messagebox.showerror("Ошибка", "Параметр качества (CRF) должен быть целым числом.")
            return
        if not (1 <= crf_value <= 40):
            messagebox.showerror("Ошибка", "Параметр качества (CRF) должен быть от 1 до 40.")
            return
    if height_filter < 1:
        messagebox.showerror("Ошибка", "Фильтр по высоте должен быть положительным числом (минимум 1).")
        return

    lp_raw = lp_entry.get().strip()  # Значение поля уровня параллелизма SVT-AV1 (пусто — автоматический выбор)
    lp_value = None  # По умолчанию авто
    if lp_raw:  # Поле заполнено — проверяем и используем ручное значение
        try:
            lp_value = int(lp_raw)  # Преобразуем введённое значение в целое число
        except ValueError:
            messagebox.showerror("Ошибка", "LP SVT должен быть целым числом (1–6) или пустым (авто).")
            return
        if not (SVTAV1_LP_MIN <= lp_value <= SVTAV1_LP_MAX):
            messagebox.showerror("Ошибка", f"LP SVT должен быть в диапазоне от {SVTAV1_LP_MIN} до {SVTAV1_LP_MAX} (или пустым — авто).")
            return

    codec_filter_value = codec_filter_entry.get().strip()  # Фильтр кодека исходного видео (пусто = все)
    try:
        min_bitrate_value = int(min_bitrate_entry.get().strip() or "0")  # Минимальный битрейт исходного видео
        max_bitrate_value = int(max_bitrate_entry.get().strip() or "0")  # Максимальный битрейт исходного видео
    except ValueError:
        messagebox.showerror("Ошибка", "Фильтры битрейта должны быть целыми числами.")
        return
    if min_bitrate_value < 0 or max_bitrate_value < 0:
        messagebox.showerror("Ошибка", "Фильтры битрейта не могут быть отрицательными.")
        return
    if min_bitrate_value > 0 and max_bitrate_value > 0 and min_bitrate_value > max_bitrate_value:
        messagebox.showerror("Ошибка", "Минимальный битрейт не может быть больше максимального.")
        return

    cleanup_source = bool(cleanup_source_var.get())
    if cleanup_source:
        candidates, truncated = _source_delete_candidates(folder)
        if not candidates:
            messagebox.showinfo(
                "Нет исходников",
                "В выбранной папке не найдено видео для конвертации.\n"
                "Удаление исходников не включено; запуск отменён.")
            return
        shown = "\n".join(f"— {truncate_filename(os.path.basename(p), 50)}"
                          for p in candidates[:10])
        more = "\n… и ещё (список ограничен)" if truncated or len(candidates) > 10 else ""
        if not messagebox.askyesno(
                "Удаление исходников",
                "После успешной проверки и публикации результата исходные файлы "
                "будут удалены безвозвратно.\n\n"
                f"Папка: {folder}\n\nПоказано до 20 файлов: {len(candidates)}"
                f"{more}\n{shown}\n\n"
                "Удалены будут только файлы, для которых результат успешно опубликован. "
                "Отмена до удаления оставляет исходник.\n\nПродолжить?"):
            return

    global conversion_start_time, conversion_finished, svtav1_lp_override, current_publish_gate
    global current_job_controller, current_process_runner, current_job_summary, job_event_poll_id, current_job_kind
    if current_job_controller is not None and current_job_controller.active:
        messagebox.showwarning("Занято", "Текущее задание ещё выполняется. Дождитесь завершения или остановите его.")
        return
    tools = require_toolchain()
    if tools is None:
        return
    if not require_encoder(tools, encoder_var.get()):
        return
    current_job_kind = "conversion"  # Тип задания для terminal-отчёта
    svtav1_lp_override = lp_value  # Сохраняем ручной LP (None — авто); используется в convert_file
    current_publish_gate = output_storage.PublishGate()  # Новое задание: отмена и право публикации сериализованы
    if current_process_runner is not None:  # Прошлый процесс-владелец больше не нужен
        current_process_runner.close()
    current_process_runner = output_process.ProcessRunner("video-organizer")
    if not current_process_runner.job_available:
        logger.warning(f"Job Object недоступен ({current_process_runner.job_error}): "
                       f"закрытие приложения не гарантирует отсутствие дочерних процессов")
    current_job_controller = output_jobs.JobController("conversion")
    spec = output_jobs.JobSpec(
        folder=folder,
        encoder=encoder_var.get(),
        preset=preset_value,
        crf=crf_value,
        height_filter=height_filter,
        bitrate=bitrate_value,
        codec_filter=codec_filter_value,
        min_bitrate=min_bitrate_value,
        max_bitrate=max_bitrate_value,
        svtav1_lp=lp_value,
        cleanup_source=cleanup_source,
        ffmpeg_path=tools.ffmpeg,
        ffprobe_path=tools.ffprobe,
    )
    runner = current_process_runner
    current_job_summary = None
    try:
        job_id = current_job_controller.start(spec, lambda ctx: conversion_worker(ctx, runner))
    except output_jobs.JobBusy as ex:
        messagebox.showwarning("Занято", str(ex))
        return

    status_label.config(text="Запуск конвертации...")  # Обновление метки статуса
    disable_settings()  # Отключение элементов интерфейса для предотвращения изменений во время конвертации
    stop_button.config(state="normal", bg="#0e639c")
    conversion_start_time = time.time()  # Фиксация текущего времени как начала конвертации
    conversion_finished = False  # Сброс флага завершения конвертации
    root.after(0, update_timer)  # Запуск функции обновления таймера конвертации
    job_event_poll_id = root.after(100, drain_job_events)  # UI-поток читает очередь событий задания
    logger.info(f"Пользователь запустил конвертацию (job {job_id}).")  # Логирование факта запуска


def update_file_progress(value):  # Функция для обновления прогресса конвертации текущего файла в графическом интерфейсе
    file_progress_bar['value'] = value  # Установка значения прогресс-бара для текущего файла
    file_progress_numeric_label.config(text=f"{value:.1f}%")  # Обновление текстовой метки с отображением процента выполнения


def update_overall_progress(value):  # Функция для обновления общего прогресса конвертации по всем файлам
    overall_progress_bar['value'] = value  # Установка значения общего прогресс-бара
    overall_progress_numeric_label.config(text=f"{value:.1f}%")  # Обновление текстовой метки с общим процентом выполнения


def stop_conversion():  # Остановка активного задания без прямого убийства процесса из UI
    controller = current_job_controller
    if controller is None or not controller.active:
        stop_button.config(state="disabled", bg="#3c3c3c")
        return
    if current_publish_gate is not None:  # Отмена сериализуется с правом публикации
        cancelled_before_publish = current_publish_gate.request_cancel()
        if cancelled_before_publish:
            logger.info("Отмена до выдачи права публикации: текущий результат не будет опубликован.")
        else:
            logger.info("Право публикации уже выдано: начатая публикация может завершиться и не откатывается.")
    controller.request_cancel()  # ProcessRunner увидит токен и завершит дочерний процесс
    status_label.config(text="Остановка: ожидание завершения процесса…")
    stop_button.config(state="disabled", bg="#3c3c3c")
    logger.info("Запрошена остановка задания.")


def drain_job_events():  # UI-поток: читает очередь задания и обновляет виджеты
    global job_event_poll_id, current_job_summary, conversion_finished, timer_id, current_process_runner
    job_event_poll_id = None
    controller = current_job_controller
    if controller is None:
        return
    events = controller.poll()
    for event in events:
        if not controller.is_current(event):  # stale-события прошлого задания игнорируются
            continue
        phase = event.phase
        payload = event.payload or {}
        kind = payload.get("kind")
        if phase in (output_jobs.PHASE_SCANNING, output_jobs.PHASE_TESTING):
            if kind == "status":
                status_label.config(text=payload.get("text", ""))
            elif kind == "warning":
                messagebox.showwarning("Внимание", payload.get("message", ""))
            elif kind == "summary":
                current_job_summary = (payload.get("title", "Информация"),
                                       payload.get("message", ""),
                                       payload.get("severity", "info"),
                                       payload)
        elif phase == output_jobs.PHASE_ENCODING:
            if kind == "status":
                status_label.config(text=payload.get("text", ""))
            elif kind == "file_start":
                status_label.config(text=f"Конвертация: {payload.get('name', '')}")
                source_info_label.config(text=payload.get("source_label", "Исходный: —"))
                target_info_label.config(text="Целевой: расчёт…")
                update_file_progress(0)
            elif kind == "target":
                target_info_label.config(text=output_main_window.target_info_text(
                    payload.get("encoder", "?"), payload.get("bitrate_mbps", 0),
                    bool(payload.get("capped", False)),
                    str(payload.get("note", ""))))
            elif kind == "metrics":
                fps = payload.get("fps")
                update_fps_label(f"{fps:.2f}" if fps is not None else "—")
                frames = payload.get("frames")
                total = payload.get("total_frames")
                update_total_frames_label(frames if frames is not None else "N/A",
                                          total if total is not None else "N/A")
                eta = payload.get("eta")
                if eta is not None:
                    update_estimated_time_label(eta)
            elif kind == "file_progress":
                update_file_progress(float(payload.get("percent", 0.0)))
            elif kind == "overall_progress":
                update_overall_progress(float(payload.get("percent", 0.0)))
                files_count_label.config(
                    text=f"Количество файлов: {payload.get('done', 0)}/{payload.get('total', 0)}"
                )
            elif kind == "warning":
                messagebox.showwarning("Внимание", payload.get("message", ""))
            elif kind == "summary":
                current_job_summary = (payload.get("title", "Информация"),
                                       payload.get("message", ""),
                                       payload.get("severity", "info"),
                                       payload)
        elif phase in output_jobs.TERMINAL_PHASES:
            finish_job_ui(phase, payload)
            return
    if controller.active or controller.phase == output_jobs.PHASE_STOPPING or controller.pending:
        job_event_poll_id = root.after(100, drain_job_events)  # terminal, пришедший во время диалога, не теряется


def finish_job_ui(phase, payload):  # Terminal-переход задания в UI-потоке
    global conversion_finished, timer_id, current_job_summary, current_process_runner, job_event_poll_id
    global current_job_kind
    conversion_finished = True
    if timer_id is not None:
        root.after_cancel(timer_id)
        timer_id = None
    if current_process_runner is not None:
        current_process_runner.close()  # Job Object закрывается; дочерних процессов уже нет
        current_process_runner = None
    job_event_poll_id = None
    enable_settings()
    stop_button.config(state="disabled", bg="#3c3c3c")
    summary = current_job_summary
    summary_payload = summary[3] if summary and len(summary) > 3 else {}
    if phase == output_jobs.PHASE_ERROR:
        status_label.config(text="Завершено с ошибкой.")
        messagebox.showerror("Ошибка задания", payload.get("error", "причина не определена"))
    elif phase == output_jobs.PHASE_CANCELLED:
        status_label.config(text="Задание остановлено.")
        # Даже если работник успел поставить «Готово» до отмены, не показываем успех.
        if summary:
            title, message, severity = summary[0], summary[1], summary[2]
            if title == "Готово":
                title, severity = "Остановлено", "warning"
            if severity == "warning":
                messagebox.showwarning(title, message)
            else:
                messagebox.showinfo(title, message)
    elif summary:
        title, message, severity = summary[0], summary[1], summary[2]
        show_dialog = True
        if current_job_kind == "test" and summary_payload.get("diagnostics") is not None:
            def apply_diagnostic(encoder_name):
                encoder_var.set(encoder_name)
                refresh_codec_list()
                update_description_by_encoder()
            refresh_codec_list(summary_payload["diagnostics"])
            output_codec_dialog.show_codec_dialog(
                root, summary_payload["diagnostics"], on_apply=apply_diagnostic,
                source_note=summary_payload.get("source_note", ""),
                report_text=summary_payload.get("diagnostics_report", ""),
                on_clear_cache=diagnostics_cache.clear,
            )
            status_label.config(text="Тест завершён.")
            show_dialog = False  # Результаты и явное применение — в таблице
        elif current_job_kind == "preview" and summary_payload.get("preview_text"):
            show_preview_window(summary_payload["preview_text"])
            status_label.config(text="Предпросмотр готов.")
            show_dialog = False  # Подробности уже в окне предпросмотра
        elif severity == "warning":
            status_label.config(text=summary_payload.get("status_text") or "Завершено с ошибками.")
        else:
            status_label.config(text=summary_payload.get("status_text") or "Готово.")
        if show_dialog:
            show_summary_window(title, message, severity)
    else:
        status_label.config(text="Завершено.")
    current_job_summary = None
    current_job_kind = "conversion"


def on_app_close():  # Закрытие окна: активное задание останавливается и дожидается очистки
    global current_process_runner, ui_poll_id
    controller = current_job_controller
    if controller is not None and controller.active:
        if not messagebox.askyesno("Выход", "Идёт конвертация. Остановить и выйти?"):
            return False
        if current_publish_gate is not None:
            current_publish_gate.request_cancel()
        controller.request_cancel()
        finished = controller.cancel_and_wait(5.0)
        if not finished:
            logger.error("Работник не завершился за 5 с; закрываем Job Object принудительно.")
        if current_process_runner is not None:
            current_process_runner.close()
        current_process_runner = None
    elif current_process_runner is not None:
        current_process_runner.close()
        current_process_runner = None
    try:
        if ui_poll_id is not None:
            root.after_cancel(ui_poll_id)
    except Exception:
        pass
    ui_poll_id = None
    root.destroy()
    return True


def update_timer():  # Функция обновления таймера, показывающая время конвертации. Обновляет отображение прошедшего времени.
    global timer_id
    if conversion_start_time is None: # Добавлена проверка, что время начала конвертации установлено
        return
    elapsed = time.time() - conversion_start_time  # Вычисляем разницу между текущим временем и временем начала конвертации (в секундах)
    total_seconds = int(elapsed)  # Приводим вычисленное время к целому количеству секунд
    if total_seconds < 60:  # Если прошедшее время меньше 60 секунд
        display = f"{total_seconds}с"  # Формируем строку отображения, показывая время в секундах (например, "15с")
    elif total_seconds < 3600:  # Если прошедшее время меньше одного часа (от 60 до 3599 секунд)
        minutes = total_seconds // 60  # Вычисляем количество полных минут
        seconds = total_seconds % 60  # Вычисляем оставшиеся секунды после вычитания минут
        display = f"{minutes:02d} м {seconds:02d} с"  # Форматируем строку с минутами и секундами с ведущими нулями (например, "05 м 30 с")
    else:  # Если прошедшее время составляет один час или более (от 3600 секунд и выше)
        hours = total_seconds // 3600  # Вычисляем количество полных часов
        minutes = (total_seconds % 3600) // 60  # Вычисляем количество минут, оставшихся после вычитания часов
        seconds = total_seconds % 60  # Вычисляем оставшиеся секунды после вычитания часов и минут
        display = f"{hours:02d}ч {minutes:02d}м {seconds:02d}с"  # Форматируем строку с часами, минутами и секундами (например, "01ч 22м 01с")
    timer_label.config(text=f"Время конвертации: {display}")  # Обновляем текст метки таймера в интерфейсе, выводя отформатированное время конвертации
    if not conversion_finished:  # Если процесс конвертации ещё не завершён
        timer_id = root.after(100, update_timer)  # Планируем повторный вызов функции update_timer через 100 миллисекунд для обновления отображения времени


def update_fps_label(fps_value):  # Функция обновления метки, отображающей скорость конвертации в fps
    fps_label.config(text=f"Скорость конвертации: {fps_value} fps")  # Обновление текста метки с текущим значением fps


def get_encoder_recommendations(encoder):
    """
    Возвращает рекомендуемые значения preset и CRF для кодека, обеспечивающие примерно одинаковое качество.
    Также возвращает краткое описание параметров для данного кодека.
    """
    # Краткие пояснения: что даёт большее/меньшее значение, без оценок вроде «баланс качества»
    recommendations = {
        "libsvtav1": {
            "preset": 7,
            "crf": 30,
            "desc": ("Preset: больше значение — быстрее кодирование, слабее сжатие. Рекомендуется: 7.\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 30.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Дополнительно: -svtav1-params fast-decode=2:lp (ускоренное декодирование и уровень параллелизма).\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.")
        },
        "libaom-av1": {
            "preset": 6,
            "crf": 30,
            "desc": ("Preset: больше значение — быстрее кодирование, слабее сжатие. Рекомендуется: 6.\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 30.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.")
        },
        "librav1e": {
            "preset": 7,
            "crf": 30,
            "desc": ("Preset: больше значение — быстрее кодирование, слабее сжатие. Рекомендуется: 7.\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 30.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.")
        },
        "libx264": {
            "preset": 5,
            "crf": 23,
            "desc": ("Preset: 5 = medium (имена ultrafast…placebo; больше — быстрее).\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 23.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.")
        },
        "av1_nvenc": {
            "preset": 5,
            "crf": 30,
            "desc": ("Preset (p1–p7): меньше значение — быстрее кодирование и слабее сжатие (p1), больше значение — медленнее и лучше сжатие (p7). Рекомендуется: 5.\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 30.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужен GPU с поддержкой AV1-кодирования (RTX 40xx и новее).")
        },
        "av1_qsv": {
            "preset": 7,
            "crf": 30,
            "desc": ("Preset: больше значение — быстрее кодирование, слабее сжатие. Рекомендуется: 7.\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 30.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужен Intel GPU с поддержкой AV1-кодирования.")
        },
        "av1_amf": {
            "preset": 7,
            "crf": 30,
            "desc": ("Preset: больше значение — быстрее кодирование, слабее сжатие. Рекомендуется: 7.\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 30.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужен AMD GPU с поддержкой AV1-кодирования.")
        },
        "av1_mf": {
            "preset": 50,
            "crf": 30,
            "desc": ("Качество (quality): 50 — срединное значение режима качества (0…100).\n"
                    "CRF: для MF не используется; качество задаётся полем preset.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужны Windows 11+ и поддерживаемый GPU.")
        },
        "av1_vaapi": {
            "preset": 7,
            "crf": 30,
            "desc": ("Preset: больше значение — быстрее кодирование, слабее сжатие. Рекомендуется: 7.\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 30.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужен Linux и GPU с поддержкой VAAPI AV1."),
        },
        "libx265": {
            "preset": 5,
            "crf": 24,
            "desc": ("Preset: 5 = medium (имена ultrafast…placebo; больше — быстрее).\n"
                    "CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 24 (для 8K VR ~40-60 Мбит/с).\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Битрейт: если задан (Мбит/с) — используется вместо CRF (0 = режим CRF).")
        },
        "hevc_nvenc": {
            "preset": 4,
            "crf": 24,
            "desc": ("Preset (p1–p7): меньше значение — быстрее кодирование и слабее сжатие (p1), больше значение — медленнее и лучше сжатие (p7). Рекомендуется: 4.\n"
                    "CQ/CRF: меньше значение — лучше качество и больший размер файла, больше значение — хуже качество и меньший размер. Рекомендуется: 24.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужен GPU с поддержкой HEVC-кодирования (NVIDIA GTX 950+ / RTX).\n"
                    "Битрейт: если задан (Мбит/с) — используется вместо CQ (0 = режим CQ).")
        },
        "hevc_qsv": {
            "preset": 7,
            "crf": 24,
            "desc": ("Preset: больше значение — быстрее кодирование, слабее сжатие. Рекомендуется: 7.\n"
                    "Качество (global_quality): меньше значение — лучше качество и больший размер файла. Рекомендуется: 24.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужен Intel GPU с поддержкой HEVC-кодирования.\n"
                    "Битрейт: если задан (Мбит/с) — используется вместо качества (0 = режим качества).")
        },
        "hevc_amf": {
            "preset": 7,
            "crf": 24,
            "desc": ("Качество (QP): меньше значение — лучше качество и больший размер файла. Рекомендуется: 24.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужен AMD GPU с поддержкой HEVC-кодирования.\n"
                    "Битрейт: если задан (Мбит/с) — используется вместо QP (0 = режим QP).")
        },
        "hevc_vaapi": {
            "preset": 7,
            "crf": 24,
            "desc": ("Качество (QP): меньше значение — лучше качество и больший размер файла. Рекомендуется: 24.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужен Linux и GPU с поддержкой VAAPI HEVC.\n"
                    "Битрейт: если задан (Мбит/с) — используется вместо QP (0 = режим QP).")
        },
        "hevc_mf": {
            "preset": 50,
            "crf": 24,
            "desc": ("Качество (quality): 50 — срединное значение режима качества (0…100).\n"
                    "CRF: для MF не используется; качество задаётся полем preset.\n"
                    "Аудио и субтитры: копируются без перекодирования.\n"
                    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.\n"
                    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.\n"
                    "Нужны Windows 11+ и поддерживаемый GPU.\n"
                    "Битрейт: если задан (Мбит/с) — используется вместо качества (0 = режим качества).")
        }
    }
    return recommendations.get(encoder, recommendations["libsvtav1"])  # По умолчанию libsvtav1


# Глобальная переменная для отслеживания последних рекомендуемых значений (чтобы не перезаписывать пользовательский ввод)
_last_recommended_preset = None
_last_recommended_crf = None

# Эти строки одинаковы у всех кодеков: показываем их один раз в общем блоке,
# иначе подсказка разрастается и упирается в край окна.
_COMMON_CODEC_HINT_LINES = {
    "Аудио и субтитры: копируются без перекодирования.",
    "Фильтр по высоте: обрабатываются только видео с высотой не меньше указанной.",
    "Исходники сохраняются, если не включена галочка удаления; результат публикуется рядом новым файлом.",
}


def _codec_hint(desc: str) -> str:
    return "\n".join(line for line in desc.splitlines()
                     if line.strip() not in _COMMON_CODEC_HINT_LINES).strip()


def update_description_by_encoder(*args):  # Функция обновления подсказки и рекомендуемых значений при смене кодека
    """Обновляет текст подсказки и значения по умолчанию в зависимости от выбранного кодека."""
    global _last_recommended_preset, _last_recommended_crf
    
    encoder = encoder_var.get()
    rec = get_encoder_recommendations(encoder)
    
    # Обновляем текст подсказки: описание выбранного кодека + полный список
    # полей окна, чтобы ни один параметр не остался без пояснения.
    hint = _codec_hint(rec["desc"]) + "\n\n" + output_main_window.parameter_help_text()
    description_label.config(text=hint)
    
    # Обновляем рекомендуемые значения только если:
    # 1. Поля пустые, или
    # 2. Это первая инициализация (_last_recommended_* == None), или
    # 3. Поля содержат значения, которые мы сами установили ранее (совпадают с последними рекомендуемыми)
    current_preset = preset_entry.get().strip()
    current_crf = crf_entry.get().strip()
    
    # Обновляем preset если поле пустое, или первая инициализация, или содержит значение, которое мы установили ранее
    should_update_preset = (not current_preset or 
                           _last_recommended_preset is None or 
                           current_preset == str(_last_recommended_preset))
    if should_update_preset:
        preset_entry.delete(0, tk.END)
        preset_entry.insert(0, str(rec["preset"]))
        _last_recommended_preset = rec["preset"]
    
    # Обновляем CRF если поле пустое, или первая инициализация, или содержит значение, которое мы установили ранее
    should_update_crf = (not current_crf or 
                        _last_recommended_crf is None or 
                        current_crf == str(_last_recommended_crf))
    if should_update_crf:
        crf_entry.delete(0, tk.END)
        crf_entry.insert(0, str(rec["crf"]))
        _last_recommended_crf = rec["crf"]


# --- Создание GUI ---  # Начало создания графического интерфейса пользователя
# Смоук для собранного onedir: не создаёт Tk, не трогает медиа и TMP.
if "--self-test" in sys.argv:
    try:
        _tools = get_toolchain()
        _test_media = os.path.join(SCRIPT_DIR, "test_video", "test.mp4")
        print("SELF-TEST OK")
        print(f"ffmpeg={_tools.ffmpeg}")
        print(f"ffprobe={_tools.ffprobe}")
        print(f"ffmpeg_version={_tools.ffmpeg_version}")
        print(f"test_video={'yes' if os.path.isfile(_test_media) else 'no'}")
        sys.exit(0)
    except Exception as _ex:
        print(f"SELF-TEST FAILED: {_ex}")
        sys.exit(1)

root = tk.Tk()  # Создание главного окна приложения
root.title("Конвертер видео")  # Заголовок окна
root.configure(bg="#1e1e1e")  # Тёмный фон

# Тема ttk
style = ttk.Style(root)
style.theme_use("clam")
style.configure("TFrame", background="#1e1e1e")
style.configure("TLabelframe", background="#1e1e1e", foreground="#d4d4d4", bordercolor="#3c3c3c")
style.configure("TLabelframe.Label", background="#1e1e1e", foreground="#0e639c", font=("", 10, "bold"))
style.configure("Horizontal.TProgressbar", troughcolor="#2d2d2d", background="#0e639c")
style.configure("TLabel", background="#1e1e1e", foreground="#d4d4d4")
style.configure("TButton", background="#0e639c", foreground="#ffffff")

# Главный контейнер с прокруткой: действия остаются достижимы при малом окне/DPI
canvas = tk.Canvas(root, bg="#1e1e1e", highlightthickness=0)
vbar = ttk.Scrollbar(root, orient="vertical", command=canvas.yview)
hbar = ttk.Scrollbar(root, orient="horizontal", command=canvas.xview)
canvas.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
canvas.grid(row=0, column=0, sticky="nsew")
vbar.grid(row=0, column=1, sticky="ns")
hbar.grid(row=1, column=0, sticky="ew")
root.grid_rowconfigure(0, weight=1)
root.grid_columnconfigure(0, weight=1)
main = ttk.Frame(canvas, padding=10)
main_window_id = canvas.create_window((0, 0), window=main, anchor="nw")


def _main_configure(_event=None):
    canvas.configure(scrollregion=canvas.bbox("all"))
    canvas.itemconfigure(main_window_id, width=max(canvas.winfo_width(), main.winfo_reqwidth()))
    bbox = canvas.bbox("all")
    if bbox:
        content_w, content_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        if content_h > canvas.winfo_height() + 1:
            vbar.grid()
        else:
            vbar.grid_remove()
        if content_w > canvas.winfo_width() + 1:
            hbar.grid()
        else:
            hbar.grid_remove()


main.bind("<Configure>", _main_configure)
canvas.bind("<Configure>", lambda _event: _main_configure())
root.bind_all("<MouseWheel>", lambda event: canvas.yview_scroll(int(-event.delta / 120), "units"))

# Верхняя часть — две колонки; нижняя — на всю ширину окна под ними.
top = ttk.Frame(main)
top.grid(row=0, column=0, sticky="nw")
main.columnconfigure(0, weight=1)

left = ttk.Frame(top)
left.grid(row=0, column=0, sticky="n", padx=(0, 12))
right = ttk.Frame(top)
right.grid(row=0, column=1, sticky="n")

# === Группа: Кодек и качество ===
grp_codec = ttk.LabelFrame(left, text="Кодек и качество", padding=8)
grp_codec.grid(row=0, column=0, sticky="ew", pady=(0, 8))

codec_actions = ttk.Frame(grp_codec)
codec_actions.grid(row=0, column=0, padx=4, pady=4, sticky="w")
ffmpeg_button = tk.Button(
    codec_actions, text="FFmpeg", width=6, command=lambda: install_ffmpeg_gui(),
    bg="#3c3c3c", fg="#ffffff", activebackground="#1177bb",
    activeforeground="#ffffff")
ffmpeg_button.grid(row=0, column=0, padx=(0, 2))
test_button = tk.Button(codec_actions, text="Тест", command=test_conversion, bg="#0e639c", fg="#ffffff", activebackground="#1177bb", activeforeground="#ffffff", width=5)
test_button.grid(row=0, column=1, padx=(2, 0))
tk.Label(grp_codec, text="Кодек:", bg="#1e1e1e", fg="#d4d4d4").grid(row=0, column=1, padx=4, pady=4, sticky="w")
encoder_options = list(output_encoders.encoder_names())  # Единый реестр, а не второй список в GUI
encoder_var = tk.StringVar(value="libaom-av1" if "libaom-av1" in encoder_options else encoder_options[0])
last_diagnostic_results = {}  # encoder -> DiagnosticResult последнего теста
codec_display_map = {}
codec_display_var = tk.StringVar()
encoder_dropdown = ttk.Combobox(grp_codec, textvariable=codec_display_var,
                                values=encoder_options, state="readonly", width=24,
                                height=output_main_window.codec_list_height(len(encoder_options)))
encoder_dropdown.grid(row=0, column=2, padx=4, pady=4, sticky="w")


class _ButtonTip:
    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tip = None
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")

    def show(self, _event=None):
        if self.tip is not None:
            return
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{self.widget.winfo_rootx() + 16}+"
                             f"{self.widget.winfo_rooty() + self.widget.winfo_height() + 6}")
        tk.Label(self.tip, text=self.text, bg="#ffffe1", fg="#1e1e1e",
                 relief="solid", borderwidth=1, padx=6, pady=2).pack()

    def hide(self, _event=None):
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None


_ButtonTip(ffmpeg_button, "Скачать и установить последнюю версию FFmpeg")


def refresh_codec_list(results=None):
    """Показывает fps/ошибку последнего теста прямо в списке кодеков."""
    if results is not None:
        for item in results:
            last_diagnostic_results[item.encoder] = item
    values = []
    codec_display_map.clear()
    for name in encoder_options:
        item = last_diagnostic_results.get(name)
        label = output_main_window.codec_choice_label(name, item)
        values.append(label)
        codec_display_map[label] = name
    # У Combobox по умолчанию height=10: пять HEVC-кодеков оказывались
    # ниже видимой области и выглядели отсутствующими.
    encoder_dropdown.config(values=values,
                            height=output_main_window.codec_list_height(len(values)))
    current = encoder_var.get()
    selected = next((label for label, name in codec_display_map.items() if name == current),
                    values[0] if values else "")
    codec_display_var.set(selected)


def on_codec_selected(_event=None):
    name = codec_display_map.get(codec_display_var.get())
    if name:
        encoder_var.set(name)
        update_description_by_encoder()


encoder_dropdown.bind("<<ComboboxSelected>>", on_codec_selected)
refresh_codec_list()

tk.Label(grp_codec, text="Preset:", bg="#1e1e1e", fg="#d4d4d4").grid(row=1, column=0, padx=4, pady=4, sticky="w")
preset_entry = tk.Entry(grp_codec, width=4, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
preset_entry.grid(row=1, column=1, padx=4, pady=4, sticky="w")

tk.Label(grp_codec, text="CRF:", bg="#1e1e1e", fg="#d4d4d4").grid(row=1, column=2, padx=4, pady=4, sticky="w")
crf_entry = tk.Entry(grp_codec, width=4, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
crf_entry.grid(row=1, column=3, padx=4, pady=4, sticky="w")

tk.Label(grp_codec, text="Потолок HEVC (4K):", bg="#1e1e1e", fg="#d4d4d4").grid(row=2, column=0, padx=4, pady=4, sticky="w")
bitrate_entry = tk.Entry(grp_codec, width=5, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
bitrate_entry.grid(row=2, column=1, padx=4, pady=4, sticky="w")
bitrate_entry.insert(0, "0")

tk.Label(grp_codec, text="LP SVT:", bg="#1e1e1e", fg="#d4d4d4").grid(row=2, column=2, padx=4, pady=4, sticky="w")
lp_entry = tk.Entry(grp_codec, width=4, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
lp_entry.grid(row=2, column=3, padx=4, pady=4, sticky="w")

# === Группа: Фильтры ===
grp_filter = ttk.LabelFrame(left, text="Фильтры исходного", padding=8)
grp_filter.grid(row=1, column=0, sticky="ew", pady=(0, 8))

tk.Label(grp_filter, text="Высота (px):", bg="#1e1e1e", fg="#d4d4d4").grid(row=0, column=0, padx=4, pady=4, sticky="w")
height_entry = tk.Entry(grp_filter, width=5, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
height_entry.grid(row=0, column=1, padx=4, pady=4, sticky="w")
height_entry.insert(0, "720")

tk.Label(grp_filter, text="Кодек исх.:", bg="#1e1e1e", fg="#d4d4d4").grid(row=0, column=2, padx=4, pady=4, sticky="w")
codec_filter_entry = tk.Entry(grp_filter, width=12, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
codec_filter_entry.grid(row=0, column=3, padx=4, pady=4, sticky="w")

tk.Label(grp_filter, text="Мин битр.:", bg="#1e1e1e", fg="#d4d4d4").grid(row=1, column=0, padx=4, pady=4, sticky="w")
min_bitrate_entry = tk.Entry(grp_filter, width=5, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
min_bitrate_entry.grid(row=1, column=1, padx=4, pady=4, sticky="w")
min_bitrate_entry.insert(0, "0")

tk.Label(grp_filter, text="Макс битр.:", bg="#1e1e1e", fg="#d4d4d4").grid(row=1, column=2, padx=4, pady=4, sticky="w")
max_bitrate_entry = tk.Entry(grp_filter, width=5, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
max_bitrate_entry.grid(row=1, column=3, padx=4, pady=4, sticky="w")
max_bitrate_entry.insert(0, "0")

# === Группа: Папка ===
grp_folder = ttk.LabelFrame(left, text="Папка с видео", padding=8)
grp_folder.grid(row=2, column=0, sticky="ew", pady=(0, 8))

folder_entry = tk.Entry(grp_folder, width=30, bg="#3c3c3c", fg="#d4d4d4", insertbackground="#d4d4d4")
folder_entry.grid(row=0, column=0, columnspan=2, padx=4, pady=4, sticky="w")
folder_button = tk.Button(grp_folder, text="Обзор", command=browse_folder, bg="#0e639c", fg="#ffffff", activebackground="#1177bb", activeforeground="#ffffff")
folder_button.grid(row=0, column=2, padx=4, pady=4, sticky="w")
preview_button = tk.Button(grp_folder, text="Предпросмотр", command=preview_queue_gui, bg="#3c3c3c", fg="#ffffff", activebackground="#1177bb", activeforeground="#ffffff")
preview_button.grid(row=1, column=0, columnspan=3, padx=4, pady=(0, 4), sticky="w")
cleanup_source_var = tk.BooleanVar(value=False)  # V12: всегда выключено при старте, не сохраняется в settings
cleanup_source_check = tk.Checkbutton(
    grp_folder, text="Удалять исходник после успешной проверки (необратимо)",
    variable=cleanup_source_var, bg="#1e1e1e", fg="#d4d4d4",
    selectcolor="#3c3c3c", activebackground="#1e1e1e",
    activeforeground="#d4d4d4", anchor="w", justify="left")
cleanup_source_check.grid(row=2, column=0, columnspan=3, padx=4, pady=(0, 4), sticky="w")

# === Нижняя строка: действия, строка инструментов и подсказка на всю ширину ===
bottom = ttk.Frame(main)
bottom.grid(row=1, column=0, sticky="ew", pady=(0, 8))
bottom.columnconfigure(0, weight=1)

grp_buttons = ttk.Frame(bottom)
grp_buttons.grid(row=0, column=0, sticky="w")

start_button = tk.Button(grp_buttons, text="Запустить", command=start_conversion_gui, bg="#0e639c", fg="#ffffff", activebackground="#1177bb", activeforeground="#ffffff", width=12)
start_button.grid(row=0, column=0, padx=4, pady=4, sticky="w")
stop_button = tk.Button(grp_buttons, text="Отменить", command=stop_conversion, bg="#3c3c3c", fg="#ffffff", activebackground="#1177bb", activeforeground="#ffffff", state="disabled", width=12)
stop_button.grid(row=0, column=1, padx=4, pady=4, sticky="w")
files_count_label = tk.Label(grp_buttons, text="Файлов: N/A", anchor="w", bg="#1e1e1e", fg="#d4d4d4")
files_count_label.grid(row=0, column=2, padx=8, pady=4, sticky="w")

tools_label = tk.Label(bottom, text="FFmpeg: проверка пары…", anchor="w",
                       justify="left", bg="#1e1e1e", fg="#9a9a9a")
tools_label.grid(row=1, column=0, padx=4, pady=(0, 6), sticky="ew")

# === Правая колонка: Прогресс ===
grp_progress = ttk.LabelFrame(right, text="Прогресс", padding=8)
grp_progress.grid(row=0, column=0, sticky="ew", pady=(0, 8))

tk.Label(grp_progress, text="Текущий файл:", bg="#1e1e1e", fg="#d4d4d4").grid(row=0, column=0, columnspan=3, padx=4, pady=(4, 0), sticky="w")
file_progress_bar = ttk.Progressbar(grp_progress, orient="horizontal", length=220, mode="determinate")
file_progress_bar.grid(row=1, column=0, columnspan=2, padx=4, pady=4, sticky="w")
file_progress_numeric_label = tk.Label(grp_progress, text="0%", bg="#1e1e1e", fg="#d4d4d4")
file_progress_numeric_label.grid(row=1, column=2, padx=4, pady=4, sticky="w")

tk.Label(grp_progress, text="Общий прогресс:", bg="#1e1e1e", fg="#d4d4d4").grid(row=2, column=0, columnspan=3, padx=4, pady=(4, 0), sticky="w")
overall_progress_bar = ttk.Progressbar(grp_progress, orient="horizontal", length=220, mode="determinate")
overall_progress_bar.grid(row=3, column=0, columnspan=2, padx=4, pady=4, sticky="w")
overall_progress_numeric_label = tk.Label(grp_progress, text="0%", bg="#1e1e1e", fg="#d4d4d4")
overall_progress_numeric_label.grid(row=3, column=2, padx=4, pady=4, sticky="w")

# === Группа: Статистика ===
grp_stats = ttk.LabelFrame(right, text="Статистика", padding=8)
grp_stats.grid(row=1, column=0, sticky="ew", pady=(0, 8))

estimated_time_label = tk.Label(grp_stats, text="Оценочное время: N/A", anchor="w", bg="#1e1e1e", fg="#d4d4d4")
estimated_time_label.grid(row=0, column=0, padx=4, pady=2, sticky="w")
fps_label = tk.Label(grp_stats, text="Скорость: N/A fps", anchor="w", bg="#1e1e1e", fg="#d4d4d4")
fps_label.grid(row=1, column=0, padx=4, pady=2, sticky="w")
total_frames_label = tk.Label(grp_stats, text="Кадры: N/A", anchor="w", bg="#1e1e1e", fg="#d4d4d4")
total_frames_label.grid(row=2, column=0, padx=4, pady=2, sticky="w")
timer_label = tk.Label(grp_stats, text="Время: 0.0 сек", anchor="w", bg="#1e1e1e", fg="#d4d4d4")
timer_label.grid(row=3, column=0, padx=4, pady=2, sticky="w")
source_info_label = tk.Label(grp_stats, text="Исходный: —", anchor="w", bg="#1e1e1e", fg="#d4d4d4")
source_info_label.grid(row=4, column=0, padx=4, pady=2, sticky="w")
target_info_label = tk.Label(grp_stats, text="Целевой: —", anchor="w", bg="#1e1e1e", fg="#d4d4d4")
target_info_label.grid(row=5, column=0, padx=4, pady=2, sticky="w")

# === Группа: Статус ===
grp_status = ttk.LabelFrame(right, text="Статус", padding=8)
grp_status.grid(row=2, column=0, sticky="ew", pady=(0, 8))

status_label = tk.Label(grp_status, text="Ожидание запуска конвертации", anchor="w", bg="#1e1e1e", fg="#d4d4d4")
status_label.grid(row=0, column=0, padx=4, pady=4, sticky="w")

# === Описание кодека и всех параметров: на всю ширину окна под кнопками ===
grp_desc = ttk.LabelFrame(bottom, text="Подсказка", padding=8)
grp_desc.grid(row=2, column=0, sticky="ew")
grp_desc.columnconfigure(0, weight=1)

description_label = tk.Label(grp_desc, text="", font=("", 8), wraplength=760,
                             justify="left", anchor="nw", bg="#1e1e1e", fg="#d4d4d4")
description_label.grid(row=0, column=0, padx=4, pady=4, sticky="ew")


def _fit_description_wrap(event=None):
    """Держит подсказку по ширине окна: текст переносится, а не обрезается."""
    width = root.winfo_width()
    if width > 240:
        wrap = max(240, width - 80)
        if abs(int(description_label.cget("wraplength")) - wrap) >= 8:
            description_label.configure(wraplength=wrap)


root.bind("<Configure>", _fit_description_wrap, add="+")

# Привязываем обновление подсказки к изменению кодека
encoder_var.trace_add("write", update_description_by_encoder)
encoder_var.trace_add("write", lambda *_args: refresh_codec_list())

# Проверка пары FFmpeg/ffprobe при запуске: абсолютные пути и версии, без CWD-поиска
try:
    startup_tools = get_toolchain()
    tools_label.config(text=_tools_label_text(startup_tools))
    logger.info(output_encoders.format_toolchain(startup_tools))
except output_encoders.ToolError as ex:
    tools_label.config(text="FFmpeg/ffprobe не найдены")
    messagebox.showwarning("Внимание", f"FFmpeg/ffprobe не найдены: {ex}. "
                                       "Кнопки «Запустить» и «Тест» отключены. "
                                       "Нажмите «FFmpeg», чтобы скачать и установить пару.")
    start_button.config(state="disabled", bg="#3c3c3c")
    test_button.config(state="disabled", bg="#3c3c3c")

_ffmpeg_install_active = False


def _refresh_tools_after_install(install_root=None):
    global _toolchain_cache
    _toolchain_cache = None
    _verified_encoders.clear()
    try:
        diagnostics_cache.clear()
    except Exception:
        pass
    try:
        if install_root:
            bin_dir = os.path.join(str(install_root), "bin")
            tools = output_encoders.discover_toolchain(explicit_dir=bin_dir)
            expected = os.path.normcase(os.path.abspath(bin_dir))
            actual = os.path.normcase(os.path.dirname(os.path.abspath(tools.ffmpeg)))
            if actual != expected:
                raise output_encoders.ToolError(
                    f"новая пара не найдена в {bin_dir} (обнаружена в {actual})")
            _toolchain_cache = tools
        else:
            tools = get_toolchain(force=True)
    except output_encoders.ToolError as ex:
        tools_label.config(text="FFmpeg/ffprobe не найдены")
        start_button.config(state="disabled", bg="#3c3c3c")
        test_button.config(state="disabled", bg="#3c3c3c")
        logger.error(f"После установки FFmpeg не найден: {ex}")
        return None, str(ex)
    tools_label.config(text=_tools_label_text(tools))
    logger.info(output_encoders.format_toolchain(tools))
    return tools, ""


def install_ffmpeg_gui():
    """Кнопка «FFmpeg»: установка в тот же корень, откуда берётся FFmpeg."""
    global _ffmpeg_install_active
    if _ffmpeg_install_active:
        return
    if current_job_controller is not None and current_job_controller.active:
        messagebox.showwarning("FFmpeg", "Сначала дождитесь завершения текущего задания.")
        return
    try:
        current_tools = get_toolchain()
    except output_encoders.ToolError:
        current_tools = None
    env_dir = os.environ.get("VO_FFMPEG_DIR")
    if env_dir:
        install_root = output_ffmpeg_installer.active_install_root(
            Path(env_dir) / "ffmpeg.exe")
    else:
        # Кнопка всегда ставит в системный C:\ffmpeg; это тот же путь, который
        # приложение проверяет первым после VO_FFMPEG_DIR.
        install_root = output_ffmpeg_installer.default_install_root()
    _ffmpeg_install_active = True
    disable_settings()
    logger.info(f"Запущена установка/обновление FFmpeg в {install_root}")
    dialog = tk.Toplevel(root)
    dialog.title("FFmpeg")
    dialog.configure(bg="#1e1e1e")
    dialog.resizable(False, False)
    dialog.transient(root)
    cancel_event = threading.Event()

    tk.Label(dialog, text="Установка последней версии FFmpeg",
             bg="#1e1e1e", fg="#d4d4d4", font=("", 10, "bold")).pack(
        anchor="w", padx=12, pady=(12, 4))
    if current_tools is not None:
        current_text = ("Сейчас используется: FFmpeg " +
                        output_main_window.friendly_ffmpeg_version(
                            current_tools.ffmpeg_version))
    else:
        current_text = "Сейчас используется: FFmpeg не найден"
    current_var = tk.StringVar(value=current_text)
    new_var = tk.StringVar(value="Новая версия: определяется…")
    tk.Label(dialog, textvariable=current_var, bg="#1e1e1e", fg="#9a9a9a",
             anchor="w", justify="left", wraplength=480).pack(
        fill="x", padx=12)
    tk.Label(dialog, textvariable=new_var, bg="#1e1e1e", fg="#d4d4d4",
             anchor="w", justify="left", wraplength=480).pack(
        fill="x", padx=12, pady=(2, 4))
    tk.Label(dialog, text=f"Куда: {install_root / 'bin'}", bg="#1e1e1e",
             fg="#9a9a9a", anchor="w", justify="left", wraplength=480).pack(
        fill="x", padx=12, pady=(0, 2))
    status_var = tk.StringVar(value="Подготовка…")
    status_label = tk.Label(dialog, textvariable=status_var, bg="#1e1e1e",
                            fg="#d4d4d4", anchor="w", justify="left",
                            wraplength=480)
    status_label.pack(fill="x", padx=12, pady=4)
    progress = ttk.Progressbar(dialog, orient="horizontal", length=480,
                               mode="indeterminate")
    progress.pack(fill="x", padx=12, pady=8)
    progress.start(12)

    def request_cancel():
        if cancel_event.is_set():
            return
        cancel_event.set()
        status_var.set("Отмена: завершаем текущий шаг…")
        cancel_button.config(state="disabled")

    cancel_button = tk.Button(dialog, text="Отменить", bg="#3c3c3c", fg="#ffffff",
                              activebackground="#1177bb", activeforeground="#ffffff",
                              command=request_cancel)
    cancel_button.pack(anchor="e", padx=12, pady=(0, 12))
    dialog.protocol("WM_DELETE_WINDOW", request_cancel)
    dialog.update_idletasks()
    x = root.winfo_rootx() + max(0, (root.winfo_width() - dialog.winfo_width()) // 2)
    y = root.winfo_rooty() + max(0, (root.winfo_height() - dialog.winfo_height()) // 2)
    dialog.geometry(f"+{x}+{y}")
    try:
        dialog.grab_set()
    except Exception:
        pass

    events = queue.Queue()

    def worker():
        try:
            result = output_ffmpeg_installer.install_latest(
                install_root=str(install_root),
                progress=lambda stage, message, done, total: events.put(
                    ("progress", stage, message, done, total)),
                cancel=cancel_event.is_set,
            )
            events.put(("done", result))
        except output_ffmpeg_installer.InstallCancelled as ex:
            events.put(("cancelled", str(ex)))
        except Exception as ex:
            events.put(("error", str(ex)))

    def close_dialog():
        try:
            dialog.grab_release()
        except Exception:
            pass
        try:
            dialog.destroy()
        except Exception:
            pass

    def finish(result=None, error="", info=""):
        global _ffmpeg_install_active
        close_dialog()
        _ffmpeg_install_active = False
        enable_settings()
        tools, refresh_error = _refresh_tools_after_install(
            result.install_dir if result is not None else None)
        if error:
            logger.error(f"Установка FFmpeg: {error}")
            messagebox.showerror("FFmpeg", error)
        elif info:
            logger.info(f"Установка FFmpeg: {info}")
            messagebox.showinfo("FFmpeg", info)
        elif result is not None:
            logger.info(f"Установка FFmpeg: версия {result.version}, каталог {result.install_dir}, "
                        f"обновлено={result.updated}")
            if result.updated:
                messagebox.showinfo(
                    "FFmpeg",
                    f"Установлен FFmpeg {result.version}.\n\n"
                    f"Каталог: {result.install_dir}")
            else:
                messagebox.showinfo(
                    "FFmpeg",
                    f"Уже установлена последняя версия {result.version}.\n\n"
                    f"Каталог: {result.install_dir}")
        if refresh_error:
            messagebox.showwarning("FFmpeg", f"Установка завершена, но пара не найдена:\n{refresh_error}")

    def poll():
        try:
            item = events.get_nowait()
        except queue.Empty:
            if dialog.winfo_exists():
                dialog.after(100, poll)
            return
        kind = item[0]
        if kind == "progress":
            _, stage, message, done, total = item
            if stage == "download" and total:
                pct = 2 + int(78 * min(done or 0, total) / total)
                progress.stop()
                progress.configure(mode="determinate", maximum=100, value=pct)
                mib = 1024 * 1024
                status_var.set(f"{message} — {pct}% "
                               f"({(done or 0) // mib} из {total // mib} МБ)")
            elif stage == "download":
                status_var.set(message or "Скачивание FFmpeg")
                if str(progress.cget("mode")) != "indeterminate":
                    progress.configure(mode="indeterminate")
                progress.start(12)
            elif stage == "latest":
                new_var.set(f"Новая версия: "
                            f"{output_main_window.friendly_ffmpeg_version(message)} "
                            f"(последний релиз)")
                progress.stop()
                progress.configure(mode="determinate", maximum=100, value=2)
                status_var.set(f"Последняя версия: {message}")
            else:
                # Один общий прогресс по этапам; точный процент есть у скачивания.
                stage_pct = {
                    "version": 0, "verify": 84, "extract": 88,
                    "validate": 94, "install": 98, "done": 100,
                }.get(stage)
                if stage_pct is not None:
                    progress.stop()
                    progress.configure(mode="determinate", maximum=100, value=stage_pct)
                status_var.set(message or stage)
            dialog.after(50, poll)
        elif kind == "done":
            finish(result=item[1])
        elif kind == "cancelled":
            finish(info="Установка отменена.")
        else:
            finish(error=item[1])

    threading.Thread(target=worker, daemon=True).start()
    root.after(100, poll)


# V09: безопасные настройки интерфейса (без прав на удаление/медиа)
_loaded_ui_settings = None


def _load_ui_settings():
    global _loaded_ui_settings
    _loaded_ui_settings = output_main_window.load_into_widgets({
        "root": root,
        "encoder_options": encoder_options,
        "encoder_var": encoder_var,
        "preset_entry": preset_entry,
        "crf_entry": crf_entry,
        "height_entry": height_entry,
        "bitrate_entry": bitrate_entry,
        "min_bitrate_entry": min_bitrate_entry,
        "max_bitrate_entry": max_bitrate_entry,
        "folder_entry": folder_entry,
    }, screen_width=root.winfo_screenwidth(), screen_height=root.winfo_screenheight())
    if _loaded_ui_settings.status in ("corrupted", "readonly"):
        logger.warning(f"Настройки: {_loaded_ui_settings.status}: {_loaded_ui_settings.detail}")
    saved = getattr(_loaded_ui_settings.settings, "diagnostics", {}) or {}
    for name, data in saved.items():
        if not isinstance(data, dict):
            continue
        try:
            last_diagnostic_results[name] = output_diagnostics.DiagnosticResult(
                encoder=name,
                family=data.get("family", output_encoders.get_encoder(name).family),
                status=data.get("status", "error"),
                fps=data.get("fps"),
                detail=data.get("detail", ""),
                cached=True,
            )
        except Exception:
            continue
    refresh_codec_list()


def save_ui_settings():
    try:
        diagnostics = {
            name: {"family": item.family, "status": item.status,
                   "fps": item.fps, "detail": item.detail}
            for name, item in last_diagnostic_results.items()
        }
        ok, detail = output_main_window.save_from_widgets(root, {
            "encoder_var": encoder_var,
            "preset_entry": preset_entry,
            "crf_entry": crf_entry,
            "height_entry": height_entry,
            "bitrate_entry": bitrate_entry,
            "min_bitrate_entry": min_bitrate_entry,
            "max_bitrate_entry": max_bitrate_entry,
            "folder_entry": folder_entry,
        }, diagnostics=diagnostics)
        if not ok:
            logger.warning(f"Настройки не сохранены: {detail}")
    except Exception as ex:
        logger.warning(f"Настройки не сохранены: {ex}")


def on_app_close_with_settings():
    save_ui_settings()
    if on_app_close():  # значок убираем только после подтверждённого закрытия окна
        try:
            if tray_adapter is not None:
                tray_adapter.stop()
        except Exception:
            pass


def on_window_close():
    """X: активное задание — в трей; в простое — обычное закрытие."""
    tray_ready = (tray_adapter is not None and getattr(tray_adapter, "available", False)
                  and tray_adapter.state.registered)
    active = current_job_controller is not None and current_job_controller.active
    if output_main_window.window_close_action(tray_ready, active) == "withdraw":
        root.withdraw()
        return
    on_app_close_with_settings()


ui_commands = queue.Queue()
ui_poll_id = None


def _root_alive():
    try:
        return bool(root.winfo_exists())
    except Exception:
        return False


def _schedule_ui_poll():
    global ui_poll_id
    try:
        if _root_alive():
            ui_poll_id = root.after(100, poll_ui_commands)
    except Exception:
        ui_poll_id = None


def _cancel_ui_poll(event=None):
    global ui_poll_id
    if event is not None and event.widget is not root:
        return
    try:
        if ui_poll_id is not None:
            root.after_cancel(ui_poll_id)
    except Exception:
        pass
    ui_poll_id = None


def post_to_ui(command):
    ui_commands.put(command)  # pystray-поток не вызывает Tk напрямую


def poll_ui_commands():
    global ui_poll_id
    ui_poll_id = None
    while True:
        try:
            command = ui_commands.get_nowait()
        except queue.Empty:
            break
        try:
            command()
        except Exception as ex:
            logger.error(f"Команда трея: {ex}")
        if not _root_alive():
            return
    _schedule_ui_poll()


tray_adapter = output_tray.make_tray(output_tray.TrayHandlers(
    show=lambda: post_to_ui(root.deiconify),
    hide=lambda: post_to_ui(root.withdraw),
    stop=lambda: post_to_ui(stop_conversion),
    exit=lambda: post_to_ui(on_app_close_with_settings),
))
try:
    tray_adapter.start()  # при отсутствии pystray окно не скрывается
except Exception as ex:
    logger.warning(f"Трей недоступен: {ex}")


_load_ui_settings()
root.update_idletasks()
try:
    desired_w = min(max(main.winfo_reqwidth() + 24, 760), root.winfo_screenwidth() - 40)
    desired_h = min(max(main.winfo_reqheight() + 24, 520), root.winfo_screenheight() - 80)
    current = root.geometry().split("+")[0]
    cur_w, cur_h = (int(part) for part in current.split("x"))
    saved_geometry = bool((getattr(_loaded_ui_settings.settings, "geometry", "") or "").strip())
    # Нет сохранённой геометрии — подстраиваем под содержимое; сохранённую
    # компактную не затираем, но увеличиваем, если она меньше нужного.
    if not saved_geometry or cur_w < desired_w or cur_h < desired_h:
        root.geometry(f"{desired_w}x{desired_h}")
        _main_configure()
except Exception:
    pass
_schedule_ui_poll()
root.bind("<Destroy>", _cancel_ui_poll, add="+")
root.protocol("WM_DELETE_WINDOW", on_window_close)  # Сохранение настроек и владелец процессов

root.mainloop()  # Запуск главного цикла обработки событий
