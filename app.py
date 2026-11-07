"""Chinese desktop interface for the local ZV-E10 sound tool.

Importing this module does not create a window or access a camera. The GUI and
its service/codec dependencies can be injected independently for local checks.
"""
from __future__ import annotations

from datetime import datetime
import importlib
import os
from pathlib import Path
import queue
import threading
import traceback
from typing import Any, Callable

import tkinter as tk
from tkinter import filedialog, ttk
from tkinter.scrolledtext import ScrolledText


NATIVE_SELECTION = "内置原厂快门音"
RECORDED_SELECTION = "内置 C2 机械快门录音"
DEMO_SELECTION = "内置合成示例短音（非 C2）"


def default_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "ZVE10SoundTool"


def describe_audio(prepared: Any) -> str:
    duration = float(prepared.duration_seconds)
    size = len(prepared.data)
    note = str(prepared.note or "").strip()
    detail = f"{prepared.title}  ·  {duration:.3f} 秒  ·  {size:,} 字节"
    return detail + ("\n" + note if note else "")


class TaskWorker:
    """One persistent worker; completion is delivered through a UI-owned queue."""

    def __init__(self, events: queue.Queue):
        self.events = events
        self.tasks: queue.Queue = queue.Queue(maxsize=1)
        self.lock = threading.Lock()
        self.active = False
        self.closed = False
        self.thread = threading.Thread(target=self._run, name="camera-service", daemon=True)
        self.thread.start()

    def submit(self, name: str, action: Callable[[], Any]) -> None:
        with self.lock:
            if self.closed or self.active:
                raise RuntimeError("上一项操作尚未结束")
            self.active = True
            self.tasks.put_nowait((name, action))

    def _run(self) -> None:
        while True:
            item = self.tasks.get()
            if item is None:
                return
            name, action = item
            try:
                result = ("success", name, action())
            except Exception as exc:
                result = ("failure", name, str(exc) or type(exc).__name__, traceback.format_exc())
            with self.lock:
                self.active = False
            self.events.put(result)

    def close(self) -> bool:
        with self.lock:
            if self.active:
                return False
            if not self.closed:
                self.closed = True
                self.tasks.put_nowait(None)
            return True


