"""Сквозной прогон настоящего `vo.py`: GUI -> конвертация -> публикация.

Тест не заменяет ручную проверку GUI, но доказывает, что реальные виджеты,
поток конвертации и публикация без замены работают вместе. Окно открывается
на время теста (в интерактивной сессии Windows); без графической сессии тест
помечается skip.
"""

from __future__ import annotations

import os
import runpy
import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import support  # noqa: E402
from vo_core import process, storage, validation  # noqa: E402
from vo_core import diagnostics as output_diagnostics  # noqa: E402


def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


def _find_button(root, text):
    for widget in _walk(root):
        if widget.winfo_class() in ("Button", "TButton") and str(widget.cget("text")) == text:
            return widget
    return None


def _find_labelframe(root, text):
    for widget in _walk(root):
        if widget.winfo_class() == "TLabelframe" and str(widget.cget("text")) == text:
            return widget
    return None


def _layout_snapshot(root):
    """Геометрия нижнего блока: подсказка должна быть на всю ширину окна."""
    root.update_idletasks()
    legacy_buttons = [text for text in ("Скрыть фильтры", "Открыть логи", "В трей")
                      if _find_button(root, text) is not None]
    labels = [w for w in _walk(root) if w.winfo_class() in ("Label", "TLabel")]
    tools = next((w for w in labels
                  if str(w.cget("text")).startswith("FFmpeg:")), None)
    hint = next((w for w in labels
                 if "Все параметры окна:" in str(w.cget("text"))), None)
    if tools is None or hint is None:
        return {"error": "не найдены строка инструментов или подсказка",
                "legacy_buttons": legacy_buttons}
    desc_frame = hint.master
    bottom = desc_frame.master
    main = bottom.master
    return {
        "error": "",
        "legacy_buttons": legacy_buttons,
        "hint_text": str(hint.cget("text")),
        "root_geometry": root.geometry(),
        "ffmpeg_button": _find_button(root, "FFmpeg") is not None,
        "main_width": main.winfo_width(),
        "bottom_width": bottom.winfo_width(),
        "desc_width": desc_frame.winfo_width(),
        "hint_width": hint.winfo_width(),
        "hint_height": hint.winfo_height(),
        "hint_reqheight": hint.winfo_reqheight(),
        "tools_width": tools.winfo_width(),
        "tools_row": int(tools.grid_info()["row"]),
        "desc_row": int(desc_frame.grid_info()["row"]),
        "tools_sticky": str(tools.grid_info()["sticky"]),
        "desc_sticky": str(desc_frame.grid_info()["sticky"]),
    }


def _find_entry(parent, index=0):
    entries = [w for w in _walk(parent) if w.winfo_class() == "Entry"]
    return entries[index] if len(entries) > index else None


def _selector_value(widget):
    return str(widget.get()) if str(widget.winfo_class()) == "TCombobox" else str(widget.cget("text"))


def _select_option(menubutton, label):
    if str(menubutton.winfo_class()) == "TCombobox":
        values = [str(value) for value in menubutton.cget("values")]
        match = next((value for value in values
                      if value == label or value.startswith(label + " ")), None)
        if match is None:
            return False
        menubutton.set(match)
        menubutton.event_generate("<<ComboboxSelected>>")
        menubutton.update_idletasks()
        return True
    menu = menubutton.nametowidget(menubutton.cget("menu"))
    last = menu.index("end")
    if last is None:
        return False
    for index in range(last + 1):
        if str(menu.entrycget(index, "label")) == label:
            menu.invoke(index)
            return True
    return False


