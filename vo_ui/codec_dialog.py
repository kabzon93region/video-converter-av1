"""Немодальное окно диагностики кодеков: таблица, фильтр, явное применение."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from vo_core import diagnostics


class CodecDialog(tk.Toplevel):
    def __init__(self, master, results, *, on_apply=None, on_cancel=None, running=False,
                 source_note="", report_text="", on_clear_cache=None):
        super().__init__(master)
        self.title("Диагностика кодеков")
        self.geometry("860x560")
        self.results = list(results)
        self.on_apply = on_apply
        self.on_cancel = on_cancel
        self.running = running
        self.source_note = source_note
        self.report_text = report_text
        self.on_clear_cache = on_clear_cache
        self.filter_var = tk.StringVar(value="все")
        self._build()

    def _build(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="both", expand=True)
        row = ttk.Frame(top)
        row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="Семейство:").pack(side="left")
        families = ["все"] + sorted({item.family for item in self.results})
        combo = ttk.Combobox(row, values=families, textvariable=self.filter_var,
                             state="readonly", width=12)
        combo.pack(side="left", padx=6)
        combo.bind("<<ComboboxSelected>>", lambda _event: self._refresh())
        self.summary = ttk.Label(row, text="")
        self.summary.pack(side="left", padx=12)
        if self.source_note:
            self.source_label = ttk.Label(top, text=self.source_note, wraplength=820)
            self.source_label.pack(anchor="w", pady=(0, 4))
        else:
            self.source_label = None

        columns = ("encoder", "family", "status", "fps", "detail")
        self.tree = ttk.Treeview(top, columns=columns, show="headings", height=14)
        for column, title, width in (
            ("encoder", "Кодек", 130), ("family", "Семейство", 90),
            ("status", "Статус", 100), ("fps", "fps", 70), ("detail", "Подробности", 420),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._show_details())

        self.details = tk.Text(top, height=7, wrap="word", state="disabled")
        self.details.pack(fill="x", pady=(6, 0))
        if self.report_text:
            self.details.config(state="normal")
            self.details.insert("1.0", self.report_text)
            self.details.config(state="disabled")

        buttons = ttk.Frame(top)
        buttons.pack(fill="x", pady=(6, 0))
        self.apply_button = ttk.Button(buttons, text="Применить лучший",
                                       command=self._apply_best)
        self.apply_button.pack(side="left")
        self.cancel_button = None
        if self.running and self.on_cancel is not None:
            self.cancel_button = ttk.Button(buttons, text="Отменить тест",
                                            command=self._cancel)
            self.cancel_button.pack(side="left", padx=6)
        if self.on_clear_cache is not None:
            ttk.Button(buttons, text="Сбросить кэш",
                       command=self._clear_cache).pack(side="left", padx=6)
        ttk.Button(buttons, text="Закрыть", command=self.destroy).pack(side="right")
        self._refresh()

    def _refresh(self):
        family = self.filter_var.get()
        visible = diagnostics.family_filter(self.results, family)
        for item in self.tree.get_children():
            self.tree.delete(item)
        for item in visible:
            fps = f"{item.fps:.2f}" if item.fps is not None else "—"
            self.tree.insert("", "end", iid=item.encoder,
                             values=(item.encoder, item.family, item.status, fps,
                                     item.detail + (" (кэш)" if item.cached else "")))
        self.summary.config(text=f"Показано: {len(visible)} из {len(self.results)}")

    def _selected(self):
        selected = self.tree.selection()
        if not selected:
            return None
        return next((item for item in self.results if item.encoder == selected[0]), None)

    def _show_details(self):
        item = self._selected()
        if item is None:
            return
        self.details.config(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0",
                            f"{item.encoder} ({item.family})\n"
                            f"статус: {item.status}\n"
                            f"fps: {item.fps if item.fps is not None else '—'}\n"
                            f"кадры: {item.frames}, время: {item.elapsed:.2f} с\n"
                            f"{item.detail}")
        self.details.config(state="disabled")

    def _apply_best(self):
        visible = diagnostics.family_filter(self.results, self.filter_var.get())
        item = diagnostics.select_best(visible)
        if item is None:
            messagebox.showwarning("Диагностика", "В выбранном фильтре нет успешных проб.", parent=self)
            return
        if self.on_apply is not None:
            self.on_apply(item.encoder)
        self.destroy()

    def _cancel(self):
        if self.on_cancel is not None:
            self.on_cancel()
        if self.cancel_button is not None:
            self.cancel_button.config(state="disabled")

    def _clear_cache(self):
        if self.on_clear_cache is not None:
            self.on_clear_cache()
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.results = []
        self.details.config(state="normal")
        self.details.delete("1.0", "end")
        self.details.config(state="disabled")
        self.apply_button.config(state="disabled")
        self.summary.config(text="Кэш диагностики сброшен; нажмите «Тест» для обновления")


def show_codec_dialog(master, results, *, on_apply=None, on_cancel=None, running=False,
                      source_note="", report_text="", on_clear_cache=None):
    return CodecDialog(master, results, on_apply=on_apply, on_cancel=on_cancel,
                       running=running, source_note=source_note, report_text=report_text,
                       on_clear_cache=on_clear_cache)
