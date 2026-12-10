"""Необязательный Linux GUI. Конвертация и проверки выполняются через vo_cli."""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


SCHEMA_VERSION = 1
COUNTS = ("converted", "skipped", "conflict", "failed", "cancelled")
ENCODERS = ("libx265", "hevc_nvenc")
MAX_MESSAGE_BYTES = 8 * 1024 * 1024
MAX_STDERR_BYTES = 8192
STOP_GRACE = 12.0
FORCE_GRACE = 8.0
COMMAND_LABELS = {"doctor": "Проверка окружения", "diagnose": "Проба кодирования",
                  "plan": "Предпросмотр очереди", "convert": "Конвертация"}


@dataclass(frozen=True)
class Options:
    source: str = ""
    output_dir: str = ""
    encoder: str = "libx265"
    preset: str = ""
    bitrate: str = "0"
    gpu_uuid: str = ""


def cli_args(command: str, options: Options, *, sample: str = "", report: str = "") -> list[str]:
    """Создаёт argv; все правила обработки входа и результата остаются в CLI."""
    if command == "doctor":
        return ["doctor", "--json"]
    if command not in ("plan", "convert", "diagnose") or options.encoder not in ENCODERS:
        raise ValueError("Не выбран поддерживаемый способ кодирования.")
    entry = sample if command == "diagnose" else options.source
    if not entry or (command != "diagnose" and not options.output_dir):
        raise ValueError("Укажи источник и отдельную папку результата.")
    args = [command, "--input", os.path.abspath(entry), "--encoder", options.encoder,
            "--bitrate", options.bitrate.strip() or "0"]
    if options.preset.strip():
        args.extend(["--preset", options.preset.strip()])
    if command == "diagnose":
        args.append("--json")
        if options.output_dir and os.path.isdir(options.output_dir):
            args.extend(["--output-dir", os.path.abspath(options.output_dir)])
        else:
            args.append("--quick")
    else:
        args.extend(["--output-dir", os.path.abspath(options.output_dir), "--min-height", "0"])
        if command == "plan":
            args.append("--json")
        else:
            args.append("--jsonl")
            if report:
                args.extend(["--report", os.path.abspath(report)])
    if command != "plan" and options.encoder == "hevc_nvenc":
        if not options.gpu_uuid:
            raise ValueError("Для NVENC выбери видеокарту из списка обнаруженных карт.")
        args.extend(["--gpu", options.gpu_uuid])
    return args


def _xdg(name: str, default: str) -> Path:
    candidate = Path(os.environ.get(name, ""))
    return (candidate if candidate.is_absolute() else Path.home() / default) / "video-organizer"


def config_path() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "linux-gui.json"


def load_options() -> Options:
    try:
        with config_path().open(encoding="utf-8") as settings:
            data = json.loads(settings.read(64 * 1024 + 1))
        if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
                or data["schema_version"] != SCHEMA_VERSION):
            return Options()
        defaults = Options()
        values = {key: data.get(key, getattr(defaults, key)) for key in vars(defaults)}
        values = {key: value if isinstance(value, str) and "\0" not in value and len(value) <= 4096
                  else getattr(defaults, key) for key, value in values.items()}
        if values["encoder"] not in ENCODERS:
            values.update(encoder=defaults.encoder, preset="", gpu_uuid="")
        return Options(**values)
    except (OSError, ValueError):
        return Options()


def save_options(options: Options) -> None:
    path = config_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".gui-settings-", delete=False) as stream:
            temp = Path(stream.name)
            json.dump({"schema_version": SCHEMA_VERSION, **vars(options)}, stream, ensure_ascii=False)
        os.replace(temp, path)  # Это собственные настройки, а не медиа или отчёт CLI.
        temp = None
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def new_report_path() -> str:
    folder = _xdg("XDG_STATE_HOME", ".local/state") / "reports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return str(folder / ("run-" + uuid.uuid4().hex + ".json"))


