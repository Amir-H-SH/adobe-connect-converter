"""Build a standalone Windows/Linux executable using PyInstaller."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys


def find_default_icon(repo_root: str) -> str | None:
    """
    Auto-detect an application icon inside `assets/` (or `repo_root` as fallback).
    Prefers `app.ico` / `icon.ico`, otherwise returns the first `.ico` found alphabetically.
    """
    assets_dir = os.path.join(repo_root, "assets")
    search_dirs = [assets_dir, repo_root]

    preferred_names = ("app.ico", "icon.ico", "logo.ico")
    for directory in search_dirs:
        if not os.path.isdir(directory):
            continue
        for pref in preferred_names:
            cand = os.path.join(directory, pref)
            if os.path.isfile(cand):
                return cand

    if os.path.isdir(assets_dir):
        ico_files = sorted(
            fn for fn in os.listdir(assets_dir) if fn.lower().endswith(".ico")
        )
        if ico_files:
            return os.path.join(assets_dir, ico_files[0])

    return None


def build_pyinstaller_command(
    name: str = "AdobeConnectConverter",
    onefile: bool = True,
    console: bool = False,
    ffmpeg_path: str | None = None,
    icon_path: str | None = None,
    assets_dir: str | None = None,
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

    bundled_icons: set[str] = set()
    if icon_path and os.path.isfile(icon_path):
        abs_ico = os.path.abspath(icon_path)
        cmd.extend(["--icon", abs_ico])
        cmd.extend(["--add-data", f"{abs_ico}{sep}assets"])
        bundled_icons.add(abs_ico)

    if assets_dir and os.path.isdir(assets_dir):
        for fn in sorted(os.listdir(assets_dir)):
            if fn.lower().endswith((".ico", ".png")):
                abs_asset = os.path.abspath(os.path.join(assets_dir, fn))
                if os.path.isfile(abs_asset) and abs_asset not in bundled_icons:
                    cmd.extend(["--add-data", f"{abs_asset}{sep}assets"])
                    bundled_icons.add(abs_asset)

    cmd.append("main.py")
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Package Adobe Connect Converter v2 with PyInstaller.")
    parser.add_argument("--name", default="AdobeConnectConverter", help="Executable name")
    parser.add_argument("--onedir", action="store_true", help="Build directory bundle instead of single file")
    parser.add_argument("--console", action="store_true", help="Keep console window open for debugging")
    parser.add_argument("--ffmpeg", default=None, help="Optional path to ffmpeg / ffmpeg.exe to bundle")
    parser.add_argument(
        "--icon",
        default=None,
        help="Optional path to .ico / .icns icon file (auto-detected from assets/*.ico if omitted)",
    )
    args = parser.parse_args(argv)

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assets_dir = os.path.join(repo_root, "assets")
    resolved_icon = args.icon if args.icon else find_default_icon(repo_root)
    if resolved_icon:
        print(f"[*] Using application icon: {resolved_icon}")
    else:
        print("[-] No .ico icon found in assets/; building with default icon.")

    cmd = build_pyinstaller_command(
        name=args.name,
        onefile=not args.onedir,
        console=args.console,
        ffmpeg_path=args.ffmpeg,
        icon_path=resolved_icon,
        assets_dir=assets_dir if os.path.isdir(assets_dir) else None,
    )
    print("[*] Running:", " ".join(cmd))
    res = subprocess.run(cmd, cwd=repo_root)
    return res.returncode


if __name__ == "__main__":
    raise SystemExit(main())