def run_app_conversion(work_dir, *, timeout=120, encoder_name="libx264", action="convert",
                       close_after_ms=None, preview_cancel_after_ms=None, height_value="1",
                       apply_test_best=False, test_cancel_after_ms=None,
                       cleanup_source=False, bitrate_value=0, crf_value=None):
    """Запускает настоящий vo.py с патчем mainloop и возвращает (итоги, события)."""
    import tkinter as tk
    from tkinter import messagebox

    events = []
    produced = {}

    def recorder(kind):
        def handler(title="", message="", *args, **kwargs):
            events.append({"kind": kind, "title": str(title), "message": str(message)})
            return "ok"

        return handler

    original_showinfo = messagebox.showinfo
    original_showwarning = messagebox.showwarning
    original_showerror = messagebox.showerror
    original_askyesno = messagebox.askyesno
    original_mainloop = tk.Tk.mainloop
    original_cwd = os.getcwd()

    def driver(root):
        state = {"started": False, "deadline": time.monotonic() + timeout}

        def trigger_close():
            handler = root.protocol("WM_DELETE_WINDOW")
            produced["closed"] = True
            if handler:
                root.tk.call(handler)

        def trigger_stop():
            stop = _find_button(root, "Отменить")
            if stop is not None:
                produced["stop_invoked"] = True
                stop.invoke()

        def poll():
            try:
                if action == "layout":
                    produced["layout"] = _layout_snapshot(root)
                    produced["result"] = "done"
                    root.after(100, root.quit)
                    return
                if "geometry" not in produced:
                    produced["geometry"] = root.geometry()
                    produced["screen"] = (root.winfo_screenwidth(), root.winfo_screenheight())
                if not state["started"]:
                    if action == "test":
                        folder_frame = _find_labelframe(root, "Папка с видео")
                        folder_entry = _find_entry(folder_frame) if folder_frame else None
                        if folder_entry is not None:
                            folder_entry.delete(0, "end")
                            folder_entry.insert(0, str(work_dir))
                        test_button = _find_button(root, "Тест")
                        if test_button is None:
                            raise RuntimeError("не найдена кнопка «Тест»")
                        menubutton = next((w for w in _walk(root) if w.winfo_class() in ("Menubutton", "TCombobox")), None)
                        if menubutton is not None:
                            produced["encoder_before"] = _selector_value(menubutton)
                        test_button.invoke()
                        state["started"] = True
                        if test_cancel_after_ms is not None:
                            root.after(int(test_cancel_after_ms), trigger_stop)
                        if close_after_ms is not None:
                            root.after(int(close_after_ms), trigger_close)
                    elif action == "preview":
                        folder_frame = _find_labelframe(root, "Папка с видео")
                        filters_frame = _find_labelframe(root, "Фильтры исходного")
                        encoder = next((w for w in _walk(root) if w.winfo_class() in ("Menubutton", "TCombobox")), None)
                        folder_entry = _find_entry(folder_frame) if folder_frame else None
                        height_entry = _find_entry(filters_frame) if filters_frame else None
                        preview_button = _find_button(root, "Предпросмотр")
                        if folder_entry is None or height_entry is None or encoder is None or preview_button is None:
                            raise RuntimeError("не найдены поле папки/высоты/кодек/кнопка предпросмотра")
                        if not _select_option(encoder, encoder_name):
                            raise RuntimeError(f"не удалось выбрать {encoder_name}")
                        folder_entry.delete(0, "end")
                        folder_entry.insert(0, str(work_dir))
                        height_entry.delete(0, "end")
                        height_entry.insert(0, str(height_value))
                        preview_button.invoke()
                        state["started"] = True
                        stop = _find_button(root, "Отменить")
                        produced["preview_stop_state"] = str(stop.cget("state")) if stop else "missing"
                        if preview_cancel_after_ms is not None:
                            root.after(int(preview_cancel_after_ms), trigger_stop)
                    else:
                        folder_frame = _find_labelframe(root, "Папка с видео")
                        filters_frame = _find_labelframe(root, "Фильтры исходного")
                        encoder = None
                        for widget in _walk(root):
                            if widget.winfo_class() in ("Menubutton", "TCombobox"):
                                encoder = widget
                                break
                        start = _find_button(root, "Запустить")
                        if not (folder_frame and filters_frame and encoder and start):
                            raise RuntimeError("не найдены виджеты главного окна")
                        folder_entry = _find_entry(folder_frame)
                        height_entry = _find_entry(filters_frame)
                        if folder_entry is None or height_entry is None:
                            raise RuntimeError("не найдены поля папки/высоты")
                        if not _select_option(encoder, encoder_name):
                            raise RuntimeError(f"не удалось выбрать {encoder_name}")
                        folder_entry.delete(0, "end")
                        folder_entry.insert(0, str(work_dir))
                        height_entry.delete(0, "end")
                        height_entry.insert(0, str(height_value))
                        if bitrate_value:
                            codec_frame = _find_labelframe(root, "Кодек и качество")
                            codec_entries = [w for w in _walk(codec_frame)
                                             if w.winfo_class() == "Entry"]
                            bitrate_entry = next(
                                w for w in codec_entries
                                if int(w.grid_info()["row"]) == 2
                                and int(w.grid_info()["column"]) == 1)
                            bitrate_entry.delete(0, "end")
                            bitrate_entry.insert(0, str(bitrate_value))
                            if crf_value is not None:
                                crf_entry = next(
                                    w for w in codec_entries
                                    if int(w.grid_info()["row"]) == 1
                                    and int(w.grid_info()["column"]) == 3)
                                crf_entry.delete(0, "end")
                                crf_entry.insert(0, str(crf_value))
                        if cleanup_source:
                            cleanup_check = next(
                                (w for w in _walk(root)
                                 if w.winfo_class() == "Checkbutton"
                                 and "Удалять исходник" in str(w.cget("text"))), None)
                            if cleanup_check is None:
                                raise RuntimeError("не найдена галочка удаления исходника")
                            cleanup_check.select()
                            root.update_idletasks()
                            produced["cleanup_selected"] = bool(
                                root.getvar(cleanup_check.cget("variable")))
                        start.invoke()
                        state["started"] = True
                else:
                    start = _find_button(root, "Запустить")
                    finished_titles = ("Готово", "Завершено с ошибками", "Информация",
                                       "Нет пригодных файлов", "Остановлено")
                    if start is not None and str(start.cget("state")) == "normal":
                        for window in _walk(root):
                            if window.winfo_class() != "Toplevel":
                                continue
                            title = window.title()
                            if title not in finished_titles:
                                continue
                            if any(item["title"] == title for item in events):
                                continue
                            parts = []
                            for child in _walk(window):
                                if child.winfo_class() in ("Text",):
                                    parts.append(child.get("1.0", "end"))
                                elif child.winfo_class() in ("Label", "TLabel"):
                                    parts.append(str(child.cget("text")))
                            events.append({"title": title, "message": "\n".join(parts),
                                           "kind": "warning" if "ошиб" in title.lower() else "info",
                                           "severity": "warning" if "ошиб" in title.lower() else "info"})
                            produced["summary_open"] = True
                            produced["summary_grab"] = root.grab_current()
                            produced["main_alive"] = bool(root.winfo_exists())
                        if action == "test" and (
                                any(item["title"] == "Результат теста" for item in events)
                                or any(w.winfo_class() == "Toplevel" for w in _walk(root))):
                            labels = [str(w.cget("text")) for w in _walk(root)
                                      if w.winfo_class() in ("Label", "TLabel")]
                            produced["dialog_labels"] = labels
                            for widget in _walk(root):
                                if widget.winfo_class() == "Toplevel":
                                    for child in _walk(widget):
                                        if child.winfo_class() == "Text":
                                            produced["dialog_text"] = child.get("1.0", "end")
                                            break
                            menubutton = next((w for w in _walk(root)
                                               if w.winfo_class() in ("Menubutton", "TCombobox")), None)
                            if menubutton is not None:
                                produced["encoder_after_without_apply"] = _selector_value(menubutton)
                                if str(menubutton.winfo_class()) == "TCombobox":
                                    produced["codec_values"] = [str(v) for v in menubutton.cget("values")]
                            apply_button = _find_button(root, "Применить лучший")
                            if apply_test_best and apply_button is not None:
                                produced["apply_best_invoked"] = True
                                apply_button.invoke()
                                root.update_idletasks()
                                if menubutton is not None:
                                    produced["encoder_after_apply"] = _selector_value(menubutton)
                            produced["result"] = "done"
                            root.after(150, root.quit)
                            return
                        if action == "preview":
                            if "preview_text" not in produced:
                                for widget in _walk(root):
                                    if widget.winfo_class() == "Toplevel":
                                        for child in _walk(widget):
                                            if child.winfo_class() == "Text":
                                                produced["preview_text"] = child.get("1.0", "end")
                                                break
                            if ("preview_text" in produced
                                    or any(item["title"] == "Остановлено" for item in events)):
                                produced["result"] = "done"
                                root.after(150, root.quit)
                                return
                        if any(item["title"] in finished_titles for item in events):
                            produced["labels"] = [
                                str(w.cget("text"))
                                for w in _walk(root)
                                if w.winfo_class() in ("Label", "TLabel")
                            ]
                            produced["result"] = "done"
                            root.after(150, root.quit)
                            return
                        if time.monotonic() > state["deadline"]:
                            produced["result"] = "no-summary"
                            root.quit()
                            return
                if time.monotonic() > state["deadline"]:
                    produced["result"] = "timeout"
                    root.quit()
                    return
            except Exception as ex:  # ошибка драйвера должна быть видна тесту
                produced["result"] = f"driver-error: {ex!r}"
                root.quit()
                return
            root.after(100, poll)

        root.after(300, poll)

    def patched_mainloop(self, *args, **kwargs):
        driver(self)
        return original_mainloop(self, *args, **kwargs)

    messagebox.showinfo = recorder("info")
    messagebox.showwarning = recorder("warning")
    messagebox.showerror = recorder("error")
    messagebox.askyesno = lambda *args, **kwargs: True  # подтверждаем остановку при закрытии
    tk.Tk.mainloop = patched_mainloop
    os.chdir(str(work_dir))
    _local = Path(work_dir) / "_localappdata"
    _local.mkdir(exist_ok=True)
    _old_local = os.environ.get("LOCALAPPDATA")
    _old_tray = os.environ.get("VO_DISABLE_TRAY")
    os.environ["LOCALAPPDATA"] = str(_local)
    os.environ["VO_DISABLE_TRAY"] = "1"
    namespace = None
    try:
        namespace = runpy.run_path(str(PROJECT_ROOT / "vo.py"), run_name="vo_under_test")
    finally:
        if _old_local is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = _old_local
        if _old_tray is None:
            os.environ.pop("VO_DISABLE_TRAY", None)
        else:
            os.environ["VO_DISABLE_TRAY"] = _old_tray
        os.chdir(original_cwd)
        tk.Tk.mainloop = original_mainloop
        messagebox.showinfo = original_showinfo
        messagebox.showwarning = original_showwarning
        messagebox.showerror = original_showerror
        messagebox.askyesno = original_askyesno
        if namespace:
            try:  # Закрываем файловый sink loguru, иначе Windows не даёт удалить logs/
                namespace["logger"].remove()
            except Exception:
                pass
            try:
                namespace["root"].destroy()
            except Exception:
                pass
    return produced, events


class AppEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.work = support.new_work_dir("app-flow")

    def tearDown(self):
        support.cleanup_work_dir(self.work)

    def test_gui_converts_fixture_without_touching_source(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover - среда без Tk
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover - среда без графической сессии
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        source_hash = support.sha256_file(source)

        produced, events = run_app_conversion(self.work, timeout=120)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        width, height = (int(part) for part in produced["geometry"].split("+")[0].split("x"))
        screen_w, screen_h = produced["screen"]
        self.assertGreaterEqual(width, 480)
        self.assertGreaterEqual(height, 360)
        self.assertLessEqual(width, min(900, screen_w))
        # Полная подсказка занимает несколько строк, поэтому окно выше прежних
        # 760 px; проверяем, что оно всё ещё помещается на экран.
        self.assertLessEqual(height, min(900, screen_h))
        self.assertTrue(produced.get("summary_open"), "итоговая сводка не открылась")
        self.assertIsNone(produced.get("summary_grab"),
                          "итоговая сводка не должна быть модальной")
        self.assertTrue(produced.get("main_alive"), "главное окно должно оставаться живым")
        self.assertFalse(
            [item for item in events if item["kind"] == "error"],
            f"приложение сообщило об ошибке: {events}",
        )
        final = self.work / "clip_x264.mp4"
        self.assertTrue(final.is_file(), "результат не опубликован")
        self.assertEqual(support.media_summary(final)["codec"], "h264")
        self.assertNotEqual(support.sha256_file(final), source_hash, "файл не перекодирован")
        self.assertEqual(support.sha256_file(source), source_hash, "исходник изменился")
        leftovers = [p.name for p in self.work.iterdir() if p.name.startswith(".vo-")]
        self.assertEqual(leftovers, [], f"остались рабочие файлы: {leftovers}")

        labels = produced.get("labels", [])
        self.assertGreaterEqual(labels.count("100.0%"), 2, f"прогресс не дошёл до 100%: {labels}")
        self.assertIn("Количество файлов: 1/1", labels)
        self.assertTrue(
            any(text.startswith("Время конвертации:") for text in labels),
            f"таймер не обновлялся: {labels}",
        )

        # Лог доказывает, что применён выбранный энкодер и рабочая команда, а не копия.
        logs = list((self.work / "logs").glob("*.log"))
        self.assertTrue(logs, "лог приложения не создан")
        text = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in logs)
        self.assertIn("-c:v libx264", text)
        self.assertIn("опубликована", text)

    def test_layout_hint_spans_window_and_legacy_buttons_removed(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        produced, events = run_app_conversion(self.work, timeout=30, action="layout")
        self.assertEqual(produced.get("result"), "done", events)
        layout = produced.get("layout", {})
        self.assertFalse(layout.get("error"), layout)
        self.assertEqual(layout["legacy_buttons"], [],
                         "старые кнопки должны быть удалены")
        self.assertTrue(layout["ffmpeg_button"], "кнопка FFmpeg должна быть в окне")
        self.assertIn("Все параметры окна:", layout["hint_text"])
        self.assertIn("Кодек исх.", layout["hint_text"])
        self.assertIn("Удалять исходник", layout["hint_text"])
        self.assertEqual(layout["hint_text"].count("Аудио и субтитры"), 1,
                         "общие строки не должны повторяться у каждого кодека")
        self.assertEqual(layout["hint_text"].count("Исходники сохраняются"), 1,
                         "общие строки не должны повторяться у каждого кодека")
        self.assertEqual(layout["tools_sticky"], "ew")
        self.assertEqual(layout["desc_sticky"], "ew")
        self.assertLess(layout["tools_row"], layout["desc_row"])
        # Нижний блок и подсказка занимают ширину окна, а не одной колонки.
        self.assertLessEqual(abs(layout["bottom_width"] - layout["main_width"]), 30,
                             layout)
        self.assertLessEqual(abs(layout["desc_width"] - layout["bottom_width"]), 30,
                             layout)
        self.assertGreaterEqual(layout["tools_width"], layout["bottom_width"] - 30,
                                layout)
        self.assertGreaterEqual(layout["hint_width"], layout["desc_width"] - 30,
                                layout)
        # Высота метки не меньше запрошенной: текст не обрезан.
        self.assertGreaterEqual(layout["hint_height"] + 1, layout["hint_reqheight"],
                                layout)

    def test_cleanup_source_only_after_successful_publish(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")
        support.ensure_fixtures()
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        produced, events = run_app_conversion(
            self.work, timeout=120, cleanup_source=True)
        self.assertEqual(produced.get("result"), "done", events)
        self.assertTrue(produced.get("cleanup_selected"))
        final = self.work / "clip_x264.mp4"
        self.assertTrue(final.is_file(), "результат не опубликован")
        self.assertFalse(source.exists(), "исходник должен быть удалён после publish")
        message = "\n".join(item.get("message", "") for item in events)
        self.assertIn("удалено исходников 1", message)
        self.assertNotIn("Не удалось удалить исходников", message)

    def test_second_run_skips_existing_result_and_own_scratch(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        sentinel = b"SENTINEL-MUST-NOT-CHANGE-48-BYTES" + b"x" * 16
        foreign = self.work / "clip_x264.mp4"
        foreign.write_bytes(sentinel)
        # Собственный scratch делаем полноценным видео >3 КБ: иначе тест прошёл бы
        # и без фильтра is_own_scratch (файл отсеялся бы по размеру).
        leftover = self.work / ".vo-0123456789ab.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", leftover)
        leftover_hash = support.sha256_file(leftover)

        produced, events = run_app_conversion(self.work, timeout=60)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        # Чужой файл на месте результата — это конфликт, а не «пустая папка»:
        # пользователь должен увидеть причину, а не «Пропущено при планировании».
        warnings = [item for item in events if item["title"] == "Нет пригодных файлов"]
        self.assertTrue(warnings, f"нет честного сообщения о конфликте: {events}")
        self.assertIn("конфликтов 1", warnings[0]["message"])
        self.assertIn("clip.mp4", warnings[0]["message"])
        self.assertIn("итоговый путь совпадает", warnings[0]["message"])
        self.assertNotIn("Нет файлов для конвертации", warnings[0]["message"])
        self.assertEqual(foreign.read_bytes(), sentinel, "чужой результат изменён")
        self.assertEqual(support.sha256_file(leftover), leftover_hash, "чужой scratch изменён")
        self.assertEqual(
            support.sha256_file(source),
            support.sha256_file(support.FIXTURES_DIR / "tiny_h264.mp4"),
            "исходник изменён",
        )

    def test_bitrate_mode_ignores_crf_zero(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")
        support.ensure_fixtures()
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.work / "clip.mp4")
        produced, events = run_app_conversion(
            self.work, timeout=120, encoder_name="libx265",
            bitrate_value=32, crf_value=0)
        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertFalse([item for item in events if item["kind"] == "error"], events)
        self.assertTrue((self.work / "clip_hevc.mp4").is_file())

    def test_hevc_source_reports_actual_x264_path(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        source = self.work / "clip_hevc.mkv"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_hevc.mkv", source)
        source_hash = support.sha256_file(source)

        produced, events = run_app_conversion(self.work, timeout=120)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertFalse([item for item in events if item["kind"] == "error"], events)
        actual = self.work / "clip_x264.mkv"  # _hevc снят, добавлен _x264
        self.assertTrue(actual.is_file(), "результат опубликован не под фактическим именем")
        self.assertEqual(support.media_summary(actual)["codec"], "h264")
        self.assertFalse((self.work / "clip_hevc_x264.mkv").exists(), "двойной суффикс")
        self.assertEqual(support.sha256_file(source), source_hash, "исходник изменён")
        reports = [item["message"] for item in events if item["title"] == "Готово"]
        self.assertTrue(reports, f"нет итогового отчёта: {events}")
        self.assertIn("clip_x264.mkv", reports[0], "отчёт не использует фактический путь")
        self.assertIn("Опубликовано файлов: 1", reports[0])

    def test_validation_rejection_prevents_publication(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        source_hash = support.sha256_file(source)
        calls = []

        def reject(work, expected, **kwargs):
            calls.append((str(work), expected))
            return validation.ValidationResult(
                False, [validation.CheckResult("тестовая проверка", False, "ok", "reject")],
                "тестовый отказ проверки",
            )

        with mock.patch("vo_core.validation.validate_output", side_effect=reject):
            produced, events = run_app_conversion(self.work, timeout=120)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertEqual(len(calls), 1, "validate_output не вызывался до публикации")
        self.assertFalse((self.work / "clip_x264.mp4").exists(), "невалидный результат опубликован")
        warnings = [item["message"] for item in events if item["title"] == "Завершено с ошибками"]
        self.assertTrue(warnings, f"нет честного отчёта об ошибке: {events}")
        self.assertIn("тестовый отказ проверки", warnings[0])
        self.assertEqual(support.sha256_file(source), source_hash, "исходник изменён")
        leftovers = [p.name for p in self.work.iterdir() if p.name.startswith(".vo-")]
        self.assertEqual(leftovers, [], f"невалидный scratch не удалён: {leftovers}")

    def test_disk_preflight_failure_prevents_conversion(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        source_hash = support.sha256_file(source)

        with mock.patch(
            "vo_core.storage.preflight_space",
            return_value=storage.SpaceVerdict(False, "тест: нет места"),
        ):
            produced, events = run_app_conversion(self.work, timeout=120)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertFalse((self.work / "clip_x264.mp4").exists(), "файл опубликован без места")
        warnings = [item["message"] for item in events if item["title"] == "Завершено с ошибками"]
        self.assertTrue(warnings, f"нет отчёта об ошибке: {events}")
        self.assertIn("недостаточно места", warnings[0])
        self.assertEqual(support.sha256_file(source), source_hash)
        leftovers = [p.name for p in self.work.iterdir() if p.name.startswith(".vo-")]
        self.assertEqual(leftovers, [], f"scratch создан при отказе preflight: {leftovers}")

    def test_cpu_libsvtav1_conversion_still_works(self):
        """Контроль A: обычная MP4 через программный CPU-энкодер остаётся рабочей."""
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")
        if not support.tool_path("ffmpeg") or "libsvtav1" not in (
            support.run_process([support.require_tool("ffmpeg"), "-hide_banner", "-encoders"]).stdout or ""
        ):
            self.skipTest("libsvtav1 отсутствует в сборке FFmpeg")

        support.ensure_fixtures()
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        source_hash = support.sha256_file(source)

        produced, events = run_app_conversion(self.work, timeout=180, encoder_name="libsvtav1")

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        errors = [item for item in events if item["kind"] == "error"]
        self.assertFalse(errors, events)
        final = self.work / "clip_av1.mp4"
        self.assertTrue(final.is_file(), f"результат AV1 не опубликован: {events}")
        self.assertEqual(support.media_summary(final)["codec"], "av1")
        self.assertEqual(support.sha256_file(source), source_hash, "исходник изменён")

    def test_cancel_during_sample_scan_reports_stopped(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        import time
        support.ensure_fixtures()
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.work / "clip.mp4")
        original = validation.probe_media_file

        called = []

        def slow_probe(*args, **kwargs):
            called.append(True)
            time.sleep(1.5)
            return original(*args, **kwargs)

        def fake_diag(tools, encoder, source, *, profile=None, **kwargs):
            return output_diagnostics.DiagnosticResult(
                encoder, output_diagnostics.encoders.get_encoder(encoder).family,
                "ok", fps=10.0, detail="fake",
            )

        with mock.patch.object(validation, "probe_media_file", side_effect=slow_probe), \
                mock.patch.object(output_diagnostics, "run_probe", side_effect=fake_diag):
            produced, events = run_app_conversion(
                self.work, timeout=30, action="test", test_cancel_after_ms=300,
            )
        self.assertTrue(called, "отмена не проверила путь скана сэмпла")
        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertTrue(any(item["title"] == "Остановлено" for item in events),
                        f"отмена скана выдана за успех: {events}")
        self.assertFalse(any(item["title"] == "Результат теста" for item in events))

    def test_codec_test_dialog_explicit_apply_and_source(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.work / "clip.mp4")

        def fake_probe(tools, encoder, source, *, profile=None, **kwargs):
            fps = 100.0 if encoder == "libx264" else 10.0
            return output_diagnostics.DiagnosticResult(
                encoder, output_diagnostics.encoders.get_encoder(encoder).family,
                "ok", fps=fps, detail="fake probe",
            )

        with mock.patch.object(output_diagnostics, "run_probe", side_effect=fake_probe):
            produced, events = run_app_conversion(
                self.work, timeout=60, action="test", apply_test_best=True,
            )

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertIn("Тест выполнен на", " ".join(produced.get("dialog_labels", [])))
        self.assertIn("Лучший", produced.get("dialog_text", ""))
        before = str(produced.get("encoder_before", "")).split(" — ")[0]
        after_without = str(produced.get("encoder_after_without_apply", "")).split(" — ")[0]
        self.assertEqual(before, after_without,
                         "кодек применился автоматически до явного нажатия")
        self.assertTrue(produced.get("apply_best_invoked"))
        self.assertTrue(str(produced.get("encoder_after_apply", "")).startswith("libx264"))
        self.assertTrue(any("libx264 — 100.0 fps" in value
                            for value in produced.get("codec_values", [])),
                        "результат теста не виден в списке кодеков")

    def test_exit_during_codec_test_is_bounded(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        class BlockingRunner:
            def __init__(self):
                self.run_calls = 0
                self.closed = False
                self.job_available = True
                self.job_error = ""

            def run(self, request, cancel=None, on_progress=None, on_tick=None, on_stderr_line=None):
                self.run_calls += 1
                while cancel is not None and not cancel.is_set():
                    time.sleep(0.02)
                return process.ProcessResult(cancelled=True, rc=1, normalized_rc=1)

            def close(self):
                self.closed = True

        fake_runner = BlockingRunner()
        with mock.patch(
            "vo_core.process.ProcessRunner", side_effect=lambda *args, **kwargs: fake_runner
        ):
            produced, events = run_app_conversion(
                self.work, timeout=30, action="test", close_after_ms=200
            )

        self.assertTrue(produced.get("closed"), f"окно не закрылось: {events}")
        self.assertGreaterEqual(fake_runner.run_calls, 1, "тест кодеков не запускался через контроллер")
        self.assertTrue(fake_runner.closed, "владелец процессов не закрыт при выходе")
        self.assertFalse(
            [item for item in events if item["title"] == "Готово"],
            "после выхода во время теста показано «Готово»",
        )
        self.assertEqual(
            [p.name for p in self.work.glob("test_video_*")], [],
            "во время теста остались тестовые файлы в CWD",
        )

    def test_preview_button_shows_queue_without_conversion(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        for name in ("a.mp4", "b.mp4"):
            shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.work / name)
        (self.work / "b_x264.mp4").write_bytes(b"F" * 48)

        produced, events = run_app_conversion(self.work, timeout=120, action="preview")

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        text = produced.get("preview_text", "")
        self.assertIn("Файлов найдено: 3", text)
        self.assertIn("конфликтов: 1", text)
        self.assertIn("к конвертации: 1", text)
        self.assertIn("b_x264.mp4", text)
        self.assertFalse((self.work / "a_x264.mp4").exists(), "предпросмотр запустил конвертацию")
        self.assertEqual((self.work / "b_x264.mp4").read_bytes(), b"F" * 48)

    def test_all_invalid_report_shows_probe_errors(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        (self.work / "d.mp4").write_bytes(b"NOT-A-MEDIA" * 400)

        produced, events = run_app_conversion(self.work, timeout=120)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        warnings = [item["message"] for item in events if item["title"] == "Завершено с ошибками"]
        self.assertTrue(warnings, f"ошибка пробы выдана за «Нет файлов»: {events}")
        self.assertIn("проба не удалась", warnings[0])
        self.assertNotIn("Нет файлов для конвертации", warnings[0])
        self.assertEqual([p.name for p in self.work.glob("*_x264.mp4")], [])

    def test_all_filtered_report_names_reason(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.work / "clip.mp4")

        produced, events = run_app_conversion(self.work, timeout=60, height_value="5000")

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        warnings = [item for item in events if item["title"] == "Нет пригодных файлов"]
        self.assertTrue(warnings, f"все файлы отсеяны, а причина не названа: {events}")
        self.assertIn("высота 120 меньше 5000", warnings[0]["message"])
        self.assertNotIn("Нет файлов для конвертации", warnings[0]["message"])
        self.assertTrue(
            any("Нет файлов после фильтров" in str(label) for label in produced.get("labels", [])),
            f"статус задания выдаёт ложное «Готово»: {produced.get('labels')}",
        )
        self.assertEqual([p.name for p in self.work.glob("*_x264.mp4")], [])

    def test_hevc_10bit_source_preserves_bit_depth(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        import subprocess
        ffmpeg = support.require_tool("ffmpeg")
        source = self.work / "tenbit.mkv"
        completed = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
             "-t", "0.6", "-pix_fmt", "yuv420p10le",
             "-c:v", "libx265", "-preset", "ultrafast",
             "-x265-params", "log-level=error", str(source)],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

        produced, events = run_app_conversion(
            self.work, timeout=90, encoder_name="libx265", action="convert",
        )
        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        finals = list(self.work.glob("*_hevc.mkv"))
        self.assertEqual(len(finals), 1, [p.name for p in self.work.iterdir()])
        facts = validation.probe_media_file(str(finals[0]))
        self.assertEqual(facts.video_codec, "hevc")
        self.assertEqual(facts.bit_depth, 10, "HEVC 10-bit потерян при конвертации")
        self.assertEqual((facts.width, facts.height), (320, 240))

    def test_stream_policy_blocks_10bit_before_encode(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        import subprocess
        ffmpeg = support.require_tool("ffmpeg")
        source = self.work / "tenbit.mp4"
        completed = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10",
             "-t", "0.5", "-pix_fmt", "yuv420p10le",
             "-c:v", "libx265", "-preset", "ultrafast",
             "-x265-params", "log-level=error", str(source)],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

        produced, events = run_app_conversion(self.work, timeout=60, encoder_name="hevc_mf")
        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        warnings = [item for item in events if item["title"] == "Завершено с ошибками"]
        self.assertTrue(warnings, f"10-bit не заблокирован политикой: {events}")
        self.assertIn("политика потоков", warnings[0]["message"])
        self.assertIn("10-bit", warnings[0]["message"])
        self.assertEqual([p.name for p in self.work.glob("*_hevc.mp4")], [])

    def test_preview_can_be_cancelled(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        for index in range(40):
            shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.work / f"clip{index:02d}.mp4")

        produced, events = run_app_conversion(
            self.work, timeout=60, action="preview", preview_cancel_after_ms=50
        )

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertEqual(produced.get("preview_stop_state"), "normal",
                         "кнопка «Отменить» недоступна во время предпросмотра")
        self.assertTrue(produced.get("stop_invoked"))
        self.assertTrue(any(item["title"] == "Остановлено" for item in events),
                        f"нет честной отмены предпросмотра: {events}")
        self.assertNotIn("preview_text", produced, "после отмены показан готовый предпросмотр")
        self.assertEqual([p.name for p in self.work.glob("*_x264.mp4")], [])

    def test_conflict_report_has_correct_denominator_and_details(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        for name in ("a.mp4", "a_av1.mp4", "b.mp4", "c.mp4"):
            shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", self.work / name)
        # Чужие результаты: b/c конфликтуют с источниками, a_av1 — с a по имени.
        (self.work / "b_x264.mp4").write_bytes(b"F" * 48)
        (self.work / "c_x264.mp4").write_bytes(b"F" * 48)
        source_hashes = {
            name: support.sha256_file(self.work / name)
            for name in ("a.mp4", "a_av1.mp4", "b.mp4", "c.mp4")
        }

        produced, events = run_app_conversion(self.work, timeout=120)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        warnings = [item["message"] for item in events if item["title"] == "Завершено с ошибками"]
        self.assertTrue(warnings, f"нет отчёта о конфликтах: {events}")
        message = warnings[0]
        self.assertIn("конфликтов 3", message)
        self.assertIn("из 6 найденных файлов", message, "неверный знаменатель отчёта")
        self.assertIn("Проблемные файлы:", message)
        self.assertNotIn("Проблемные файлы:\n—", message, "список конфликтов пуст")
        self.assertTrue((self.work / "a_x264.mp4").is_file())
        self.assertEqual((self.work / "b_x264.mp4").read_bytes(), b"F" * 48)
        self.assertEqual((self.work / "c_x264.mp4").read_bytes(), b"F" * 48)
        for name, digest in source_hashes.items():
            self.assertEqual(support.sha256_file(self.work / name), digest, f"исходник {name} изменён")

    def test_disk_monitor_failure_stops_current_file(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        source_hash = support.sha256_file(source)

        class FailingMonitor:
            def check(self, dest_dir, scratch_path=None):
                return storage.DiskCheck(False, "тест: место кончилось")

        with mock.patch("vo_core.storage.DISK_CHECK_INTERVAL_SECONDS", 0.0), mock.patch(
            "vo_core.storage.DiskMonitor", side_effect=lambda *args, **kwargs: FailingMonitor()
        ):
            produced, events = run_app_conversion(self.work, timeout=120)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertFalse((self.work / "clip_x264.mp4").exists(), "файл опубликован после остановки по диску")
        warnings = [item["message"] for item in events if item["title"] == "Завершено с ошибками"]
        self.assertTrue(warnings, f"нет отчёта об остановке по диску: {events}")
        self.assertIn("остановлено из-за нехватки места", warnings[0])
        self.assertEqual(support.sha256_file(source), source_hash)
        leftovers = [p.name for p in self.work.iterdir() if p.name.startswith(".vo-")]
        self.assertEqual(leftovers, [], f"scratch не убран после остановки: {leftovers}")

    def test_cancel_before_publish_prevents_publication(self):
        try:
            import tkinter as tk
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"Tkinter недоступен: {ex}")
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except Exception as ex:  # pragma: no cover
            self.skipTest(f"нет графической сессии: {ex}")

        support.ensure_fixtures()
        source = self.work / "clip.mp4"
        shutil.copyfile(support.FIXTURES_DIR / "tiny_h264.mp4", source)
        source_hash = support.sha256_file(source)

        class CancelledGate:
            def request_cancel(self):
                return True

            def acquire_publish(self):
                return False

            def release(self):
                pass

        with mock.patch("vo_core.storage.PublishGate", side_effect=lambda: CancelledGate()):
            produced, events = run_app_conversion(self.work, timeout=120, cleanup_source=True)

        self.assertEqual(produced.get("result"), "done", f"события: {events}")
        self.assertFalse((self.work / "clip_x264.mp4").exists(), "публикация после отмены")
        self.assertTrue(source.exists(), "исходник удалён при отмене до публикации")
        self.assertEqual(support.sha256_file(source), source_hash, "исходник изменён при отмене")
        warnings = [item["message"] for item in events if item["title"] in ("Завершено с ошибками", "Остановлено")]
        self.assertTrue(warnings, f"нет отчёта об отмене: {events}")
        self.assertIn("остановлено до публикации", warnings[0])
        self.assertEqual(support.sha256_file(source), source_hash)
        leftovers = [p.name for p in self.work.iterdir() if p.name.startswith(".vo-")]
        self.assertEqual(leftovers, [], f"scratch не убран после отмены: {leftovers}")


if __name__ == "__main__":
    unittest.main(verbosity=2)


