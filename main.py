"""Unified entry point for Adobe Connect Downloader & Converter v2."""

from __future__ import annotations

import atexit
import os
import site
import sys

_FALLBACK_STREAMS: list[object] = []


def _close_fallback_streams() -> None:
    while _FALLBACK_STREAMS:
        stream = _FALLBACK_STREAMS.pop()
        try:
            stream.close()  # type: ignore[attr-defined]
        except Exception:
            pass


atexit.register(_close_fallback_streams)


def bootstrap_local_venv() -> bool:
    """
    Automatically attach `<repo_root>/.venv` site-packages when `python3 main.py` is run
    with system Python without activating `.venv` first (so `sv_ttk`, `tkinterdnd2`,
    `pypdfium2`, and `Pillow` remain available out of the box).
    """
    if getattr(sys, "frozen", False) or sys.prefix != sys.base_prefix:
        return False

    repo_root = os.path.dirname(os.path.abspath(__file__))
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    added = False

    for venv_name in (".venv", "venv"):
        venv_dir = os.path.join(repo_root, venv_name)
        if not os.path.isdir(venv_dir):
            continue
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
                added = True
        if added:
            return True
    return False


def _maybe_reexec_venv_interpreter() -> None:
    """If `.venv` uses a different Python minor ABI than system Python, re-exec into `.venv`."""
    if (
        getattr(sys, "frozen", False)
        or sys.prefix != sys.base_prefix
        or os.environ.get("_AC_VENV_BOOTSTRAPPED") == "1"
    ):
        return

    repo_root = os.path.dirname(os.path.abspath(__file__))
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    for venv_name in (".venv", "venv"):
        venv_dir = os.path.join(repo_root, venv_name)
        if not os.path.isdir(venv_dir):
            continue
        same_minor_sp = (
            os.path.join(venv_dir, "Lib", "site-packages")
            if os.name == "nt"
            else os.path.join(venv_dir, "lib", ver, "site-packages")
        )
        if os.path.isdir(same_minor_sp):
            return  # Handled in-process by bootstrap_local_venv()
        venv_py = (
            os.path.join(venv_dir, "Scripts", "python.exe")
            if os.name == "nt"
            else os.path.join(venv_dir, "bin", "python")
        )
        if os.path.isfile(venv_py):
            os.environ["_AC_VENV_BOOTSTRAPPED"] = "1"
            try:
                os.execv(venv_py, [venv_py, *sys.argv])
            except OSError:
                return


def _ensure_std_streams(want_console: bool = False) -> None:
    """
    Guard against `sys.stdout`/`sys.stderr` being `None` in PyInstaller `--windowed` builds on Windows.
    When CLI arguments are passed in a parent terminal (`cmd.exe` / PowerShell), attach to the parent
    console first so `--help`, `--version`, and progress logs print normally instead of vanishing.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return

    if want_console and os.name == "nt" and getattr(sys, "frozen", False):
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            # ATTACH_PARENT_PROCESS = -1 (also succeeds if a console is already attached)
            if kernel32.AttachConsole(-1) or kernel32.GetConsoleWindow():
                if sys.stdout is None:
                    con_out = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
                    _FALLBACK_STREAMS.append(con_out)
                    sys.stdout = con_out
                if sys.stderr is None:
                    con_err = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
                    _FALLBACK_STREAMS.append(con_err)
                    sys.stderr = con_err
        except Exception:
            pass

    if sys.stdout is None:
        null_out = open(os.devnull, "w", encoding="utf-8")
        _FALLBACK_STREAMS.append(null_out)
        sys.stdout = null_out
    if sys.stderr is None:
        null_err = open(os.devnull, "w", encoding="utf-8")
        _FALLBACK_STREAMS.append(null_err)
        sys.stderr = null_err


def main(argv: list[str] | None = None) -> int:
    bootstrap_local_venv()
    args = list(sys.argv[1:] if argv is None else argv)
    is_cli = ("--cli" in args) or (bool(args) and "--gui" not in args)
    _ensure_std_streams(want_console=is_cli)

    if "--cli" in args:
        args.remove("--cli")
        from ac_converter.cli import run_cli
        return run_cli(args)

    if "--gui" in args or not args:
        from ac_converter.ui.app import launch_gui
        launch_gui()
        return 0

    from ac_converter.cli import run_cli
    return run_cli(args)


if __name__ == "__main__":
    _maybe_reexec_venv_interpreter()
    raise SystemExit(main())
