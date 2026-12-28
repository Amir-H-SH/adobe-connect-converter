"""Modern desktop GUI for Adobe Connect Downloader & Converter v2."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import os
import queue
import re
import shutil
import site
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

from ac_converter import __version__
from ac_converter.composer import get_ffmpeg_path
from ac_converter.bidi_ui import format_ui_text
from ac_converter.engine import ConversionEngine, derive_name_from_url, get_default_output_dir
from ac_converter.models import JobConfig
from ac_converter.url_parser import fetch_page_title, sanitize_filename


def _ensure_local_venv_packages() -> None:
    """Attach local `.venv` site-packages if launched with system Python."""
    if getattr(sys, "frozen", False) or sys.prefix != sys.base_prefix:
        return
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    for venv_name in (".venv", "venv"):
        venv_dir = os.path.join(repo_root, venv_name)
        candidates = (
            [os.path.join(venv_dir, "Lib", "site-packages")]
            if os.name == "nt"
            else [
                os.path.join(venv_dir, "lib", ver, "site-packages"),
                os.path.join(venv_dir, "lib64", ver, "site-packages"),
            ]
        )
        for sp in candidates:
            if os.path.isdir(sp):
                site.addsitedir(sp)
                return


_ensure_local_venv_packages()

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


TAB_URL = "url"
TAB_LOCAL = "local"

QUALITY_PRESETS: dict[str, tuple[int, int]] = {
    "720p (1280x720)": (1280, 720),
    "1080p (1920x1080)": (1920, 1080),
}

MODE_MAP: dict[str, str] = {
    "Auto (RTMPS -> ZIP)": "auto",
    "RTMPS Direct": "rtmps",
    "ZIP Direct": "zip",
}

FORMAT_MAP: dict[str, str] = {
    "MP4 (Video + Audio)": "mp4",
    "MP3 (Audio Only)": "mp3",
}

LOG_PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "ok": "#4ec970",
        "err": "#ff6b6b",
        "warn": "#f0b44c",
        "info": "#6cb4ee",
        "sep": "#7a7a7a",
        "normal": "#dcdcdc",
    },
    "light": {
        "ok": "#1b7a3d",
        "err": "#c62828",
        "warn": "#b26a00",
        "info": "#1565c0",
        "sep": "#888888",
        "normal": "#222222",
    },
}

FALLBACK_UI_THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#1c1c1c",
        "surface": "#252526",
        "input_bg": "#2d2d30",
        "fg": "#e6e6e6",
        "muted_fg": "#9e9e9e",
        "border": "#3c3c3c",
        "btn_bg": "#333337",
        "btn_active": "#3e3e42",
        "accent": "#0078d4",
        "accent_active": "#1984d8",
        "select_bg": "#094771",
    },
    "light": {
        "bg": "#f3f3f3",
        "surface": "#ffffff",
        "input_bg": "#ffffff",
        "fg": "#1e1e1e",
        "muted_fg": "#6e6e6e",
        "border": "#d0d0d0",
        "btn_bg": "#e7e7e7",
        "btn_active": "#dcdcdc",
        "accent": "#0067c0",
        "accent_active": "#005a9e",
        "select_bg": "#cce4f7",
    },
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
    auto_named: bool = False


def resolve_unique_queue_name(existing_names: Iterable[str], base_name: str) -> str:
    """Return a sanitized filename stem guaranteed not to collide (case-insensitively) with `existing_names`."""
    lower_set = {n.lower() for n in existing_names}
    cand = sanitize_filename(base_name)
    if cand.lower() not in lower_set:
        return cand
    suffix = 2
    while f"{cand}_{suffix}".lower() in lower_set:
        suffix += 1
    return f"{cand}_{suffix}"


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


def classify_log_tag(message: str) -> str:
    """Map a log line prefix to its visual tag name."""
    s = message.lstrip()
    if s.startswith("[+]"):
        return "ok"
    if s.startswith("[!]"):
        return "err"
    if s.startswith("[-]"):
        return "warn"
    if s.startswith("[*]"):
        return "info"
    if s.startswith("====") or s.startswith("----"):
        return "sep"
    return "normal"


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


def enable_windows_dpi_awareness() -> bool:
    """
    Enable native High-DPI rendering on Windows before creating the Tk root window.
    Prevents Windows from bitmap-stretching the UI (which causes blurry text & borders)
    on 125% / 150% / 200% display scaling.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        # System DPI Aware (1) gives crisp native rendering across Windows 8.1 / 10 / 11
        # without Tk losing layout sync on WM_DPICHANGED.
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            return True
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
            return True
    except Exception:
        return False


def compute_window_geometry(
    base_w: int,
    base_h: int,
    screen_w: int,
    screen_h: int,
    dpi_scale: float = 1.0,
) -> tuple[int, int]:
    """Scale a base logical window size by `dpi_scale` while keeping it inside the screen bounds."""
    scale = max(1.0, min(2.5, float(dpi_scale)))
    margin_x = int(round(60 * scale))
    margin_y = int(round(90 * scale))
    max_w = max(480, screen_w - margin_x) if screen_w > 0 else int(round(base_w * scale))
    max_h = max(400, screen_h - margin_y) if screen_h > 0 else int(round(base_h * scale))
    return min(int(round(base_w * scale)), max_w), min(int(round(base_h * scale)), max_h)


