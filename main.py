"""Unified entry point for Adobe Connect Downloader & Converter v2."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if "--cli" in args:
        args.remove("--cli")
        from ac_converter.cli import run_cli
        return run_cli(args)

    # Attempt to launch desktop GUI (implemented in Phase 5); fallback to CLI if args provided
    try:
        from ac_converter.ui.app import launch_gui
        launch_gui()
        return 0
    except ImportError:
        from ac_converter.cli import run_cli
        return run_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())
