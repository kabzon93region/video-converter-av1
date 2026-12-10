"""Загрузка/сохранение настроек в виджеты главного окна без побочных эффектов."""

from __future__ import annotations

import re

from vo_core import settings as cfg


def load_into_widgets(widgets, *, screen_width: int, screen_height: int):
    """Применяет настройки к переданным виджетам/переменным.

    widgets — словарь с ключами encoder_options, encoder_var, preset_entry,
    crf_entry, height_entry, folder_entry, root. Возвращает LoadResult.
    """
    loaded = cfg.load_settings()
    values = loaded.settings
    try:
        root = widgets.get("root")
        if root is not None and str(values.geometry or "").strip():
            root.geometry(cfg.safe_geometry(values.geometry, screen_width, screen_height))
        options = widgets.get("encoder_options") or ()
        encoder_var = widgets.get("encoder_var")
        if encoder_var is not None and values.encoder in options:
            encoder_var.set(values.encoder)
        for key, value in (("preset_entry", values.preset),
                           ("crf_entry", str(values.crf)),
                           ("height_entry", str(values.height_filter)),
                           ("bitrate_entry", str(values.bitrate)),
                           ("min_bitrate_entry", str(values.min_bitrate)),
                           ("max_bitrate_entry", str(values.max_bitrate))):
            entry = widgets.get(key)
            if entry is not None:
                entry.delete(0, "end")
                entry.insert(0, str(value))
        folder_entry = widgets.get("folder_entry")
        if folder_entry is not None and values.folder:
            folder_entry.delete(0, "end")
            folder_entry.insert(0, values.folder)
    except Exception as ex:  # UI-сбой не должен блокировать запуск
        return cfg.LoadResult(loaded.settings, "partial", loaded.path, str(ex))
    return loaded


def _widget_int(widgets, key, default):
    try:
        raw = str(widgets[key].get()).strip()
    except (KeyError, TypeError, AttributeError):
        return default
    if not raw:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return default


def save_from_widgets(root, widgets, diagnostics=None) -> tuple[bool, str]:
    values = cfg.Settings(
        encoder=str(widgets["encoder_var"].get()),
        preset=str(widgets["preset_entry"].get()).strip(),
        crf=_widget_int(widgets, "crf_entry", 30),
        height_filter=_widget_int(widgets, "height_entry", 720),
        bitrate=_widget_int(widgets, "bitrate_entry", 0),
        min_bitrate=_widget_int(widgets, "min_bitrate_entry", 0),
        max_bitrate=_widget_int(widgets, "max_bitrate_entry", 0),
        folder=str(widgets["folder_entry"].get()).strip(),
        geometry=root.geometry(),
        diagnostics=diagnostics or {},
    )
    return cfg.save_settings(values)


def codec_choice_label(name: str, item=None) -> str:
    """Подпись кодека в списке: результат последней пробы, а не только имя."""
    if item is None:
        return str(name)
    if item.status == "ok":
        if item.fps is None:
            return f"{name} — ok (fps нет)"
        return f"{name} — {float(item.fps):.1f} fps"
    if item.status == "unavailable":
        return f"{name} — недоступен"
    if item.status == "error":
        return f"{name} — ошибка"
    return f"{name} — {item.status}"


def codec_list_height(count: int, *, max_height: int = 20) -> int:
    """Высота выпадающего списка: все кодеки видны без скрытого нижнего края."""
    return max(1, min(int(count), int(max_height)))


def window_close_action(tray_ready: bool, active: bool) -> str:
    """X: активное задание — в трей; в простое — обычное закрытие."""
    return "withdraw" if (tray_ready and active) else "close"


def parameter_help_text() -> str:
    """Полный список полей окна в одном блоке подсказки."""
    return (
        "Все параметры окна:\n"
        "• «Тест» — короткая проверка кодека; результат попадает в список кодеков.\n"
        "• «FFmpeg» — скачать и установить последнюю версию в C:\\ffmpeg "
        "(заменяется только bin); PATH не меняется.\n"
        "• Кодек — целевой кодек; в списке показан результат последнего теста "
        "(fps или недоступность).\n"
        "• Preset и CRF/CQ — скорость и качество выбранного кодека; "
        "подробности в описании выше.\n"
        "• Потолок HEVC (4K) — только для HEVC: Мбит/с для 3840, пересчёт "
        "по высоте кадра; 0 — CRF/CQ; AV1→HEVC +20 %, но не выше потолка; "
        "если потолок выше исходника на 5+ Мбит/с — берётся исходный.\n"
        "• LP SVT — только libsvtav1: пусто — авто (1–3), вручную 1–6; "
        "меньше — меньше ОЗУ.\n"
        "• Высота — только видео с высотой не меньше указанной.\n"
        "• Кодек исх. — фильтр по кодекам источника через запятую; пусто — все.\n"
        "• Мин/Макс битр. — фильтр исходников по битрейту, Мбит/с; 0 — без ограничения.\n"
        "• Папка — «Обзор» выбирает папку, «Предпросмотр» показывает очередь.\n"
        "• Аудио и субтитры копируются без перекодирования.\n"
        "• Исходники сохраняются, если не включено удаление; результат публикуется "
        "рядом новым файлом.\n"
        "• Удалять исходник — только после успешной проверки результата, необратимо."
    )


def friendly_ffmpeg_version(value: str) -> str:
    """Короткая понятная версия: git-сборка с датой или обычный номер релиза."""
    text = str(value or "").strip()
    if not text:
        return "неизвестно"
    text = re.sub(r"^ffmpeg version\s+", "", text, flags=re.IGNORECASE)
    text = text.split(" Copyright", 1)[0].strip()
    match = re.match(r"N-(\d+)-g[0-9a-fA-F]+-(\d{8})", text)
    if match:
        date = match.group(2)
        try:
            formatted = f"{date[6:8]}.{date[4:6]}.{date[0:4]}"
        except Exception:
            formatted = date
        return f"N-{match.group(1)} (git-сборка от {formatted})"
    token = text.split()[0] if text.split() else ""
    return token or "неизвестно"


def target_info_text(encoder: str, bitrate_mbps=0, capped: bool = False, note: str = "") -> str:
    """Строка «Целевой» в статистике: кодек и фактический битрейт/режим качества."""
    if bitrate_mbps and int(bitrate_mbps) > 0:
        suffix = f" ({note})" if note else (" (по исходнику)" if capped else "")
        return f"Целевой: {encoder} | {int(bitrate_mbps)} Мбит/с{suffix}"
    return f"Целевой: {encoder} | CRF/CQ"
