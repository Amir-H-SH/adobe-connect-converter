"""Modern desktop GUI for Adobe Connect Downloader & Converter v2."""

from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, messagebox, scrolledtext, ttk

from ac_converter import __version__
from ac_converter.composer import get_ffmpeg_path
from ac_converter.engine import ConversionEngine, derive_name_from_url
from ac_converter.models import JobConfig
from ac_converter.url_parser import sanitize_filename

try:
    import sv_ttk
    HAS_SV_TTK = True
except ImportError:
    sv_ttk = None  # type: ignore[assignment]
    HAS_SV_TTK = False

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False


QUALITY_PRESETS: dict[str, tuple[int, int]] = {
    "720p (1280x720)": (1280, 720),
    "1080p (1920x1080)": (1920, 1080),
}

MODE_MAP: dict[str, str] = {
    "Auto (ZIP -> RTMPS)": "auto",
    "RTMPS Direct": "rtmps",
    "ZIP Direct": "zip",
}

FORMAT_MAP: dict[str, str] = {
    "MP4 (Video + Audio)": "mp4",
    "MP3 (Audio Only)": "mp3",
}

# Physical keycodes for C, V, X, A on Windows and X11/Linux so Ctrl+C/V/X/A
# keep working even when the OS keyboard layout is set to Persian/Arabic/etc.
_WIN_KEYCODE_EVENT: dict[int, str] = {
    67: "<<Copy>>",
    86: "<<Paste>>",
    88: "<<Cut>>",
    65: "<<SelectAll>>",
}
_LINUX_KEYCODE_EVENT: dict[int, str] = {
    54: "<<Copy>>",
    55: "<<Paste>>",
    53: "<<Cut>>",
    38: "<<SelectAll>>",
}
_PERSIAN_KEYSYM_EVENT: dict[str, str] = {
    "Arabic_zain": "<<Copy>>",
    "zhe": "<<Copy>>",
    "Arabic_ra": "<<Paste>>",
    "Arabic_teh": "<<Cut>>",
    "Arabic_tah": "<<Cut>>",
    "Arabic_sheen": "<<SelectAll>>",
}

_DND_TOKEN_RE = re.compile(r"\{([^}]+)\}|(\S+)")


@dataclass(slots=True)
class QueueItem:
    """One queued URL, local ZIP archive, or extracted recording folder."""

    source: str
    kind: str  # "url", "zip", "dir"
    output_name: str
    status: str = "Pending"


def classify_target(raw_target: str) -> tuple[str, str]:
    """
    Classify an input string into (kind, default_output_name).

    Returns:
        kind: "dir", "zip", or "url"
        default_output_name: sanitized stem without extension
    """
    target = raw_target.strip().strip('"').strip("'")
    if os.path.isdir(target):
        stem = os.path.basename(os.path.abspath(target)) or "session"
        return "dir", sanitize_filename(stem)
    if os.path.isfile(target) and target.lower().endswith(".zip"):
        stem = os.path.splitext(os.path.basename(target))[0]
        return "zip", sanitize_filename(stem)
    return "url", derive_name_from_url(target)


def parse_dropped_paths(raw_dnd_data: str) -> list[str]:
    """Parse tkinterdnd2 DND_FILES event payload (handles braced paths containing spaces)."""
    if not raw_dnd_data:
        return []
    paths: list[str] = []
    for m in _DND_TOKEN_RE.finditer(raw_dnd_data.strip()):
        token = (m.group(1) or m.group(2) or "").strip()
        if token:
            paths.append(token)
    return paths