@dataclass(frozen=True)
class CommandResult:
    command: str
    rc: int
    document: dict | None = None
    stderr: str = ""
    issue: str = ""
    forced: bool = False

    @property
    def successful(self) -> bool:
        doc = self.document or {}
        version, exit_code = doc.get("schema_version"), doc.get("exit_code")
        if (self.rc != 0 or self.issue or doc.get("command") != self.command
                or type(version) is not int or version != SCHEMA_VERSION
                or type(exit_code) is not int or exit_code != 0):
            return False
        if self.command == "convert":
            return (doc.get("event") == "summary" and doc.get("status") == "ok"
                    and all(type(doc.get(key)) is int and doc[key] >= 0 for key in COUNTS)
                    and all(doc[key] == 0 for key in ("conflict", "failed", "cancelled"))
                    and not doc.get("report_error"))
        if self.command == "diagnose":
            return doc.get("ok") is True and doc.get("status") == "ok" and _positive(doc.get("frames"))
        if self.command == "plan":
            return (isinstance(doc.get("entries"), list) and doc.get("disk_ok") is True
                    and not any(doc.get(key) for key in ("blocked", "failed", "conflicts", "cancelled")))
        return isinstance(doc.get("encoders"), dict) and bool(doc.get("tools"))

    @property
    def cancelled(self) -> bool:
        return not self.issue and not self.forced and self.rc in (129, 130, 143)


def _positive(value) -> bool:
    return type(value) is int and value > 0