def _apply_windows_titlebar_theme(window: tk.Misc, dark: bool) -> None:
    """Sync the Windows 10/11 native title bar with the active Dark/Light theme."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()
        val = ctypes.c_int(1 if dark else 0)
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10 20H1+), 19 = older Win10 builds
        for attr in (20, 19):
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)
            )
            if res == 0:
                break
    except Exception:
        pass


def _find_window_icon() -> str | None:
    """Locate a bundled or local .ico / .png icon inside `assets/` for the Tk window."""
    search_roots: list[str] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        search_roots.append(str(sys._MEIPASS))  # type: ignore[attr-defined]
    search_roots.extend([
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        os.getcwd(),
    ])

    preferred = ("app.ico", "icon.ico", "logo.ico", "app.png", "icon.png", "logo.png")
    for base in search_roots:
        assets_dir = os.path.join(base, "assets")
        if not os.path.isdir(assets_dir):
            continue
        for name in preferred:
            cand = os.path.join(assets_dir, name)
            if os.path.isfile(cand):
                return cand
        for ext in (".ico", ".png"):
            matches = sorted(fn for fn in os.listdir(assets_dir) if fn.lower().endswith(ext))
            if matches:
                return os.path.join(assets_dir, matches[0])
    return None


def _open_folder_in_os(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


class AdobeConnectConverterApp:
    """Main desktop GUI controller with separate URL and Local ZIP/Folder tabs."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self._dpi_scale = self._detect_dpi_scale()
        self.root.title(f"Adobe Connect Converter v{__version__}")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        win_w, win_h = compute_window_geometry(920, 720, sw, sh, self._dpi_scale)
        min_w, min_h = compute_window_geometry(780, 610, sw, sh, self._dpi_scale)
        self.root.geometry(f"{win_w}x{win_h}")
        self.root.minsize(min(min_w, win_w), min(min_h, win_h))

        self._theme = "dark"
        self._window_icon_ref = None
        self._apply_window_icon()
        self._queues: dict[str, list[QueueItem]] = {TAB_URL: [], TAB_LOCAL: []}
        self._name_lock = threading.Lock()
        self._active_run_tab: str | None = None
        self._active_menu: tk.Menu | None = None
        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._engine: ConversionEngine | None = None
        self._cancel_event = threading.Event()
        self._is_running = False

        # Tkinter variables
        self.url_var = tk.StringVar()
        self.custom_name_var = tk.StringVar()
        self.output_dir_var = tk.StringVar(value=get_default_output_dir())
        self.format_var = tk.StringVar(value="MP4 (Video + Audio)")
        self.quality_var = tk.StringVar(value="720p (1280x720)")
        self.mode_var = tk.StringVar(value="Auto (RTMPS -> ZIP)")
        self.export_slides_var = tk.BooleanVar(value=True)
        self.delete_zip_var = tk.BooleanVar(value=True)
        self.overwrite_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Ready.")

        self._apply_theme()
        self._build_ui()
        self._apply_text_widget_theme()
        self._sync_settings_for_tab()
        self._bind_universal_shortcuts()
        self._bind_menu_dismiss_handlers()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(80, self._drain_ui_queue)

    def _detect_dpi_scale(self) -> float:
        """Return display DPI scale factor on Windows (e.g. 1.25 / 1.5 / 2.0); 1.0 elsewhere."""
        if sys.platform != "win32":
            return 1.0
        try:
            dpi = float(self.root.winfo_fpixels("1i"))
            if dpi > 0:
                return max(1.0, min(2.5, dpi / 96.0))
        except Exception:
            pass
        return 1.0

    def _px(self, logical_px: int) -> int:
        """Scale a 96-DPI logical pixel size to physical pixels for High-DPI Windows displays."""
        return max(1, int(round(logical_px * self._dpi_scale)))

    def _apply_window_icon(self) -> None:
        """Apply application icon from assets/ across Windows and Linux."""
        icon_path = _find_window_icon()
        if not icon_path:
            return
        try:
            if os.name == "nt" and icon_path.lower().endswith(".ico"):
                self.root.iconbitmap(default=icon_path)
            else:
                from PIL import Image, ImageTk

                with Image.open(icon_path) as im:
                    photo = ImageTk.PhotoImage(im.convert("RGBA"))
                self._window_icon_ref = photo
                self.root.iconphoto(True, photo)
        except Exception:
            pass

    def _apply_theme(self) -> None:
        """Apply Fluent `sv_ttk` theme when installed, or built-in native Dark/Light `ttk` theme otherwise."""
        if HAS_SV_TTK and sv_ttk is not None:
            sv_ttk.set_theme(self._theme)
        else:
            self._apply_fallback_ttk_theme(self._theme)
        _apply_windows_titlebar_theme(self.root, dark=(self._theme == "dark"))
        self._configure_styles()

    def _apply_fallback_ttk_theme(self, theme_name: str) -> None:
        """Style standard `ttk` (`clam`) in clean Dark or Light colors when `sv_ttk` is not installed."""
        pal = FALLBACK_UI_THEMES.get(theme_name, FALLBACK_UI_THEMES["dark"])
        style = ttk.Style(self.root)
        try:
            if "clam" in style.theme_names():
                style.theme_use("clam")
        except tk.TclError:
            pass

        self.root.configure(background=pal["bg"])
        self.root.option_add("*TCombobox*Listbox*Background", pal["input_bg"])
        self.root.option_add("*TCombobox*Listbox*Foreground", pal["fg"])
        self.root.option_add("*TCombobox*Listbox*selectBackground", pal["accent"])
        self.root.option_add("*TCombobox*Listbox*selectForeground", "#ffffff")

        try:
            style.configure(".", background=pal["bg"], foreground=pal["fg"], bordercolor=pal["border"])
            style.configure("TFrame", background=pal["bg"])
            style.configure("TLabelframe", background=pal["bg"], bordercolor=pal["border"])
            style.configure("TLabelframe.Label", background=pal["bg"], foreground=pal["fg"])
            style.configure("TLabel", background=pal["bg"], foreground=pal["fg"])
            style.map("TLabel", foreground=[("disabled", pal["muted_fg"])])

            style.configure(
                "TButton",
                background=pal["btn_bg"],
                foreground=pal["fg"],
                bordercolor=pal["border"],
                focusthickness=1,
            )
            style.map(
                "TButton",
                background=[("active", pal["btn_active"]), ("disabled", pal["bg"])],
                foreground=[("disabled", pal["muted_fg"])],
            )
            style.configure(
                "Primary.Accent.TButton",
                background=pal["accent"],
                foreground="#ffffff",
                bordercolor=pal["accent"],
            )
            style.map(
                "Primary.Accent.TButton",
                background=[("active", pal["accent_active"]), ("disabled", pal["btn_bg"])],
                foreground=[("disabled", pal["muted_fg"])],
            )

            style.configure(
                "TEntry",
                fieldbackground=pal["input_bg"],
                foreground=pal["fg"],
                insertcolor=pal["fg"],
                bordercolor=pal["border"],
            )
            style.map(
                "TEntry",
                fieldbackground=[("disabled", pal["bg"])],
                foreground=[("disabled", pal["muted_fg"])],
            )

            style.configure(
                "TCombobox",
                fieldbackground=pal["input_bg"],
                background=pal["btn_bg"],
                foreground=pal["fg"],
                arrowcolor=pal["fg"],
                bordercolor=pal["border"],
            )
            style.map(
                "TCombobox",
                fieldbackground=[("readonly", pal["input_bg"]), ("disabled", pal["bg"])],
                foreground=[("readonly", pal["fg"]), ("disabled", pal["muted_fg"])],
            )

            style.configure("TCheckbutton", background=pal["bg"], foreground=pal["fg"], indicatorbackground=pal["input_bg"])
            style.map(
                "TCheckbutton",
                background=[("active", pal["bg"])],
                foreground=[("disabled", pal["muted_fg"])],
            )

            style.configure("TNotebook", background=pal["bg"], bordercolor=pal["border"])
            style.configure("TNotebook.Tab", background=pal["btn_bg"], foreground=pal["fg"], padding=(12, 6))
            style.map(
                "TNotebook.Tab",
                background=[("selected", pal["surface"]), ("active", pal["btn_active"])],
                foreground=[("disabled", pal["muted_fg"])],
            )

            style.configure(
                "Treeview",
                background=pal["surface"],
                fieldbackground=pal["surface"],
                foreground=pal["fg"],
                bordercolor=pal["border"],
            )
            style.map(
                "Treeview",
                background=[("selected", pal["select_bg"])],
                foreground=[("selected", "#ffffff" if theme_name == "dark" else pal["fg"])],
            )
            style.configure(
                "Treeview.Heading",
                background=pal["btn_bg"],
                foreground=pal["fg"],
                bordercolor=pal["border"],
            )
            style.map("Treeview.Heading", background=[("active", pal["btn_active"])])

            style.configure(
                "Horizontal.TProgressbar",
                troughcolor=pal["input_bg"],
                background=pal["accent"],
                bordercolor=pal["border"],
            )
            style.configure(
                "Vertical.TScrollbar",
                troughcolor=pal["bg"],
                background=pal["btn_bg"],
                arrowcolor=pal["fg"],
                bordercolor=pal["border"],
            )
        except tk.TclError:
            pass

    def _configure_styles(self) -> None:
        """Fine-tune ttk spacing and Treeview row height so Persian & English text breathe cleanly."""
        style = ttk.Style(self.root)
        try:
            style.configure("Treeview", rowheight=self._px(28))
            style.configure("Primary.Accent.TButton", padding=(self._px(16), self._px(7)))
            style.configure("Action.TButton", padding=(self._px(12), self._px(7)))
            style.configure("Compact.TButton", padding=(self._px(10), self._px(5)))
        except tk.TclError:
            pass

    # ------------------------------------------
    # UI Layout
    # ------------------------------------------

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, padding=(14, 10, 14, 12))
        container.pack(fill=tk.BOTH, expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(1, weight=3, minsize=self._px(195))  # Notebook (URL / Local tabs)
        container.rowconfigure(5, weight=2, minsize=self._px(130))  # Activity Log

        # --- Minimal Top Bar (Help & About + Theme Toggle) ---
        topbar = ttk.Frame(container)
        topbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))

        right_bar = ttk.Frame(topbar)
        right_bar.pack(side=tk.RIGHT)

        ttk.Button(
            right_bar, text="Help & About", style="Compact.TButton", command=self._show_help_about_dialog
        ).pack(side=tk.LEFT, padx=(0, 6))
        self.theme_btn = ttk.Button(
            right_bar,
            text=self._theme_button_label(),
            style="Compact.TButton",
            command=self._toggle_theme,
        )
        self.theme_btn.pack(side=tk.LEFT)

        # --- Tabbed Input & Queue Workspace ---
        self.notebook = ttk.Notebook(container)
        self.notebook.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self.url_tab = ttk.Frame(self.notebook, padding=10)
        self.local_tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(self.url_tab, text="  Download from URL  ")
        self.notebook.add(self.local_tab, text="  Local ZIP / Folder  ")

        self._build_url_tab(self.url_tab)
        self._build_local_tab(self.local_tab)

        # --- Output & Settings (adapts per active tab) ---
        opts_frame = ttk.LabelFrame(container, text="Output & Settings", padding=10)
        opts_frame.grid(row=2, column=0, sticky="ew", pady=(0, 10))

        out_row = ttk.Frame(opts_frame)
        out_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(out_row, text="Output Folder:").pack(side=tk.LEFT, padx=(0, 6))
        self.out_entry = ttk.Entry(out_row, textvariable=self.output_dir_var)
        self.out_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self._attach_context_menu(self.out_entry)
        self.browse_out_btn = ttk.Button(
            out_row, text="Browse...", style="Compact.TButton", command=self._browse_output_dir
        )
        self.browse_out_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.open_out_btn = ttk.Button(
            out_row, text="Open Folder", style="Compact.TButton", command=self._open_output_dir
        )
        self.open_out_btn.pack(side=tk.LEFT)

        combo_row = ttk.Frame(opts_frame)
        combo_row.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(combo_row, text="Format:").pack(side=tk.LEFT, padx=(0, 5))
        self.fmt_combo = ttk.Combobox(
            combo_row, textvariable=self.format_var, values=list(FORMAT_MAP.keys()), state="readonly", width=20
        )
        self.fmt_combo.pack(side=tk.LEFT, padx=(0, 14))
        self.fmt_combo.bind("<<ComboboxSelected>>", self._on_format_changed)

        ttk.Label(combo_row, text="Quality:").pack(side=tk.LEFT, padx=(0, 5))
        self.qual_combo = ttk.Combobox(
            combo_row, textvariable=self.quality_var, values=list(QUALITY_PRESETS.keys()), state="readonly", width=18
        )
        self.qual_combo.pack(side=tk.LEFT, padx=(0, 14))

        self.mode_label = ttk.Label(combo_row, text="Mode:")
        self.mode_combo = ttk.Combobox(
            combo_row, textvariable=self.mode_var, values=list(MODE_MAP.keys()), state="readonly", width=20
        )

        self.chk_row = ttk.Frame(opts_frame)
        self.chk_row.pack(fill=tk.X)

        self.export_slides_chk = ttk.Checkbutton(
            self.chk_row, text="Save original PDF/PPTX slides alongside output", variable=self.export_slides_var
        )
        self.delete_zip_chk = ttk.Checkbutton(
            self.chk_row, text="Delete temp ZIP after conversion", variable=self.delete_zip_var
        )
        self.overwrite_chk = ttk.Checkbutton(
            self.chk_row, text="Overwrite existing files", variable=self.overwrite_var
        )

        # --- Primary Action Row & Status ---
        ctrl_row = ttk.Frame(container)
        ctrl_row.grid(row=3, column=0, sticky="ew", pady=(0, 6))

        self.start_btn = ttk.Button(
            ctrl_row, text="Start Conversion", style="Primary.Accent.TButton", command=self._start_queue
        )
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.cancel_btn = ttk.Button(
            ctrl_row, text="Cancel", style="Action.TButton", command=self._cancel_queue, state=tk.DISABLED
        )
        self.cancel_btn.pack(side=tk.LEFT)

        ttk.Label(ctrl_row, textvariable=self.status_var).pack(side=tk.RIGHT)

        self.progress = ttk.Progressbar(container, mode="determinate", maximum=100.0)
        self.progress.grid(row=4, column=0, sticky="ew", pady=(0, 10))

        # --- Color-Coded Activity Log ---
        log_frame = ttk.LabelFrame(container, text="Activity Log", padding=6)
        log_frame.grid(row=5, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            height=7,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Consolas", 9) if os.name == "nt" else ("Monospace", 9),
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self._attach_context_menu(self.log_text, readonly=True)

        log_btns = ttk.Frame(log_frame)
        log_btns.grid(row=1, column=0, sticky="ew", pady=(5, 0))
        ttk.Button(log_btns, text="Clear Log", style="Compact.TButton", command=self._clear_log).pack(
            side=tk.RIGHT
        )

    def _build_url_tab(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)

        row1 = ttk.Frame(parent)
        row1.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        ttk.Label(row1, text="Name:").pack(side=tk.LEFT, padx=(0, 6))
        self.name_entry = ttk.Entry(row1, textvariable=self.custom_name_var, width=24)
        self.name_entry.pack(side=tk.LEFT, padx=(0, 10))
        self.name_entry.bind("<Return>", lambda _e: self._add_url_item())
        self._attach_context_menu(self.name_entry)

        ttk.Label(row1, text="URL:").pack(side=tk.LEFT, padx=(0, 6))
        self.url_entry = ttk.Entry(row1, textvariable=self.url_var)
        self.url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.url_entry.bind("<Return>", lambda _e: self._add_url_item())
        self._attach_context_menu(self.url_entry)

        self.add_url_btn = ttk.Button(
            row1, text="Add to Queue", style="Compact.TButton", command=self._add_url_item
        )
        self.add_url_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.import_batch_btn = ttk.Button(
            row1, text="Import .txt...", style="Compact.TButton", command=self._import_batch_urls
        )
        self.import_batch_btn.pack(side=tk.LEFT)

        tree_wrap = ttk.Frame(parent)
        tree_wrap.grid(row=1, column=0, sticky="nsew")
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        cols = ("idx", "name", "source", "status")
        self.url_tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=6, selectmode="extended")
        self.url_tree.heading("idx", text="#")
        self.url_tree.heading("name", text="Output Name")
        self.url_tree.heading("source", text="Recording URL")
        self.url_tree.heading("status", text="Status")

        self.url_tree.column("idx", width=self._px(36), minwidth=self._px(32), stretch=False, anchor=tk.CENTER)
        self.url_tree.column("name", width=self._px(220), minwidth=self._px(140), stretch=False)
        self.url_tree.column("source", width=self._px(430), minwidth=self._px(220), stretch=True)
        self.url_tree.column("status", width=self._px(110), minwidth=self._px(90), stretch=False, anchor=tk.CENTER)

        scroll = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self.url_tree.yview)
        self.url_tree.configure(yscrollcommand=scroll.set)
        self.url_tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        self._attach_queue_context_menu(self.url_tree, TAB_URL)

    def _build_local_tab(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)

        row1 = ttk.Frame(parent)
        row1.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        self.add_zip_btn = ttk.Button(
            row1, text="Add ZIP File(s)", style="Compact.TButton", command=self._browse_zip_files
        )
        self.add_zip_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.add_dir_btn = ttk.Button(
            row1, text="Add Session Folder", style="Compact.TButton", command=self._browse_work_dir
        )
        self.add_dir_btn.pack(side=tk.LEFT, padx=(0, 10))
        if HAS_DND:
            ttk.Label(row1, text="Tip: Drag & drop .zip files or folders below").pack(side=tk.LEFT)

        tree_wrap = ttk.Frame(parent)
        tree_wrap.grid(row=1, column=0, sticky="nsew")
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        cols = ("idx", "kind", "name", "source", "status")
        self.local_tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=6, selectmode="extended")
        self.local_tree.heading("idx", text="#")
        self.local_tree.heading("kind", text="Type")
        self.local_tree.heading("name", text="Output Name")
        self.local_tree.heading("source", text="Local Path")
        self.local_tree.heading("status", text="Status")

        self.local_tree.column("idx", width=self._px(36), minwidth=self._px(32), stretch=False, anchor=tk.CENTER)
        self.local_tree.column("kind", width=self._px(66), minwidth=self._px(55), stretch=False, anchor=tk.CENTER)
        self.local_tree.column("name", width=self._px(210), minwidth=self._px(130), stretch=False)
        self.local_tree.column("source", width=self._px(380), minwidth=self._px(200), stretch=True)
        self.local_tree.column("status", width=self._px(110), minwidth=self._px(90), stretch=False, anchor=tk.CENTER)

        scroll = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self.local_tree.yview)
        self.local_tree.configure(yscrollcommand=scroll.set)
        self.local_tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        self._attach_queue_context_menu(self.local_tree, TAB_LOCAL)

        if HAS_DND:
            for target_widget in (parent, self.local_tree):
                try:
                    target_widget.drop_target_register(DND_FILES)  # type: ignore[attr-defined]
                    target_widget.dnd_bind("<<Drop>>", self._on_drop_files)  # type: ignore[attr-defined]
                except Exception:
                    pass

    # ------------------------------------------
    # Tab & Settings Synchronization
    # ------------------------------------------

    def _current_tab_key(self) -> str:
        sel = self.notebook.select()
        return TAB_LOCAL if sel == str(self.local_tab) else TAB_URL

    def _on_tab_changed(self, _event: tk.Event | None = None) -> None:
        self._close_active_menu()
        self._sync_settings_for_tab()

    def _sync_settings_for_tab(self) -> None:
        tab = self._current_tab_key()

        for w in (
            self.mode_label,
            self.mode_combo,
            self.export_slides_chk,
            self.delete_zip_chk,
            self.overwrite_chk,
        ):
            w.pack_forget()

        if tab == TAB_URL:
            self.mode_label.pack(side=tk.LEFT, padx=(0, 5))
            self.mode_combo.pack(side=tk.LEFT)
            self.export_slides_chk.pack(side=tk.LEFT, padx=(0, 16))
            self.delete_zip_chk.pack(side=tk.LEFT, padx=(0, 16))
            self.overwrite_chk.pack(side=tk.LEFT)
        else:
            self.export_slides_chk.pack(side=tk.LEFT, padx=(0, 16))
            self.overwrite_chk.pack(side=tk.LEFT)

        self._on_format_changed()

    def _on_format_changed(self, _event: tk.Event | None = None) -> None:
        if self._is_running:
            return
        is_mp4 = FORMAT_MAP.get(self.format_var.get(), "mp4") == "mp4"
        self.qual_combo.configure(state="readonly" if is_mp4 else tk.DISABLED)
        self.export_slides_chk.configure(state=tk.NORMAL if is_mp4 else tk.DISABLED)

    # ------------------------------------------
    # Help & About Dialog + Theme Toggle
    # ------------------------------------------

    def _show_help_about_dialog(self) -> None:
        self._close_active_menu()
        dlg = tk.Toplevel(self.root)
        dlg.title("Help & About")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        dw, dh = compute_window_geometry(560, 460, sw, sh, self._dpi_scale)
        dmw, dmh = compute_window_geometry(480, 380, sw, sh, self._dpi_scale)
        dlg.geometry(f"{dw}x{dh}")
        dlg.minsize(min(dmw, dw), min(dmh, dh))
        dlg.transient(self.root)
        dlg.grab_set()
        _apply_windows_titlebar_theme(dlg, dark=(self._theme == "dark"))

        wrap = ttk.Frame(dlg, padding=14)
        wrap.pack(fill=tk.BOTH, expand=True)

        nb = ttk.Notebook(wrap)
        nb.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        # --- Tab 1: Quick Guide (Help) ---
        help_tab = ttk.Frame(nb, padding=10)
        nb.add(help_tab, text="  Quick Guide  ")

        pal = FALLBACK_UI_THEMES.get(self._theme, FALLBACK_UI_THEMES["dark"])
        help_text = scrolledtext.ScrolledText(
            help_tab,
            wrap=tk.WORD,
            font=("Segoe UI", 9) if os.name == "nt" else ("TkDefaultFont", 10),
            borderwidth=0,
            highlightthickness=0,
            background=pal["surface"],
            foreground=pal["fg"],
            insertbackground=pal["fg"],
        )
        help_text.pack(fill=tk.BOTH, expand=True)

        bold_font = ("Segoe UI", 10, "bold") if os.name == "nt" else ("TkDefaultFont", 10, "bold")
        help_text.tag_configure("heading", font=bold_font)

        sections = [
            (
                "1. Downloading a Class from URL\n",
                "• Open the recorded class from your university LMS / Moodle so it loads in your browser.\n"
                "• Copy the full URL from the browser address bar (make sure it contains ?session=...).\n"
                "• Turn off VPN/proxy if your university server only accepts local connections.\n"
                "• Paste the URL into the 'URL' field and press Enter or click 'Add to Queue'.\n"
                "• Leave 'Name' blank to automatically detect the class title from the page.\n\n",
            ),
            (
                "2. Choosing Download Mode\n",
                "• Auto (RTMPS -> ZIP): Connects via RTMPS first (port 2443) for full PDF/PPTX slides &\n"
                "  whiteboard; automatically switches to HTTP ZIP if RTMPS streaming is unreachable.\n"
                "• RTMPS Direct: Only uses RTMPS media streaming (no ZIP fallback).\n"
                "• ZIP Direct: Only attempts HTTP meeting.zip download.\n\n",
            ),
            (
                "3. Converting Local ZIPs or Folders\n",
                "• Switch to the 'Local ZIP / Folder' tab to convert downloaded .zip archives or extracted\n"
                "  recording folders offline. You can also drag & drop files directly into the queue.\n\n",
            ),
            (
                "4. Queue Shortcuts & Editing\n",
                "• Right-click any row in the queue to Rename, Remove Selected, or Clear Queue.\n"
                "• Double-click a row to quickly rename its output file before converting.\n"
                "• Press Delete to remove selected items.\n"
                "• Ctrl+C / V / X / A work seamlessly on both English and Persian keyboard layouts.\n\n",
            ),
            (
                "5. Troubleshooting\n",
                "• Session expired / Login required: Re-open the recording from LMS and copy a fresh URL.\n"
                "• FFmpeg not found: Install FFmpeg in your system PATH or place ffmpeg.exe next to the app.\n",
            ),
        ]
        for heading, body_txt in sections:
            help_text.insert(tk.END, heading, "heading")
            help_text.insert(tk.END, body_txt)
        help_text.configure(state=tk.DISABLED)

        # --- Tab 2: About ---
        about_tab = ttk.Frame(nb, padding=16)
        nb.add(about_tab, text="  About  ")

        title_font = ("Segoe UI", 13, "bold") if os.name == "nt" else ("TkDefaultFont", 13, "bold")
        ttk.Label(about_tab, text=f"Adobe Connect Converter v{__version__}", font=title_font).pack(anchor=tk.W)
        ttk.Label(
            about_tab,
            text=(
                "Cross-platform RTMPS & ZIP VOD downloader and converter for Adobe Connect\n"
                "recordings, with synchronized PDF/PowerPoint slides, anti-aliased whiteboard\n"
                "annotations, screenshare layering, Pause/Resume compaction, and MP3 export."
            ),
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(10, 14))

        ff_ok, ff_loc = _check_ffmpeg_available()
        ff_status = f"Ready ({ff_loc})" if ff_ok else "Not found in PATH"
        info_lines = (
            "Supported Servers: Adobe Connect 9 – 11.2+ (ZIP & RTMPS port 2443)\n"
            f"FFmpeg: {ff_status}\n"
            "License: MIT License\n"
            "Author: Amirhossein Shahmohammadi (GitHub: Amir-H-SH)"
        )
        ttk.Label(about_tab, text=info_lines, justify=tk.LEFT).pack(anchor=tk.W)

        btn_bar = ttk.Frame(wrap)
        btn_bar.pack(fill=tk.X)
        ttk.Button(btn_bar, text="Close", style="Compact.TButton", command=dlg.destroy).pack(side=tk.RIGHT)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

        dlg.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - dlg.winfo_width()) // 2
        y = self.root.winfo_y() + (self.root.winfo_height() - dlg.winfo_height()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")

    def _theme_button_label(self) -> str:
        return "☀ Light Mode" if self._theme == "dark" else "☾ Dark Mode"

    def _toggle_theme(self) -> None:
        self._close_active_menu()
        self._theme = "light" if self._theme == "dark" else "dark"
        self._apply_theme()
        self._apply_text_widget_theme()
        self.theme_btn.configure(text=self._theme_button_label())

    def _apply_text_widget_theme(self) -> None:
        pal = FALLBACK_UI_THEMES.get(self._theme, FALLBACK_UI_THEMES["dark"])
        self.log_text.configure(
            background=pal["surface"],
            foreground=pal["fg"],
            insertbackground=pal["fg"],
            selectbackground=pal["select_bg"],
            selectforeground="#ffffff" if self._theme == "dark" else pal["fg"],
        )
        self._apply_log_colors()

    def _apply_log_colors(self) -> None:
        palette = LOG_PALETTES.get(self._theme, LOG_PALETTES["dark"])
        for tag, color in palette.items():
            self.log_text.tag_configure(tag, foreground=color)

    # ------------------------------------------
    # Keyboard Shortcuts & Reliable Context Menus
    # ------------------------------------------

    def _bind_universal_shortcuts(self) -> None:
        """Make Ctrl+C/V/X/A work across English and Persian/Arabic keyboard layouts."""
        def _on_ctrl_key(event: tk.Event) -> str | None:
            widget = event.widget
            if not isinstance(widget, (tk.Entry, ttk.Entry, tk.Text)):
                return None

            ks = (event.keysym or "").lower()
            if ks in ("c", "v", "x", "a"):
                return None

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

    def _bind_menu_dismiss_handlers(self) -> None:
        """Ensure popup context menus close cleanly on outside clicks, Escape, focus loss, or window move."""
        def _on_outside_click(event: tk.Event) -> None:
            if self._active_menu is None:
                return
            if event.widget is self._active_menu or str(event.widget) == str(self._active_menu):
                return
            self._close_active_menu()

        self.root.bind_all("<Button-1>", _on_outside_click, add="+")
        self.root.bind_all("<Button-2>", _on_outside_click, add="+")
        self.root.bind_all("<Escape>", lambda _e: self._close_active_menu(), add="+")
        self.root.bind("<FocusOut>", lambda _e: self._close_active_menu(), add="+")
        self.root.bind("<Configure>", lambda _e: self._close_active_menu(), add="+")

    def _close_active_menu(self) -> None:
        menu = self._active_menu
        if menu is None:
            return
        self._active_menu = None
        try:
            menu.unpost()
        except tk.TclError:
            pass

    def _show_popup_menu(self, menu: tk.Menu, x_root: int, y_root: int) -> None:
        self._close_active_menu()
        self._active_menu = menu
        if os.name == "nt":
            try:
                menu.tk_popup(x_root, y_root)
            finally:
                menu.grab_release()
                if self._active_menu is menu:
                    self._active_menu = None
        else:
            menu.post(x_root, y_root)

    def _attach_context_menu(self, widget: tk.Widget, readonly: bool = False) -> None:
        menu = tk.Menu(widget, tearoff=0)

        def _invoke(fn) -> None:
            self._close_active_menu()
            fn()

        if not readonly:
            menu.add_command(label="Cut", command=lambda: _invoke(lambda: widget.event_generate("<<Cut>>")))
        menu.add_command(label="Copy", command=lambda: _invoke(lambda: widget.event_generate("<<Copy>>")))
        if not readonly:
            menu.add_command(label="Paste", command=lambda: _invoke(lambda: widget.event_generate("<<Paste>>")))
        menu.add_separator()
        menu.add_command(label="Select All", command=lambda: _invoke(lambda: self._select_all(widget)))

        def _popup(ev: tk.Event) -> str:
            if not readonly and str(widget.cget("state")) == "disabled":
                return "break"
            widget.focus_set()
            self._show_popup_menu(menu, ev.x_root, ev.y_root)
            return "break"

        widget.bind("<Button-3>", _popup)

    def _attach_queue_context_menu(self, tree: ttk.Treeview, tab: str) -> None:
        menu = tk.Menu(tree, tearoff=0)

        def _do_rename() -> None:
            self._close_active_menu()
            self._rename_selected(tab)

        def _do_remove() -> None:
            self._close_active_menu()
            self._remove_selected(tab)

        def _do_clear() -> None:
            self._close_active_menu()
            self._clear_queue(tab)

        menu.add_command(label="Rename...", command=_do_rename)
        menu.add_separator()
        menu.add_command(label="Remove Selected", command=_do_remove)
        menu.add_command(label="Clear Queue", command=_do_clear)

        def _popup(ev: tk.Event) -> str:
            tree.focus_set()
            row_id = tree.identify_row(ev.y)
            if row_id and row_id not in tree.selection():
                tree.selection_set(row_id)

            can_edit = not self._is_running
            sel = tree.selection()
            has_items = bool(self._queues[tab])
            menu.entryconfigure("Rename...", state=tk.NORMAL if (can_edit and len(sel) == 1) else tk.DISABLED)
            menu.entryconfigure("Remove Selected", state=tk.NORMAL if (can_edit and bool(sel)) else tk.DISABLED)
            menu.entryconfigure("Clear Queue", state=tk.NORMAL if (can_edit and has_items) else tk.DISABLED)

            self._show_popup_menu(menu, ev.x_root, ev.y_root)
            return "break"

        tree.bind("<Button-3>", _popup)
        tree.bind("<Double-1>", lambda _e: self._rename_selected(tab))
        tree.bind("<Delete>", lambda _e: self._remove_selected(tab))

    @staticmethod
    def _select_all(widget: tk.Widget) -> None:
        if isinstance(widget, (tk.Entry, ttk.Entry)):
            widget.selection_range(0, tk.END)
            widget.icursor(tk.END)
        elif isinstance(widget, tk.Text):
            widget.tag_add(tk.SEL, "1.0", tk.END)

    # ------------------------------------------
    # Queue Management (Per Tab)
    # ------------------------------------------

    def _tree_for_tab(self, tab: str) -> ttk.Treeview:
        return self.url_tree if tab == TAB_URL else self.local_tree

    def _unique_name(self, tab: str, base_name: str, skip_item: QueueItem | None = None) -> str:
        existing = [
            it.output_name
            for it in self._queues[tab]
            if it is not skip_item
        ]
        return resolve_unique_queue_name(existing, base_name)

    def _refresh_tree(self, tab: str) -> None:
        tree = self._tree_for_tab(tab)
        items = self._queues[tab]
        for child in tree.get_children():
            tree.delete(child)
        for idx, item in enumerate(items, 1):
            disp_name = format_ui_text(item.output_name)
            disp_src = format_ui_text(item.source) if item.kind != "url" else item.source
            if tab == TAB_URL:
                vals = (idx, disp_name, disp_src, item.status)
            else:
                vals = (idx, item.kind.upper(), disp_name, disp_src, item.status)
            tree.insert("", tk.END, iid=str(idx - 1), values=vals)

    def _fetch_title_async(self, item: QueueItem) -> None:
        """Background title lookup so adding a URL stays instant while resolving the real class name."""
        def _task() -> None:
            title = fetch_page_title(item.source)
            if title:
                self._ui_queue.put(("auto_title", (item, title)))

        threading.Thread(target=_task, daemon=True).start()

    def _enqueue_target(self, tab: str, raw_target: str, custom_name: str = "") -> bool:
        if self._is_running:
            return False
        cleaned = raw_target.strip()
        if not cleaned:
            return False

        kind, default_name = classify_target(cleaned)
        if tab == TAB_URL and kind != "url":
            tab = TAB_LOCAL
        elif tab == TAB_LOCAL and kind == "url":
            tab = TAB_URL

        auto_named = (kind == "url") and not custom_name.strip()
        base_name = custom_name.strip() if custom_name.strip() else default_name
        with self._name_lock:
            out_name = self._unique_name(tab, base_name)
            item = QueueItem(source=cleaned, kind=kind, output_name=out_name, auto_named=auto_named)
            self._queues[tab].append(item)
        self._refresh_tree(tab)

        if auto_named:
            self._fetch_title_async(item)
        return True

    def _add_url_item(self) -> None:
        if self._is_running:
            return
        raw = self.url_var.get().strip()
        if not raw:
            messagebox.showinfo("Missing URL", "Paste an Adobe Connect recording URL (with ?session=...) first.")
            return
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if not lines:
            return
        custom = self.custom_name_var.get() if len(lines) == 1 else ""
        added = False
        for target in lines:
            if self._enqueue_target(TAB_URL, target, custom):
                added = True
        if added:
            self.url_var.set("")
            self.custom_name_var.set("")

    def _import_batch_urls(self) -> None:
        if self._is_running:
            return
        path = filedialog.askopenfilename(
            title="Select Batch Text File (one URL/path per line)",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            targets = load_batch_file(path)
        except Exception as e:
            messagebox.showerror("Error", f"Could not read batch file:\n{e}")
            return
        for target in targets:
            self._enqueue_target(TAB_URL, target)

    def _browse_zip_files(self) -> None:
        if self._is_running:
            return
        paths = filedialog.askopenfilenames(
            title="Select Adobe Connect ZIP Archive(s)",
            filetypes=[("ZIP archives", "*.zip"), ("All files", "*.*")],
        )
        for p in paths:
            self._enqueue_target(TAB_LOCAL, p)

    def _browse_work_dir(self) -> None:
        if self._is_running:
            return
        folder = filedialog.askdirectory(title="Select Extracted / Downloaded Session Folder")
        if folder:
            self._enqueue_target(TAB_LOCAL, folder)

    def _on_drop_files(self, event: tk.Event) -> None:
        if self._is_running:
            return
        for p in parse_dropped_paths(getattr(event, "data", "")):
            self._enqueue_target(TAB_LOCAL, p)

    def _rename_selected(self, tab: str) -> None:
        if self._is_running:
            return
        tree = self._tree_for_tab(tab)
        sel = tree.selection()
        if len(sel) != 1:
            return
        idx = int(sel[0])
        items = self._queues[tab]
        if not (0 <= idx < len(items)):
            return
        item = items[idx]
        new_name = simpledialog.askstring(
            "Rename Output",
            "Output filename (without extension):",
            initialvalue=item.output_name,
            parent=self.root,
        )
        if new_name and new_name.strip():
            with self._name_lock:
                item.output_name = self._unique_name(tab, new_name.strip(), skip_item=item)
                item.auto_named = False
            self._refresh_tree(tab)

    def _remove_selected(self, tab: str) -> None:
        if self._is_running:
            return
        tree = self._tree_for_tab(tab)
        sel = [int(i) for i in tree.selection()]
        if not sel:
            return
        with self._name_lock:
            items = self._queues[tab]
            for idx in sorted(sel, reverse=True):
                if 0 <= idx < len(items):
                    del items[idx]
        self._refresh_tree(tab)

    def _clear_queue(self, tab: str) -> None:
        if self._is_running:
            return
        with self._name_lock:
            self._queues[tab].clear()
        self._refresh_tree(tab)

    def _browse_output_dir(self) -> None:
        d = filedialog.askdirectory(title="Select Output Folder", initialdir=self.output_dir_var.get())
        if d:
            self.output_dir_var.set(d)

    def _open_output_dir(self) -> None:
        try:
            _open_folder_in_os(self.output_dir_var.get().strip() or get_default_output_dir())
        except Exception as e:
            messagebox.showerror("Error", f"Could not open folder:\n{e}")

    # ------------------------------------------
    # Logging & Queue Execution
    # ------------------------------------------

    def _append_log(self, msg: str) -> None:
        tag = classify_log_tag(msg)
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, format_ui_text(msg) + "\n", tag)
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _set_running_ui(self, running: bool, active_tab: str | None = None) -> None:
        self._is_running = running
        self._active_run_tab = active_tab if running else None
        self.start_btn.configure(state=tk.DISABLED if running else tk.NORMAL)
        self.cancel_btn.configure(state=tk.NORMAL if running else tk.DISABLED)

        if running:
            for w in (
                self.name_entry,
                self.url_entry,
                self.add_url_btn,
                self.import_batch_btn,
                self.add_zip_btn,
                self.add_dir_btn,
                self.out_entry,
                self.browse_out_btn,
                self.open_out_btn,
                self.fmt_combo,
                self.qual_combo,
                self.mode_combo,
                self.export_slides_chk,
                self.delete_zip_chk,
                self.overwrite_chk,
            ):
                w.configure(state=tk.DISABLED)
        else:
            for w in (
                self.name_entry,
                self.url_entry,
                self.add_url_btn,
                self.import_batch_btn,
                self.add_zip_btn,
                self.add_dir_btn,
                self.out_entry,
                self.browse_out_btn,
                self.open_out_btn,
            ):
                w.configure(state=tk.NORMAL)
            self.fmt_combo.configure(state="readonly")
            self.mode_combo.configure(state="readonly")
            self.delete_zip_chk.configure(state=tk.NORMAL)
            self.overwrite_chk.configure(state=tk.NORMAL)
            # Restores qual_combo and export_slides_chk respecting MP4 vs MP3 selection
            self._on_format_changed()

        if running and active_tab is not None:
            other_tab = self.local_tab if active_tab == TAB_URL else self.url_tab
            self.notebook.tab(other_tab, state="disabled")
        else:
            self.notebook.tab(self.url_tab, state="normal")
            self.notebook.tab(self.local_tab, state="normal")

    def _start_queue(self) -> None:
        self._close_active_menu()
        if self._is_running:
            return

        tab = self._current_tab_key()

        if tab == TAB_URL and self.url_var.get().strip():
            self._add_url_item()

        items = self._queues[tab]
        if not items:
            hint = (
                "Paste a recording URL and add it to the queue first."
                if tab == TAB_URL
                else "Add at least one local .zip archive or session folder first."
            )
            messagebox.showinfo("Queue Empty", hint)
            return

        ff_ok, _ = _check_ffmpeg_available()
        if not ff_ok:
            messagebox.showerror(
                "FFmpeg Not Found",
                "FFmpeg is required to render MP4/MP3 files.\n"
                "Install FFmpeg in your PATH or place ffmpeg.exe next to this application.",
            )
            return

        out_dir = self.output_dir_var.get().strip() or get_default_output_dir()
        os.makedirs(out_dir, exist_ok=True)

        fmt = FORMAT_MAP.get(self.format_var.get(), "mp4")
        width, height = QUALITY_PRESETS.get(self.quality_var.get(), (1280, 720))
        mode = MODE_MAP.get(self.mode_var.get(), "auto") if tab == TAB_URL else "zip"
        export_slides = bool(self.export_slides_var.get())
        delete_zip = bool(self.delete_zip_var.get()) if tab == TAB_URL else False
        overwrite = bool(self.overwrite_var.get())

        for item in items:
            if item.status not in ("Done", "Skipped"):
                item.status = "Pending"
        self._refresh_tree(tab)

        self._cancel_event = threading.Event()
        self._set_running_ui(True, active_tab=tab)
        self.progress.configure(mode="determinate", value=0.0)
        self.status_var.set("Starting...")

        snapshot = list(items)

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

                # If user clicked Start immediately before background title lookup finished,
                # resolve and deduplicate the real page title atomically under _name_lock.
                with self._name_lock:
                    need_title_fetch = item.kind == "url" and item.auto_named
                    effective_name = item.output_name

                if need_title_fetch:
                    fetched_title = fetch_page_title(item.source)
                    with self._name_lock:
                        if item.auto_named:
                            if fetched_title:
                                item.output_name = self._unique_name(
                                    tab, fetched_title, skip_item=item
                                )
                            item.auto_named = False
                        effective_name = item.output_name

                self._ui_queue.put(("row_status", (tab, idx, "Running")))
                self._ui_queue.put(("log", "=" * 60))
                self._ui_queue.put(("log", f"[{idx + 1}/{len(snapshot)}] {effective_name} ({item.kind})"))

                cfg = JobConfig(
                    output_dir=out_dir,
                    output_name=effective_name,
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
                    res = engine.process_work_dir(
                        item.source,
                        cfg,
                        default_stem=effective_name,
                        preserve_source_dir=True,
                    )
                elif item.kind == "zip":
                    res = engine.process_local_zip(item.source, cfg)
                else:
                    res = engine.process_url(item.source, cfg)

                if res.status == "ok":
                    ok_cnt += 1
                    self._ui_queue.put(("row_status", (tab, idx, "Done")))
                elif res.status == "skipped":
                    skip_cnt += 1
                    self._ui_queue.put(("row_status", (tab, idx, "Skipped")))
                elif res.status == "cancelled":
                    self._ui_queue.put(("row_status", (tab, idx, "Cancelled")))
                    break
                else:
                    fail_cnt += 1
                    self._ui_queue.put(("row_status", (tab, idx, "Failed")))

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
                elif kind == "auto_title":
                    item_obj, new_title = payload  # type: ignore[misc]
                    updated = False
                    with self._name_lock:
                        if (
                            isinstance(item_obj, QueueItem)
                            and item_obj.auto_named
                            and item_obj in self._queues[TAB_URL]
                        ):
                            item_obj.output_name = self._unique_name(
                                TAB_URL, str(new_title), skip_item=item_obj
                            )
                            item_obj.auto_named = False
                            updated = True
                    if updated:
                        self._refresh_tree(TAB_URL)
                elif kind == "status":
                    txt, pct = payload  # type: ignore[misc]
                    self.status_var.set(format_ui_text(str(txt)))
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
                    tab, idx, st = payload  # type: ignore[misc]
                    items = self._queues.get(str(tab), [])
                    tree = self._tree_for_tab(str(tab))
                    if 0 <= idx < len(items):
                        items[idx].status = str(st)
                        if tree.exists(str(idx)):
                            it = items[idx]
                            disp_name = format_ui_text(it.output_name)
                            disp_src = format_ui_text(it.source) if it.kind != "url" else it.source
                            if tab == TAB_URL:
                                vals = (idx + 1, disp_name, disp_src, it.status)
                            else:
                                vals = (idx + 1, it.kind.upper(), disp_name, disp_src, it.status)
                            tree.item(str(idx), values=vals)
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
        self._close_active_menu()
        if self._is_running:
            if not messagebox.askyesno(
                "Conversion In Progress",
                "A download or FFmpeg render is still running.\nCancel it and exit?",
            ):
                return
            self._cancel_queue()
            if self._worker is not None and self._worker.is_alive():
                self._worker.join(timeout=2.5)
        self.root.destroy()


def launch_gui() -> None:
    """Enable Windows High-DPI awareness, create the root Tk window, and start mainloop."""
    enable_windows_dpi_awareness()
    root = TkinterDnD.Tk() if HAS_DND and TkinterDnD is not None else tk.Tk()
    AdobeConnectConverterApp(root)
    root.mainloop()


if __name__ == "__main__":
    launch_gui()