def load_batch_file(filepath: str) -> list[str]:
    """Read non-empty, non-comment targets from a UTF-8 batch text file."""
    targets: list[str] = []
    with open(filepath, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            targets.append(line)
    return targets


def _check_ffmpeg_available() -> tuple[bool, str]:
    ff = get_ffmpeg_path()
    if os.path.isfile(ff):
        return True, ff
    resolved = shutil.which(ff)
    if resolved:
        return True, resolved
    return False, ff


def _open_folder_in_os(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


class AdobeConnectConverterApp:
    """Main desktop GUI controller."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(f"Adobe Connect Converter v{__version__}")
        self.root.geometry("920x700")
        self.root.minsize(780, 580)

        self._theme = "dark"
        self._items: list[QueueItem] = []
        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._engine: ConversionEngine | None = None
        self._cancel_event = threading.Event()
        self._is_running = False

        # Tkinter variables
        self.url_var = tk.StringVar()
        self.custom_name_var = tk.StringVar()
        self.output_dir_var = tk.StringVar(value=os.path.abspath("./downloads"))
        self.format_var = tk.StringVar(value="MP4 (Video + Audio)")
        self.quality_var = tk.StringVar(value="720p (1280x720)")
        self.mode_var = tk.StringVar(value="Auto (ZIP -> RTMPS)")
        self.export_slides_var = tk.BooleanVar(value=True)
        self.delete_zip_var = tk.BooleanVar(value=True)
        self.overwrite_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Ready.")

        if HAS_SV_TTK:
            sv_ttk.set_theme(self._theme)

        self._build_ui()
        self._bind_universal_shortcuts()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(80, self._drain_ui_queue)

    # ------------------------------------------
    # UI Layout
    # ------------------------------------------

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, padding=14)
        container.pack(fill=tk.BOTH, expand=True)

        # --- Header ---
        header = ttk.Frame(container)
        header.pack(fill=tk.X, pady=(0, 10))

        title_box = ttk.Frame(header)
        title_box.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(
            title_box,
            text=f"Adobe Connect Converter v{__version__}",
            font=("Segoe UI", 15, "bold") if os.name == "nt" else ("TkDefaultFont", 14, "bold"),
        ).pack(anchor=tk.W)
        ttk.Label(
            title_box,
            text="RTMPS & ZIP VOD downloader with synchronized PDF/PPTX slides, whiteboard & audio",
        ).pack(anchor=tk.W)

        right_hdr = ttk.Frame(header)
        right_hdr.pack(side=tk.RIGHT)

        ff_ok, _ff_path = _check_ffmpeg_available()
        ff_text = "FFmpeg: Ready" if ff_ok else "FFmpeg: Missing"
        ff_fg = "#2e9e5b" if ff_ok else "#d9534f"
        self.ffmpeg_badge = ttk.Label(right_hdr, text=ff_text, foreground=ff_fg)
        self.ffmpeg_badge.pack(side=tk.LEFT, padx=(0, 10))

        if HAS_SV_TTK:
            self.theme_btn = ttk.Button(right_hdr, text="Light Theme", command=self._toggle_theme)
            self.theme_btn.pack(side=tk.LEFT)

        # --- Add URL / Target Bar ---
        input_frame = ttk.LabelFrame(container, text="Add Recording", padding=10)
        input_frame.pack(fill=tk.X, pady=(0, 10))

        row1 = ttk.Frame(input_frame)
        row1.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(row1, text="URL:").pack(side=tk.LEFT, padx=(0, 6))
        self.url_entry = ttk.Entry(row1, textvariable=self.url_var)
        self.url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.url_entry.bind("<Return>", lambda _e: self._add_url_item())
        self._attach_context_menu(self.url_entry)

        ttk.Label(row1, text="Name (opt):").pack(side=tk.LEFT, padx=(0, 6))
        self.name_entry = ttk.Entry(row1, textvariable=self.custom_name_var, width=20)
        self.name_entry.pack(side=tk.LEFT, padx=(0, 8))
        self.name_entry.bind("<Return>", lambda _e: self._add_url_item())
        self._attach_context_menu(self.name_entry)

        self.add_url_btn = ttk.Button(row1, text="Add to Queue", command=self._add_url_item)
        self.add_url_btn.pack(side=tk.LEFT)

        row2 = ttk.Frame(input_frame)
        row2.pack(fill=tk.X)
        ttk.Button(row2, text="Add ZIP File(s)", command=self._browse_zip_files).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row2, text="Add Folder", command=self._browse_work_dir).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row2, text="Import Batch (.txt)", command=self._import_batch_file).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row2, text="Remove Selected", command=self._remove_selected).pack(side=tk.RIGHT)
        ttk.Button(row2, text="Clear Queue", command=self._clear_queue).pack(side=tk.RIGHT, padx=(0, 6))

        # --- Queue Table ---
        queue_title = (
            "Queue (Drag & drop .zip archives or session folders here)"
            if HAS_DND
            else "Queue"
        )
        queue_frame = ttk.LabelFrame(container, text=queue_title, padding=8)
        queue_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        cols = ("idx", "kind", "name", "source", "status")
        self.tree = ttk.Treeview(queue_frame, columns=cols, show="headings", height=6, selectmode="extended")
        self.tree.heading("idx", text="#")
        self.tree.heading("kind", text="Type")
        self.tree.heading("name", text="Output Name")
        self.tree.heading("source", text="Source URL / Path")
        self.tree.heading("status", text="Status")

        self.tree.column("idx", width=36, minwidth=32, stretch=False, anchor=tk.CENTER)
        self.tree.column("kind", width=66, minwidth=55, stretch=False, anchor=tk.CENTER)
        self.tree.column("name", width=180, minwidth=120, stretch=False)
        self.tree.column("source", width=420, minwidth=200, stretch=True)
        self.tree.column("status", width=110, minwidth=90, stretch=False, anchor=tk.CENTER)

        tree_scroll = ttk.Scrollbar(queue_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        if HAS_DND:
            try:
                self.tree.drop_target_register(DND_FILES)  # type: ignore[attr-defined]
                self.tree.dnd_bind("<<Drop>>", self._on_drop_files)  # type: ignore[attr-defined]
            except Exception:
                pass

        # --- Output & Conversion Settings ---
        opts_frame = ttk.LabelFrame(container, text="Output & Settings", padding=10)
        opts_frame.pack(fill=tk.X, pady=(0, 10))

        out_row = ttk.Frame(opts_frame)
        out_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(out_row, text="Output Folder:").pack(side=tk.LEFT, padx=(0, 6))
        self.out_entry = ttk.Entry(out_row, textvariable=self.output_dir_var)
        self.out_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self._attach_context_menu(self.out_entry)
        ttk.Button(out_row, text="Browse...", command=self._browse_output_dir).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(out_row, text="Open Folder", command=self._open_output_dir).pack(side=tk.LEFT)

        combo_row = ttk.Frame(opts_frame)
        combo_row.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(combo_row, text="Format:").pack(side=tk.LEFT, padx=(0, 4))
        self.fmt_combo = ttk.Combobox(
            combo_row, textvariable=self.format_var, values=list(FORMAT_MAP.keys()), state="readonly", width=20
        )
        self.fmt_combo.pack(side=tk.LEFT, padx=(0, 12))
        self.fmt_combo.bind("<<ComboboxSelected>>", self._on_format_changed)

        ttk.Label(combo_row, text="Quality:").pack(side=tk.LEFT, padx=(0, 4))
        self.qual_combo = ttk.Combobox(
            combo_row, textvariable=self.quality_var, values=list(QUALITY_PRESETS.keys()), state="readonly", width=18
        )
        self.qual_combo.pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(combo_row, text="Mode:").pack(side=tk.LEFT, padx=(0, 4))
        self.mode_combo = ttk.Combobox(
            combo_row, textvariable=self.mode_var, values=list(MODE_MAP.keys()), state="readonly", width=20
        )
        self.mode_combo.pack(side=tk.LEFT)

        chk_row = ttk.Frame(opts_frame)
        chk_row.pack(fill=tk.X)
        self.export_slides_chk = ttk.Checkbutton(
            chk_row, text="Save original PDF/PPTX slides alongside output", variable=self.export_slides_var
        )
        self.export_slides_chk.pack(side=tk.LEFT, padx=(0, 16))
        ttk.Checkbutton(
            chk_row, text="Delete temp ZIP after conversion", variable=self.delete_zip_var
        ).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Checkbutton(
            chk_row, text="Overwrite existing files", variable=self.overwrite_var
        ).pack(side=tk.LEFT)

        # --- Action Buttons & Progress ---
        ctrl_row = ttk.Frame(container)
        ctrl_row.pack(fill=tk.X, pady=(0, 6))

        start_style = "Accent.TButton" if HAS_SV_TTK else "TButton"
        self.start_btn = ttk.Button(
            ctrl_row, text="Start Conversion", style=start_style, command=self._start_queue
        )
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.cancel_btn = ttk.Button(
            ctrl_row, text="Cancel", command=self._cancel_queue, state=tk.DISABLED
        )
        self.cancel_btn.pack(side=tk.LEFT)

        ttk.Label(ctrl_row, textvariable=self.status_var).pack(side=tk.RIGHT)

        self.progress = ttk.Progressbar(container, mode="determinate", maximum=100.0)
        self.progress.pack(fill=tk.X, pady=(0, 10))

        # --- Activity Log ---
        log_frame = ttk.LabelFrame(container, text="Activity Log", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            height=9,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Consolas", 9) if os.name == "nt" else ("Monospace", 9),
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self._attach_context_menu(self.log_text, readonly=True)

        log_btns = ttk.Frame(log_frame)
        log_btns.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(log_btns, text="Clear Log", command=self._clear_log).pack(side=tk.RIGHT)

    # ------------------------------------------
    # Keyboard & Context Menu Helpers
    # ------------------------------------------

    def _bind_universal_shortcuts(self) -> None:
        """Make Ctrl+C/V/X/A work across English and Persian/Arabic keyboard layouts."""
        def _on_ctrl_key(event: tk.Event) -> str | None:
            widget = event.widget
            if not isinstance(widget, (tk.Entry, ttk.Entry, tk.Text)):
                return None

            ks = (event.keysym or "").lower()
            if ks in ("c", "v", "x", "a"):
                return None  # Native English shortcut already handles this

            kc_map = _WIN_KEYCODE_EVENT if os.name == "nt" else _LINUX_KEYCODE_EVENT
            virtual_ev = kc_map.get(event.keycode) or _PERSIAN_KEYSYM_EVENT.get(event.keysym or "")
            if not virtual_ev:
                return None

            if virtual_ev == "<<SelectAll>>":
                if isinstance(widget, (tk.Entry, ttk.Entry)):
                    widget.selection_range(0, tk.END)
                    widget.icursor(tk.END)
                elif isinstance(widget, tk.Text):
                    widget.tag_add(tk.SEL, "1.0", tk.END)
                return "break"

            widget.event_generate(virtual_ev)
            return "break"

        self.root.bind_all("<Control-KeyPress>", _on_ctrl_key, add="+")

    def _attach_context_menu(self, widget: tk.Widget, readonly: bool = False) -> None:
        menu = tk.Menu(widget, tearoff=0)
        if not readonly:
            menu.add_command(label="Cut", command=lambda: widget.event_generate("<<Cut>>"))
        menu.add_command(label="Copy", command=lambda: widget.event_generate("<<Copy>>"))
        if not readonly:
            menu.add_command(label="Paste", command=lambda: widget.event_generate("<<Paste>>"))
        menu.add_separator()
        menu.add_command(label="Select All", command=lambda: self._select_all(widget))

        def _popup(ev: tk.Event) -> None:
            widget.focus_set()
            try:
                menu.tk_popup(ev.x_root, ev.y_root)
            finally:
                menu.grab_release()

        widget.bind("<Button-3>", _popup)

    @staticmethod
    def _select_all(widget: tk.Widget) -> None:
        if isinstance(widget, (tk.Entry, ttk.Entry)):
            widget.selection_range(0, tk.END)
            widget.icursor(tk.END)
        elif isinstance(widget, tk.Text):
            widget.tag_add(tk.SEL, "1.0", tk.END)

    def _toggle_theme(self) -> None:
        if not HAS_SV_TTK:
            return
        self._theme = "light" if self._theme == "dark" else "dark"
        sv_ttk.set_theme(self._theme)
        self.theme_btn.configure(text="Dark Theme" if self._theme == "light" else "Light Theme")

    def _on_format_changed(self, _event: tk.Event | None = None) -> None:
        is_mp4 = FORMAT_MAP.get(self.format_var.get(), "mp4") == "mp4"
        self.qual_combo.configure(state="readonly" if is_mp4 else tk.DISABLED)
        self.export_slides_chk.configure(state=tk.NORMAL if is_mp4 else tk.DISABLED)

    # ------------------------------------------
    # Queue Management
    # ------------------------------------------

    def _refresh_tree(self) -> None:
        for child in self.tree.get_children():
            self.tree.delete(child)
        for idx, item in enumerate(self._items, 1):
            self.tree.insert(
                "",
                tk.END,
                iid=str(idx - 1),
                values=(idx, item.kind.upper(), item.output_name, item.source, item.status),
            )

    def _enqueue_target(self, raw_target: str, custom_name: str = "") -> bool:
        cleaned = raw_target.strip()
        if not cleaned:
            return False
        kind, default_name = classify_target(cleaned)
        out_name = sanitize_filename(custom_name) if custom_name.strip() else default_name

        # Ensure unique output names inside the current queue
        existing_names = {it.output_name.lower() for it in self._items}
        if out_name.lower() in existing_names:
            suffix = 2
            while f"{out_name}_{suffix}".lower() in existing_names:
                suffix += 1
            out_name = f"{out_name}_{suffix}"

        self._items.append(QueueItem(source=cleaned, kind=kind, output_name=out_name))
        self._refresh_tree()
        return True

    def _add_url_item(self) -> None:
        raw = self.url_var.get().strip()
        if not raw:
            messagebox.showinfo("Missing Input", "Paste an Adobe Connect recording URL (with ?session=...) first.")
            return
        if self._enqueue_target(raw, self.custom_name_var.get()):
            self.url_var.set("")
            self.custom_name_var.set("")

    def _browse_zip_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="Select Adobe Connect ZIP Archive(s)",
            filetypes=[("ZIP archives", "*.zip"), ("All files", "*.*")],
        )
        for p in paths:
            self._enqueue_target(p)

    def _browse_work_dir(self) -> None:
        folder = filedialog.askdirectory(title="Select Extracted / Downloaded Session Folder")
        if folder:
            self._enqueue_target(folder)

    def _import_batch_file(self) -> None:
        path = filedialog.askopenfilename(
            title="Select Batch Text File (one URL/path per line)",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            targets = load_batch_file(path)
        except Exception as e:
            messagebox.showerror("Import Failed", f"Could not read batch file:\n{e}")
            return
        added = sum(1 for t in targets if self._enqueue_target(t))
        self._append_log(f"[*] Imported {added} target(s) from '{os.path.basename(path)}'.")

    def _on_drop_files(self, event: tk.Event) -> None:
        for p in parse_dropped_paths(getattr(event, "data", "")):
            self._enqueue_target(p)

    def _remove_selected(self) -> None:
        if self._is_running:
            return
        sel = [int(i) for i in self.tree.selection()]
        if not sel:
            return
        for idx in sorted(sel, reverse=True):
            if 0 <= idx < len(self._items):
                del self._items[idx]
        self._refresh_tree()

    def _clear_queue(self) -> None:
        if self._is_running:
            return
        self._items.clear()
        self._refresh_tree()

    def _browse_output_dir(self) -> None:
        d = filedialog.askdirectory(title="Select Output Folder", initialdir=self.output_dir_var.get())
        if d:
            self.output_dir_var.set(d)

    def _open_output_dir(self) -> None:
        try:
            _open_folder_in_os(self.output_dir_var.get().strip() or os.path.abspath("./downloads"))
        except Exception as e:
            messagebox.showerror("Error", f"Could not open folder:\n{e}")

    # ------------------------------------------
    # Logging & Queue Execution
    # ------------------------------------------

    def _append_log(self, msg: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _set_running_ui(self, running: bool) -> None:
        self._is_running = running
        self.start_btn.configure(state=tk.DISABLED if running else tk.NORMAL)
        self.cancel_btn.configure(state=tk.NORMAL if running else tk.DISABLED)

    def _start_queue(self) -> None:
        if self._is_running:
            return

        # Allow starting directly if user pasted a URL without clicking "Add to Queue"
        pending_url = self.url_var.get().strip()
        if pending_url:
            self._add_url_item()

        if not self._items:
            messagebox.showinfo("Queue Empty", "Add at least one URL, ZIP archive, or session folder first.")
            return

        ff_ok, _ = _check_ffmpeg_available()
        if not ff_ok:
            messagebox.showerror(
                "FFmpeg Not Found",
                "FFmpeg is required to render MP4/MP3 files.\n"
                "Install FFmpeg in your PATH or place ffmpeg.exe next to this application.",
            )
            return

        out_dir = self.output_dir_var.get().strip() or os.path.abspath("./downloads")
        os.makedirs(out_dir, exist_ok=True)

        fmt = FORMAT_MAP.get(self.format_var.get(), "mp4")
        width, height = QUALITY_PRESETS.get(self.quality_var.get(), (1280, 720))
        mode = MODE_MAP.get(self.mode_var.get(), "auto")
        export_slides = bool(self.export_slides_var.get())
        delete_zip = bool(self.delete_zip_var.get())
        overwrite = bool(self.overwrite_var.get())

        # Reset statuses for items not already done
        for item in self._items:
            if item.status not in ("Done", "Skipped"):
                item.status = "Pending"
        self._refresh_tree()

        self._cancel_event = threading.Event()
        self._set_running_ui(True)
        self.progress.configure(mode="determinate", value=0.0)
        self.status_var.set("Starting...")

        snapshot = list(self._items)

        def _worker() -> None:
            engine = ConversionEngine(
                log_fn=lambda m: self._ui_queue.put(("log", m)),
                status_fn=lambda txt, pct: self._ui_queue.put(("status", (txt, pct))),
                cancel_event=self._cancel_event,
            )
            self._engine = engine
            ok_cnt = skip_cnt = fail_cnt = 0

            for idx, item in enumerate(snapshot):
                if self._cancel_event.is_set():
                    break
                if item.status == "Done":
                    continue

                self._ui_queue.put(("row_status", (idx, "Running")))
                self._ui_queue.put(("log", "=" * 60))
                self._ui_queue.put(("log", f"[{idx + 1}/{len(snapshot)}] {item.output_name} ({item.kind})"))

                cfg = JobConfig(
                    output_dir=out_dir,
                    output_name=item.output_name,
                    output_format=fmt,
                    width=width,
                    height=height,
                    fps=6,
                    download_mode=mode,
                    delete_zip=delete_zip,
                    export_slides=export_slides,
                    overwrite=overwrite,
                )

                if item.kind == "dir":
                    res = engine.process_work_dir(item.source, cfg, default_stem=item.output_name)
                elif item.kind == "zip":
                    res = engine.process_local_zip(item.source, cfg)
                else:
                    res = engine.process_url(item.source, cfg)

                if res.status == "ok":
                    ok_cnt += 1
                    self._ui_queue.put(("row_status", (idx, "Done")))
                elif res.status == "skipped":
                    skip_cnt += 1
                    self._ui_queue.put(("row_status", (idx, "Skipped")))
                elif res.status == "cancelled":
                    self._ui_queue.put(("row_status", (idx, "Cancelled")))
                    break
                else:
                    fail_cnt += 1
                    self._ui_queue.put(("row_status", (idx, "Failed")))

            self._engine = None
            self._ui_queue.put(("done", (ok_cnt, skip_cnt, fail_cnt, self._cancel_event.is_set())))

        self._worker = threading.Thread(target=_worker, daemon=True)
        self._worker.start()

    def _cancel_queue(self) -> None:
        if not self._is_running:
            return
        self._append_log("[!] Cancellation requested...")
        self.status_var.set("Cancelling...")
        self._cancel_event.set()
        if self._engine is not None:
            self._engine.cancel()

    def _drain_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(str(payload))
                elif kind == "status":
                    txt, pct = payload  # type: ignore[misc]
                    self.status_var.set(str(txt))
                    if pct is None:
                        if str(self.progress.cget("mode")) != "indeterminate":
                            self.progress.configure(mode="indeterminate")
                            self.progress.start(12)
                    else:
                        if str(self.progress.cget("mode")) != "determinate":
                            self.progress.stop()
                            self.progress.configure(mode="determinate")
                        self.progress.configure(value=max(0.0, min(100.0, float(pct))))
                elif kind == "row_status":
                    idx, st = payload  # type: ignore[misc]
                    if 0 <= idx < len(self._items):
                        self._items[idx].status = str(st)
                        if self.tree.exists(str(idx)):
                            it = self._items[idx]
                            self.tree.item(
                                str(idx),
                                values=(idx + 1, it.kind.upper(), it.output_name, it.source, it.status),
                            )
                elif kind == "done":
                    ok_c, sk_c, fl_c, cancelled = payload  # type: ignore[misc]
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=0.0 if cancelled else 100.0)
                    self._set_running_ui(False)
                    if cancelled:
                        self.status_var.set("Cancelled.")
                        self._append_log("[-] Batch cancelled by user.")
                    else:
                        summary = f"Finished: {ok_c} succeeded | {sk_c} skipped | {fl_c} failed"
                        self.status_var.set(summary)
                        self._append_log("=" * 60)
                        self._append_log(f"[+] {summary}")
        except queue.Empty:
            pass
        finally:
            self.root.after(80, self._drain_ui_queue)

    def _on_close(self) -> None:
        if self._is_running:
            if not messagebox.askyesno(
                "Conversion In Progress",
                "A download or FFmpeg render is still running.\nCancel it and exit?",
            ):
                return
            self._cancel_queue()
        self.root.destroy()


def launch_gui() -> None:
    """Create the root Tk window (with Drag & Drop support if installed) and start mainloop."""
    root = TkinterDnD.Tk() if HAS_DND and TkinterDnD is not None else tk.Tk()
    AdobeConnectConverterApp(root)
    root.mainloop()


if __name__ == "__main__":
    launch_gui()
