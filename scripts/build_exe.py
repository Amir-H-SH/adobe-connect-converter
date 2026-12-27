"""Build a standalone Windows/Linux executable using PyInstaller."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys


def build_pyinstaller_command(
    name: str = "AdobeConnectConverter",
    onefile: bool = True,
    console: bool = False,
    ffmpeg_path: str | None = None,
    icon_path: str | None = None,
) -> list[str]:
    """Assemble the PyInstaller command with required hidden imports and package assets."""
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        name,
        "--onefile" if onefile else "--onedir",
        "--console" if console else "--windowed",
        "--collect-all",
        "pypdfium2",
        "--collect-all",
        "sv_ttk",
        "--collect-all",
        "tkinterdnd2",
        "--hidden-import",
        "PIL._tkinter_finder",
    ]

    sep = ";" if os.name == "nt" else ":"
    if ffmpeg_path:
        cmd.extend(["--add-binary", f"{os.path.abspath(ffmpeg_path)}{sep}."])
    if icon_path and os.path.exists(icon_path):
        cmd.extend(["--icon", os.path.abspath(icon_path)])

    cmd.append("main.py")
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Package Adobe Connect Converter v2 with PyInstaller.")
    parser.add_argument("--name", default="AdobeConnectConverter", help="Executable name")
    parser.add_argument("--onedir", action="store_true", help="Build directory bundle instead of single file")
    parser.add_argument("--console", action="store_true", help="Keep console window open for debugging")
    parser.add_argument("--ffmpeg", default=None, help="Optional path to ffmpeg / ffmpeg.exe to bundle")
    parser.add_argument("--icon", default=None, help="Optional path to .ico / .icns icon file")
    args = parser.parse_args(argv)

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cmd = build_pyinstaller_command(
        name=args.name,
        onefile=not args.onedir,
        console=args.console,
        ffmpeg_path=args.ffmpeg,
        icon_path=args.icon,
    )
    print("[*] Running:", " ".join(cmd))
    res = subprocess.run(cmd, cwd=repo_root)
    return res.returncode


if __name__ == "__main__":
    raise SystemExit(main())
