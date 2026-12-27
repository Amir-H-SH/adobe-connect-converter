"""Unified entry point for Adobe Connect Downloader & Converter v2."""

from __future__ import annotations

import os
import sys


def _ensure_std_streams() -> None:
    """Guard against sys.stdout/sys.stderr being None in PyInstaller --windowed builds on Windows."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _ensure_std_streams()
    args = list(sys.argv[1:] if argv is None else argv)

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
    raise SystemExit(main())