class SoundToolApp(ttk.Frame):
    def __init__(self, root: tk.Tk, *, data_dir: Path | None = None,
                 service: Any = None, service_factory: Callable | None = None,
                 audio_module: Any = None):
        super().__init__(root, padding=16)
        self.root = root
        self.data_dir = Path(data_dir) if data_dir is not None else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self.can_write = False
        self.camera_info: dict = {}
        self.prepared = None
        self.prepared_selection: str | None = None
        self.last_report_dir: Path | None = None
        self.closed = False
        self.log_path = self.data_dir / ("app-" + datetime.now().strftime("%Y-%m-%d") + ".log")
        self.audio = audio_module or importlib.import_module("audio_codec")
        availability = getattr(self.audio, "asset_available", None)
        self.native_available = bool(availability("native-shutter.bin")) if callable(availability) else callable(getattr(self.audio, "prepare_native_builtin", None))
        self.recorded_available = bool(availability("c2-recorded-shutter.bin")) if callable(availability) else callable(getattr(self.audio, "prepare_recorded_builtin", None))
        self.demo_available = bool(availability("synthetic-demo.wav")) if callable(availability) else callable(getattr(self.audio, "prepare_demo_builtin", None))
        if service is None:
            factory = service_factory or importlib.import_module("camera_backend").CameraService
            service = factory(self.data_dir, self.log)
        self.service = service
        initial_selection = (RECORDED_SELECTION if self.recorded_available else
                             DEMO_SELECTION if self.demo_available else
                             NATIVE_SELECTION if self.native_available else "")
        self.path_var = tk.StringVar(value=initial_selection)
        self.audio_var = tk.StringVar(value="点击试听可先在电脑上听；也可以选择自己的 WAV 或 BIN 文件。")
        self.connection_var = tk.StringVar(value="尚未读取相机")
        self.camera_detail_var = tk.StringVar(value="连接相机后，点击「读取相机」。")
        self.level_var = tk.DoubleVar(value=7)
        self.level_text = tk.StringVar(value="7 / 7")
        self.status_var = tk.StringVar(value="就绪。选择音效、试听，然后写入相机。")
        self._build()
        self.worker = TaskWorker(self.events)
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.bind("<Control-o>", lambda event: self._browse() if not self.busy else None)
        self.root.bind("<F5>", lambda event: self._inspect() if not self.busy else None)
        self._refresh_controls()
        self.root.after(75, self._poll)
        self.log("程序已启动。备份与操作日志保存在：" + str(self.data_dir))

    def _build(self) -> None:
        self.root.title("ZV-E10 快门声音工具")
        self.root.geometry("900x700")
        self.root.minsize(780, 650)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        self.grid(sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(6, weight=1)
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("TLabel", font=("Microsoft YaHei UI", 10))
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=(10, 5))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 19, "bold"))
        style.configure("Muted.TLabel", foreground="#59636f", font=("Microsoft YaHei UI", 9))
        style.configure("Status.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TLabelframe.Label", font=("Microsoft YaHei UI", 10, "bold"))

        header = ttk.Frame(self)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(header, text="ZV-E10 快门声音", style="Title.TLabel").pack(anchor="w")
        ttk.Label(header, text="支持本机 ZV-E10 · 固件 2.02 · 需已安装电子快门声音补丁",
                  style="Muted.TLabel").pack(anchor="w", pady=(3, 0))

        connection = ttk.Frame(self)
        connection.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        connection.columnconfigure(0, weight=1)
        ttk.Label(connection, textvariable=self.connection_var, style="Status.TLabel").grid(
            row=0, column=0, sticky="w")
        ttk.Label(connection, textvariable=self.camera_detail_var, style="Muted.TLabel").grid(
            row=1, column=0, sticky="w", pady=(3, 0))
        self.inspect_button = ttk.Button(connection, text="读取相机", command=self._inspect)
        self.inspect_button.grid(row=0, column=1, rowspan=2, sticky="e", padx=(10, 0))

        audio = ttk.LabelFrame(self, text="声音文件", padding=10)
        audio.grid(row=2, column=0, sticky="ew", pady=(0, 9))
        audio.columnconfigure(0, weight=1)
        self.path_entry = ttk.Entry(audio, textvariable=self.path_var)
        self.path_entry.grid(row=0, column=0, sticky="ew")
        self.browse_button = ttk.Button(audio, text="浏览…", command=self._browse)
        self.browse_button.grid(row=0, column=1, padx=(8, 0))
        shortcuts = ttk.Frame(audio)
        shortcuts.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(7, 5))
        self.native_button = None
        if self.native_available:
            self.native_button = ttk.Button(shortcuts, text="内置原厂音", command=lambda: self._select_builtin(NATIVE_SELECTION))
            self.native_button.pack(side="left")
        self.recorded_button = None
        if self.recorded_available:
            self.recorded_button = ttk.Button(shortcuts, text="C2 机械录音", command=lambda: self._select_builtin(RECORDED_SELECTION))
            self.recorded_button.pack(side="left", padx=(6, 0))
        self.demo_button = None
        if self.demo_available:
            self.demo_button = ttk.Button(shortcuts, text="合成示例", command=lambda: self._select_builtin(DEMO_SELECTION))
            self.demo_button.pack(side="left", padx=(6, 0))
        self.preview_button = ttk.Button(shortcuts, text="电脑试听", command=self._preview)
        self.preview_button.pack(side="left", padx=(14, 0))
        ttk.Button(shortcuts, text="停止", command=self._stop_preview).pack(side="left", padx=(6, 0))
        self.audio_label = ttk.Label(audio, textvariable=self.audio_var, style="Muted.TLabel",
                                     wraplength=800, justify="left")
        self.audio_label.grid(row=2, column=0, columnspan=2, sticky="ew")

        volume = ttk.Frame(self)
        volume.grid(row=3, column=0, sticky="ew", pady=(0, 9))
        volume.columnconfigure(1, weight=1)
        ttk.Label(volume, text="相机快门音量").grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.level_scale = ttk.Scale(volume, from_=0, to=7, variable=self.level_var, command=self._level_changed)
        self.level_scale.grid(row=0, column=1, sticky="ew")
        ttk.Label(volume, textvariable=self.level_text, width=6, anchor="e").grid(row=0, column=2, padx=(10, 0))
        ttk.Label(volume, text="0 为静音，7 为相机允许的最大音量。电脑试听不受此滑块影响。",
                  style="Muted.TLabel").grid(row=1, column=0, columnspan=3, sticky="w", pady=(3, 0))

        actions = ttk.Frame(self)
        actions.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        self.apply_button = ttk.Button(actions, text="写入音效和音量", command=self._apply)
        self.apply_button.pack(side="left")
        self.volume_button = ttk.Button(actions, text="仅改音量", command=self._set_volume)
        self.volume_button.pack(side="left", padx=8)
        self.restore_button = ttk.Button(actions, text="恢复内置音", command=self._restore)
        self.restore_button.pack(side="left")
        self.backup_button = ttk.Button(actions, text="从备份恢复", command=self._restore_backup)
        self.backup_button.pack(side="left", padx=(8, 0))
        self.progress = ttk.Progressbar(actions, mode="indeterminate", length=120)
        self.progress.pack(side="right", fill="x", expand=True, padx=(22, 0))

        self.status_label = ttk.Label(self, textvariable=self.status_var, wraplength=840,
                                      justify="left", style="Status.TLabel")
        self.status_label.grid(row=5, column=0, sticky="ew", pady=(0, 8))

        logs = ttk.LabelFrame(self, text="操作日志", padding=(8, 5))
        logs.grid(row=6, column=0, sticky="nsew", pady=(0, 8))
        logs.columnconfigure(0, weight=1)
        logs.rowconfigure(0, weight=1)
        self.log_text = ScrolledText(logs, height=4, wrap="word", state="disabled",
                                    font=("Microsoft YaHei UI", 9), relief="flat", background="#f5f7fa")
        self.log_text.grid(row=0, column=0, sticky="nsew")

        footer = ttk.Frame(self)
        footer.grid(row=7, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        self.footer_label = ttk.Label(footer,
            text="改音效后：关机，屏幕熄灭后拔 USB，取电池约 10 秒，再装回开机。\n用照片 A 模式开启「静音拍摄」；若没有新声音，将它关闭再开启后拍一张。",
            style="Muted.TLabel", justify="left", wraplength=650)
        self.footer_label.grid(row=0, column=0, sticky="w")
        ttk.Button(footer, text="打开备份 / 日志", command=self._open_data).grid(row=0, column=1, padx=(10, 0))
        self.bind("<Configure>", self._resize)

    def _resize(self, event) -> None:
        if event.widget is self:
            width = max(300, event.width - 52)
            self.audio_label.configure(wraplength=width)
            self.status_label.configure(wraplength=width)
            self.footer_label.configure(wraplength=max(280, width - 175))

    def log(self, message: str) -> None:
        self.events.put(("log", str(message)))

    def _append_log(self, message: str) -> None:
        line = datetime.now().strftime("%H:%M:%S") + "  " + message.rstrip() + "\n"
        try:
            with self.log_path.open("a", encoding="utf-8") as stream:
                stream.write(line)
        except OSError:
            pass
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line)
        if int(self.log_text.index("end-1c").split(".")[0]) > 1200:
            self.log_text.delete("1.0", "201.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _status(self, text: str, *, error: bool = False, restart: bool = False) -> None:
        self.status_var.set(text)
        self.status_label.configure(foreground="#a52323" if error else "#925600" if restart else "#173f34")

    def _level_changed(self, value: str) -> None:
        self.level_text.set(f"{max(0, min(7, round(float(value))))} / 7")

    def _level(self) -> int:
        value = max(0, min(7, round(self.level_var.get())))
        self.level_var.set(value)
        self.level_text.set(f"{value} / 7")
        return value

    def _refresh_controls(self) -> None:
        for widget in (self.inspect_button, self.path_entry, self.browse_button,
                       self.native_button, self.recorded_button, self.demo_button, self.preview_button, self.level_scale):
            if widget is not None:
                widget.state(["disabled"] if self.busy else ["!disabled"])
        for widget in (self.apply_button, self.volume_button, self.restore_button, self.backup_button):
            widget.state(["!disabled"] if not self.busy and self.can_write else ["disabled"])

    def _start(self, name: str, text: str, action: Callable[[], Any]) -> None:
        if self.busy:
            return
        self.busy = True
        self._refresh_controls()
        self._status(text)
        self._append_log(text)
        self.progress.start(12)
        try:
            self.worker.submit(name, action)
        except Exception as exc:
            self.busy = False
            self.progress.stop()
            self._refresh_controls()
            self._status(str(exc), error=True)

    def _selection(self) -> str:
        value = self.path_var.get().strip()
        if not value:
            raise ValueError("请先选择 WAV 或 BIN 文件，或使用内置音效。")
        return value

    def _prepare(self, selection: str):
        if selection == NATIVE_SELECTION:
            return self.audio.prepare_native_builtin()
        if selection == RECORDED_SELECTION:
            return self.audio.prepare_recorded_builtin()
        if selection == DEMO_SELECTION:
            return self.audio.prepare_demo_builtin()
        return self.audio.prepare_audio(Path(selection).expanduser())

    def _browse(self) -> None:
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, title="选择快门音效",
            filetypes=[("音效文件", "*.wav *.bin"), ("WAV 音频", "*.wav"), ("相机 BIN 音效", "*.bin")])
        if path:
            self.path_var.set(path)
            self._prepare_selected()

    def _select_builtin(self, selection: str) -> None:
        if not self.busy:
            self.path_var.set(selection)
            self._prepare_selected()

    def _prepare_selected(self) -> None:
        try:
            selection = self._selection()
        except ValueError as exc:
            self._status(str(exc), error=True)
            return
        self._start("prepare", "正在准备音效…", lambda: {"prepared": self._prepare(selection), "selection": selection})

    def _preview(self) -> None:
        try:
            selection = self._selection()
        except ValueError as exc:
            self._status(str(exc), error=True)
            return
        self._stop_preview()
        def action():
            prepared = self._prepare(selection)
            folder = self.data_dir / "previews"
            folder.mkdir(exist_ok=True)
            path = folder / (prepared.sha256 + ".wav")
            path.write_bytes(prepared.preview_wav)
            return {"prepared": prepared, "selection": selection, "preview": path}
        self._start("preview", "正在准备电脑试听…", action)

    def _stop_preview(self) -> None:
        try:
            import winsound
            winsound.PlaySound(None, 0)
        except (ImportError, RuntimeError):
            pass

    def _inspect(self) -> None:
        self._start("inspect", "正在读取相机，请保持 USB 连接…", self.service.inspect)

    def _apply(self) -> None:
        if not self.can_write or self.busy:
            return
        try:
            selection = self._selection()
        except ValueError as exc:
            self._status(str(exc), error=True)
            return
        level = self._level()
        def action():
            prepared = self._prepare(selection)
            result = self.service.apply_audio(prepared, level)
            return {"result": result, "prepared": prepared, "selection": selection, "level": level}
        self._start("apply", "正在写入音效和音量，请保持连接并等待收尾…", action)

    def _set_volume(self) -> None:
        if self.can_write and not self.busy:
            level = self._level()
            self._start("volume", "正在调整相机音量…",
                        lambda: {"result": self.service.set_volume(level), "level": level})

    def _restore(self) -> None:
        if self.can_write and not self.busy:
            level = self._level()
            def action():
                return {"result": self.service.restore_native(level), "level": level}
            self._start("restore", "正在恢复内置原厂音，请保持连接并等待收尾…", action)

    def _restore_backup(self) -> None:
        if not self.can_write or self.busy:
            return
        folder = self.data_dir / "backups"
        directory = filedialog.askdirectory(parent=self.root, title="选择要恢复的声音备份目录",
            initialdir=str(folder if folder.is_dir() else self.data_dir), mustexist=True)
        if directory:
            self._start("restore_backup", "正在恢复备份中的音效和音量，请保持连接并等待收尾…",
                lambda: {"result": self.service.restore_backup(Path(directory))})

    def _success(self, name: str, payload: dict) -> None:
        if name == "inspect":
            self.camera_info = payload
            self.can_write = bool(payload.get("trigger_ready", False))
            self.connection_var.set(f"{payload.get('model', '相机')}  ·  固件 {payload.get('firmware', '未知')}")
            volumes = payload.get("volumes", [])
            detail = f"快门音量：{' / '.join(map(str, volumes))}" if volumes else "音量尚未读取"
            self.camera_detail_var.set(detail + ("  ·  可以写入" if self.can_write else "  ·  当前状态不支持写入"))
            if len(volumes) == 2 and volumes[0] == volumes[1] and isinstance(volumes[0], int) and 0 <= volumes[0] <= 7:
                self.level_var.set(volumes[0])
                self._level()
            self._status(str(payload.get("message") or payload.get("status") or "相机信息已读取。"),
                         error=not self.can_write, restart=bool(payload.get("requires_restart", False)))
        else:
            if name == "restore":
                self.prepared = None
                self.prepared_selection = None
                self.audio_var.set("已从相机备份恢复原始快门音效。可重新选择文件试听。")
            if "prepared" in payload:
                self.prepared = payload["prepared"]
                self.prepared_selection = payload["selection"]
                self.path_var.set(payload["selection"])
                self.audio_var.set(describe_audio(self.prepared))
            if name == "preview":
                try:
                    import winsound
                    winsound.PlaySound(str(payload["preview"]), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
                    self._status("正在电脑上试听。相机播放的音量和音色以实拍为准。")
                except (ImportError, RuntimeError) as exc:
                    self._status("电脑试听未能播放：" + str(exc), error=True)
            elif name == "prepare":
                self._status("音效已准备，可以电脑试听或写入相机。")
            else:
                result = payload.get("result", {})
                restart = bool(result.get("requires_restart", False))
                text = str(result.get("message") or "操作完成。")
                if restart:
                    self.can_write = False
                    self.camera_detail_var.set("写入已完成，等待相机重启后重新读取。")
                    text += "\n重连后点击「读取相机」。"
                elif name == "restore_backup":
                    self.can_write = False
                    self.camera_detail_var.set("备份已恢复，请重新读取相机以更新状态。")
                else:
                    self.camera_detail_var.set(f"快门音量：{payload['level']} / {payload['level']}  ·  可以写入")
                self._status(text, restart=restart)
                if result.get("report_dir"):
                    self.last_report_dir = Path(result["report_dir"])
                    self._append_log("操作记录：" + str(self.last_report_dir))
        self._append_log(self.status_var.get())

    def _poll(self) -> None:
        if self.closed:
            return
        for _ in range(100):
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event[0] == "log":
                self._append_log(event[1])
                continue
            self.busy = False
            self.progress.stop()
            if event[0] == "failure":
                _, name, message, detail = event
                if name in {"inspect", "apply", "volume", "restore", "restore_backup"}:
                    self.can_write = False
                    self.camera_detail_var.set("操作未完成，请查看提示并重新读取相机。")
                self._status("操作未完成：" + message, error=True)
                self._append_log(detail)
            else:
                try:
                    self._success(event[1], event[2])
                except Exception as exc:
                    self.can_write = False
                    self._status("结果显示异常，请重新读取相机：" + str(exc), error=True)
                    self._append_log(traceback.format_exc())
            self._refresh_controls()
        self.root.after(75, self._poll)

    def _open_data(self) -> None:
        try:
            os.startfile(str(self.data_dir))
        except (AttributeError, OSError) as exc:
            self._status("无法打开文件夹：" + str(exc) + "\n" + str(self.data_dir), error=True)

    def _close(self) -> None:
        if self.busy or not self.worker.close():
            self._status("当前操作正在执行或收尾，请完成后再关闭窗口。", restart=True)
            return
        self.closed = True
        self._stop_preview()
        self.root.destroy()


def create_window(*, root: tk.Tk | None = None, data_dir: Path | None = None,
                  service: Any = None, service_factory: Callable | None = None,
                  audio_module: Any = None) -> SoundToolApp:
    """Build the window without running mainloop; callers may inject a fake service."""
    return SoundToolApp(root or tk.Tk(), data_dir=data_dir, service=service,
                        service_factory=service_factory, audio_module=audio_module)


def main() -> None:
    app = create_window()
    app.root.mainloop()


if __name__ == "__main__":
    main()