class Mailbox:
    """Прогресс ограничен; выход дочернего процесса передаётся ровно один раз."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict] = deque(maxlen=32)
        self._result: CommandResult | None = None

    def progress(self, event: dict) -> None:
        with self._lock:
            self._events.append(event)

    def finish(self, result: CommandResult) -> None:
        with self._lock:
            self._result = result

    def poll(self) -> tuple[list[dict], CommandResult | None]:
        with self._lock:
            events, result = list(self._events), self._result
            self._events.clear()
            self._result = None
            return events, result


class _Response:
    def __init__(self, command: str, on_event: Callable[[dict], None]):
        self.command = command
        self.on_event = on_event
        self.pending = bytearray()
        self.document: dict | None = None
        self.error = ""
        self.job_id: str | None = None
        self.last_seq = 0

    def feed(self, chunk: bytes) -> None:
        if self.error:
            return
        self.pending.extend(chunk)
        while (end := self.pending.find(b"\n")) >= 0:
            line = bytes(self.pending[:end])
            del self.pending[:end + 1]
            self._line(line)
            if self.error:
                return
        if len(self.pending) > MAX_MESSAGE_BYTES:
            self.error = "Ответ CLI слишком велик для окна. Используй CLI для этой очереди."
            self.pending.clear()

    def finish(self) -> None:
        if self.pending and not self.error:
            self._line(bytes(self.pending))
        self.pending.clear()

    def _line(self, line: bytes) -> None:
        if not line.strip():
            return
        try:
            if len(line) > MAX_MESSAGE_BYTES:
                raise ValueError("слишком большой ответ")
            event = json.loads(line)
            if (not isinstance(event, dict) or type(event.get("schema_version")) is not int
                    or event["schema_version"] != SCHEMA_VERSION or event.get("command") != self.command
                    or self.document is not None):
                raise ValueError("неожиданный ответ")
            if self.command != "convert" or (event.get("event") is None and event.get("error")):
                self.document = event
                return
            seq, job_id = event.get("seq"), event.get("job_id")
            if not isinstance(job_id, str) or not job_id or not _positive(seq) or seq <= self.last_seq:
                raise ValueError("нарушен порядок событий")
            if self.job_id is not None and job_id != self.job_id:
                raise ValueError("получены события другого задания")
            if self.job_id is None and event.get("event") != "started":
                raise ValueError("нет события запуска")
            self.job_id, self.last_seq = job_id, seq
            if event.get("event") == "summary":
                self.document = event
            else:
                self.on_event(event)
        except (ValueError, UnicodeError) as ex:
            self.error = f"Не удалось прочитать ответ CLI: {ex}"


def run_cli(argv: list[str], cancel: threading.Event, on_event: Callable[[dict], None], *,
            executable: tuple[str, ...] | None = None) -> CommandResult:
    """В рабочем потоке читает оба pipe, направляет SIGINT CLI и забирает ребёнка."""
    command = argv[0]
    prefix = executable or (sys.executable, "-m", "vo_cli")
    response = _Response(command, on_event)
    stderr = bytearray()
    forced, term = False, False
    stop_at = exited_at = None
    supervisor_issue = ""
    try:
        child = subprocess.Popen((*prefix, *argv), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env={**os.environ, "PYTHONUTF8": "1"}, start_new_session=True)
    except OSError as ex:
        return CommandResult(command, 4, issue=f"Не удалось запустить CLI: {ex}")
    try:
        with selectors.DefaultSelector() as sel:
            for pipe, label in ((child.stdout, "stdout"), (child.stderr, "stderr")):
                os.set_blocking(pipe.fileno(), False)
                sel.register(pipe, selectors.EVENT_READ, label)
            while True:
                rc = child.poll()
                now = time.monotonic()
                if rc is not None:
                    exited_at = now if exited_at is None else exited_at
                    if not sel.get_map():
                        break
                    if now - exited_at > 1.0:
                        supervisor_issue = "CLI завершился, но его каналы не закрылись."
                        break
                elif cancel.is_set() or response.error:
                    if stop_at is None:
                        stop_at = now
                        child.send_signal(signal.SIGINT)
                    elif not term and now >= stop_at + STOP_GRACE:
                        term = True
                        child.terminate()
                    elif not forced and now >= stop_at + STOP_GRACE + FORCE_GRACE:
                        forced = True
                        child.kill()
                    elif forced and now >= stop_at + STOP_GRACE + FORCE_GRACE + 3.0:
                        supervisor_issue = "CLI не подтвердил остановку; проверь фоновые процессы."
                        break
                for key, _ in sel.select(timeout=0.1):
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        sel.unregister(key.fileobj)
                        key.fileobj.close()
                    elif key.data == "stdout":
                        response.feed(chunk)
                    else:
                        stderr.extend(chunk)
                        if len(stderr) > MAX_STDERR_BYTES:
                            del stderr[:-MAX_STDERR_BYTES]
            response.finish()
    except (OSError, ValueError) as ex:
        supervisor_issue = f"Ошибка связи с CLI: {ex}"
    finally:
        if child.poll() is None:
            child.kill()
            forced = True
        for pipe in (child.stdout, child.stderr):
            pipe.close()
        try:
            rc = child.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            rc = 4
            supervisor_issue = "Не удалось дождаться CLI; проверь фоновые процессы."
    if forced and not supervisor_issue:
        supervisor_issue = "CLI пришлось завершить принудительно; проверь фоновые процессы и результат."
    if rc == 0 and response.document is None and not response.error:
        supervisor_issue = supervisor_issue or "CLI завершился без итогового отчёта."
    return CommandResult(command, rc, response.document, stderr.decode("utf-8", errors="replace"),
                         supervisor_issue or response.error, forced)


def _describe(result: CommandResult) -> list[str]:
    doc = result.document or {}
    lines = []
    if result.command == "plan" and "entries" in doc:
        lines.append("Найдено: {total_found}; в очереди: {ready}; пропущено: {skipped}; "
                     "конфликты: {conflicts}; ошибки: {failed}; блокировки: {blocked}".format_map(
                         {key: doc.get(key, "—") for key in (
                             "total_found", "ready", "skipped", "conflicts", "failed", "blocked")}))
        marks = {"ready": "В очереди", "skipped": "Пропуск", "conflict": "Конфликт",
                 "blocked": "Блокировка", "invalid": "Ошибка"}
        entries = doc.get("entries") or []
        for entry in entries[:200]:
            if isinstance(entry, dict):
                mark = marks.get(entry.get("status"), entry.get("status", "—"))
                lines.append(f"[{mark}] {entry.get('source', '—')} → {entry.get('final') or '—'}"
                             + (f"  —  {entry['reason']}" if entry.get("reason") else ""))
        if len(entries) > 200:
            lines.append(f"… и ещё {len(entries) - 200}")
        if doc.get("disk_reason"):
            lines.append(str(doc["disk_reason"]))
    elif result.command == "convert" and doc.get("event") == "summary":
        lines.append("Готовые файлы: {} · пропущено: {} · конфликты: {} · ошибки: {} · отменено: {}".format(
            *(doc.get(key, "—") for key in COUNTS)))
    elif result.command == "diagnose" and "sink" in doc:
        lines.append(("Контейнерная проба" if doc["sink"] == "container" else "Быстрая проба без файла")
                     + f": кадров {doc.get('frames', '—')}, FPS {doc.get('fps') or '—'}. "
                     + "Проверен только выбранный отрывок.")
    for value in (result.issue, doc.get("error"), doc.get("detail"), doc.get("report_error")):
        if value:
            lines.append(str(value))
    if not result.successful and result.stderr.strip() and result.command != "doctor":
        lines.append("Последние строки журнала:\n" + "\n".join(result.stderr.strip().splitlines()[-8:]))
    return lines


class Window:
    def __init__(self, root, tk, ttk, filedialog) -> None:
        self.root, self.tk, self.ttk, self.filedialog = root, tk, ttk, filedialog
        options = load_options()
        self.source = tk.StringVar(value=options.source)
        self.output = tk.StringVar(value=options.output_dir)
        self.encoder = tk.StringVar(value=options.encoder)
        self.preset = tk.StringVar(value=options.preset)
        self.bitrate = tk.StringVar(value=options.bitrate)
        self.gpu = tk.StringVar()
        self.selected_uuid = options.gpu_uuid
        self.status = tk.StringVar(value="Проверка окружения…")
        self.help = tk.StringVar(value="Исходные файлы не изменяются. 0 Мбит/с — режим качества.")
        self.devices: dict[str, str] = {}
        self.available: tuple[str, ...] = ()
        self.mailbox: Mailbox | None = None
        self.cancel: threading.Event | None = None
        self.report = ""
        self.close_requested = False
        self.mode = ""
        self.controls = []
        root.title("Конвертер видео — Linux")
        root.minsize(620, 420)
        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(8, weight=1)
        ttk.Label(frame, text="Источник").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self._entry(frame, self.source, row=0)
        self._button(frame, "Файл…", self._file, 0, 2)
        self._button(frame, "Папка…", self._directory, 0, 3)
        ttk.Label(frame, text="Куда сохранить").grid(row=1, column=0, sticky="w")
        self._entry(frame, self.output, row=1)
        self._button(frame, "Обзор…", self._output, 1, 2, span=2)
        ttk.Label(frame, text="Энкодер HEVC").grid(row=2, column=0, sticky="w")
        self.enc_box = ttk.Combobox(frame, state="readonly", textvariable=self.encoder, values=())
        self.enc_box.grid(row=2, column=1, sticky="ew", padx=4, pady=3)
        self.enc_box.bind("<<ComboboxSelected>>", self._select_encoder)
        self._button(frame, "Проверить окружение", lambda: self.start("doctor"), 2, 2, span=2)
        ttk.Label(frame, text="Видеокарта").grid(row=3, column=0, sticky="w")
        self.gpu_box = ttk.Combobox(frame, state="disabled", textvariable=self.gpu, values=())
        self.gpu_box.grid(row=3, column=1, columnspan=3, sticky="ew", padx=4, pady=3)
        ttk.Label(frame, text="Пресет").grid(row=4, column=0, sticky="w")
        self._entry(frame, self.preset, row=4)
        ttk.Label(frame, text="Мбит/с").grid(row=4, column=2, sticky="e", padx=4)
        bitrate = ttk.Entry(frame, textvariable=self.bitrate, width=10)
        bitrate.grid(row=4, column=3, sticky="ew", padx=4)
        self.controls.append(bitrate)
        ttk.Label(frame, textvariable=self.help, wraplength=660, justify="left").grid(
            row=5, column=0, columnspan=4, sticky="w", pady=6)
        ttk.Label(frame, textvariable=self.status, wraplength=660, justify="left").grid(
            row=6, column=0, columnspan=4, sticky="w")
        self.progress = ttk.Progressbar(frame, maximum=100)
        self.progress.grid(row=7, column=0, columnspan=4, sticky="ew", pady=6)
        details = ttk.Frame(frame)
        details.grid(row=8, column=0, columnspan=4, sticky="nsew")
        self.details = tk.Text(details, height=12, wrap="word", state="disabled")
        scrollbar = ttk.Scrollbar(details, command=self.details.yview)
        self.details.configure(yscrollcommand=scrollbar.set)
        self.details.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        actions = ttk.Frame(frame)
        actions.grid(row=9, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        self.work_buttons = []
        for title, command in (("Проба кодирования…", "diagnose"), ("Предпросмотр", "plan"),
                               ("Конвертировать", "convert")):
            button = ttk.Button(actions, text=title, command=lambda key=command: self.start(key))
            button.pack(side="left", padx=(0, 5))
            self.work_buttons.append(button)
        self.stop = ttk.Button(actions, text="Остановить", command=self.request_stop)
        self.stop.pack(side="right")
        self._refresh()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(20, lambda: self.start("doctor"))
        root.after(80, self.poll)

    def _entry(self, parent, variable, *, row: int) -> None:
        entry = self.ttk.Entry(parent, textvariable=variable)
        entry.grid(row=row, column=1, sticky="ew", padx=4, pady=3)
        self.controls.append(entry)

    def _button(self, parent, text, command, row, col, span=1) -> None:
        button = self.ttk.Button(parent, text=text, command=command)
        button.grid(row=row, column=col, columnspan=span, sticky="ew", padx=(4, 0), pady=3)
        self.controls.append(button)

    def _file(self) -> None:
        value = self.filedialog.askopenfilename(parent=self.root, title="Выбери видеофайл")
        if value:
            self.source.set(value)

    def _directory(self) -> None:
        value = self.filedialog.askdirectory(parent=self.root, title="Выбери папку с видео")
        if value:
            self.source.set(value)

    def _output(self) -> None:
        value = self.filedialog.askdirectory(parent=self.root, title="Выбери отдельную папку результата")
        if value:
            self.output.set(value)

    def _options(self) -> Options:
        uuid_value = self.devices.get(self.gpu.get(), self.selected_uuid)
        return Options(self.source.get(), self.output.get(), self.encoder.get(),
                       self.preset.get(), self.bitrate.get(), uuid_value)

    def _select_encoder(self, _event=None) -> None:
        self.preset.set("")
        self._refresh()

    def _refresh(self) -> None:
        busy = self.mailbox is not None
        selected = self.encoder.get()
        for widget in self.controls:
            widget.configure(state="disabled" if busy or self.close_requested else "normal")
        encoder_ready = not busy and not self.close_requested and bool(self.available)
        self.enc_box.configure(state="readonly" if encoder_ready else "disabled")
        self.gpu_box.configure(state="readonly" if encoder_ready and selected == "hevc_nvenc" and self.devices
                               else "disabled")
        for widget in self.work_buttons:
            widget.configure(state="normal" if encoder_ready and selected in self.available else "disabled")
        self.stop.configure(state="normal" if busy and self.cancel and not self.cancel.is_set() else "disabled")
        hint = ("Пресет пустой — автоматически (например, medium для CPU, p4 для NVENC). "
                "0 Мбит/с — режим качества; другое число — база/потолок. Исходники остаются.")
        if selected == "hevc_nvenc":
            hint += " Обнаруженная карта ещё не проверена: запусти пробу на своём файле."
        self.help.set(hint)

    def _write(self, text: str, *, replace: bool = False) -> None:
        self.details.configure(state="normal")
        if replace:
            self.details.delete("1.0", "end")
        if text:
            self.details.insert("end", text + "\n")
            line = int(self.details.index("end-1c").split(".", 1)[0])
            if line > 350:
                self.details.delete("1.0", f"{line - 350 + 1}.0")
            self.details.see("end")
        self.details.configure(state="disabled")

    def start(self, command: str) -> None:
        if self.mailbox is not None or self.close_requested:
            return
        options = self._options()
        sample, self.report, notice = "", "", ""
        if command == "diagnose":
            sample = (options.source if os.path.isfile(options.source) else
                      self.filedialog.askopenfilename(parent=self.root, title="Выбери файл для пробы"))
            if not sample:
                return
        try:
            argv = cli_args(command, options, sample=sample)
        except ValueError as ex:
            self.status.set(str(ex))
            return
        if command == "convert":
            try:
                self.report = new_report_path()
                argv = cli_args(command, options, report=self.report)
            except OSError as ex:
                notice = f"Не удалось подготовить папку отчёта; итог появится в окне. {ex}"
        mailbox, cancel = Mailbox(), threading.Event()
        self.mailbox, self.cancel, self.mode = mailbox, cancel, command
        self.progress["value"] = 0
        self.status.set(COMMAND_LABELS[command] + "…")
        self._write(notice, replace=True)
        self._refresh()

        def work() -> None:
            try:
                result = run_cli(argv, cancel, mailbox.progress)
            except Exception as ex:
                result = CommandResult(command, 4, issue=f"Ошибка запуска: {ex}")
            mailbox.finish(result)

        threading.Thread(target=work, name="vo-linux-gui-cli", daemon=False).start()

    def request_stop(self) -> None:
        if self.cancel is not None and not self.cancel.is_set():
            self.cancel.set()
            self.status.set("Остановка… Окно останется открытым до завершения CLI.")
        self._refresh()

    def _doctor(self, result: CommandResult) -> None:
        doc = result.document or {}
        nvidia = doc.get("nvidia")
        nvidia = nvidia if isinstance(nvidia, dict) else {}
        devices = {}
        items = nvidia.get("devices")
        for item in items if isinstance(items, list) else ():
            if not isinstance(item, dict):
                continue
            uuid_value = item.get("uuid")
            if isinstance(uuid_value, str) and uuid_value:
                label = f"{item.get('index', '—')} · {item.get('name', 'NVIDIA')} · {uuid_value}"
                devices[label] = uuid_value
        self.selected_uuid = self._options().gpu_uuid
        self.devices = devices
        self.gpu_box.configure(values=tuple(devices))
        self.gpu.set(next((label for label, uid in devices.items() if uid == self.selected_uuid), ""))
        if self.gpu.get() == "":
            self.selected_uuid = ""  # Не выбираем другую физическую карту молча.
        encoders = doc.get("encoders")
        self.available = (tuple(key for key in ENCODERS if encoders.get(key) is True
                                and (key != "hevc_nvenc" or devices)) if result.successful else ())
        self.enc_box.configure(values=self.available)
        selected = self.encoder.get()
        if selected and selected not in self.available and result.successful:
            self.encoder.set("")
            self.preset.set("")
            self._write(f"{selected} сейчас недоступен. Выбери другой энкодер явно.")
        tools = doc.get("tools")
        if isinstance(tools, dict) and tools:
            self._write(f"FFmpeg: {tools.get('ffmpeg', '—')}\nffprobe: {tools.get('ffprobe', '—')}")
        self._write(f"NVIDIA: обнаружено {len(devices)}; работоспособность NVENC не проверена.")
        if nvidia.get("error"):
            self._write(str(nvidia["error"]))

    def _on_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind not in ("file_started", "progress", "file_finished"):
            return
        name = os.path.basename(event.get("source") or event.get("file") or "")
        if kind == "file_started":
            self.progress["value"] = 0
            self.status.set(f"Кодирование: {name}")
        elif kind == "progress":
            frames, total = event.get("frames"), event.get("total_frames")
            if type(frames) is int and frames >= 0 and _positive(total):
                self.progress["value"] = min(99, frames * 100 / total)
            fps = event.get("fps")
            self.status.set(f"{name} · кадров: {frames or 0}" + (f" · {fps} fps" if fps else ""))
        else:
            status = event.get("status") or "—"
            self.progress["value"] = 100 if status == "converted" else 0
            self._write(f"{name}: {status}" + (f" — {event['reason']}" if event.get("reason") else ""))

    def poll(self) -> None:
        if self.mailbox is not None:
            events, result = self.mailbox.poll()
            if not self.cancel.is_set():
                for event in events:
                    self._on_event(event)
            if result is not None:
                self.mailbox = self.cancel = None
                if result.command == "doctor":
                    self._doctor(result)
                for line in _describe(result):
                    self._write(line)
                if self.report and os.path.isfile(self.report):
                    self._write(f"Отчёт: {self.report}")
                if result.cancelled:
                    self.status.set("Остановлено.")
                elif not result.successful:
                    self.status.set(f"{COMMAND_LABELS[result.command]}: ошибка или конфликт (код {result.rc}).")
                elif result.command == "convert" and (result.document or {}).get("converted") == 0:
                    self.status.set("Нет файлов для конвертации.")
                    self.progress["value"] = 0
                else:
                    self.status.set(f"{COMMAND_LABELS[result.command]}: готово.")
                if not result.successful:
                    self.progress["value"] = 0
                self._refresh()
                if self.close_requested:
                    if result.forced:
                        self.close_requested = False
                        self._refresh()
                    else:
                        self.close()
                        return
        self.root.after(80, self.poll)

    def close(self) -> None:
        if self.mailbox is not None:
            self.close_requested = True
            self.request_stop()
            return
        try:
            save_options(self._options())
        except OSError as ex:
            print(f"Настройки Linux GUI не сохранены: {ex}", file=sys.stderr)
        self.root.destroy()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--help"] or args == ["-h"]:
        print("python -m vo_ui.linux_window — Video Organizer (Linux, Tkinter)")
        return 0
    if args:
        print("Неизвестные аргументы. Запусти с --help. Для SSH: python -m vo_cli --help", file=sys.stderr)
        return 2
    if sys.platform != "linux" or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        print("Linux GUI требует графической сессии. Для SSH: python -m vo_cli --help", file=sys.stderr)
        return 3
    try:
        import tkinter as tk
        from tkinter import filedialog, ttk
    except ImportError as ex:
        print(f"Tkinter недоступен: {ex}. Для SSH: python -m vo_cli --help", file=sys.stderr)
        return 3
    try:
        root = tk.Tk()
    except tk.TclError as ex:
        print(f"Не удалось открыть графический дисплей: {ex}. Для SSH: python -m vo_cli --help", file=sys.stderr)
        return 3
    window = Window(root, tk, ttk, filedialog)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        window.close()
        if window.mailbox is not None:
            root.mainloop()  # Закрытие следует только после завершения активной команды.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
