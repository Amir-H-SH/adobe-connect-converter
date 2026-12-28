"""Command-line interface for Adobe Connect Downloader & Converter v2."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading

from . import __version__
from .engine import ConversionEngine, get_default_output_dir
from .models import JobConfig

QUALITY_PRESETS: dict[str, tuple[int, int]] = {
    "720p": (1280, 720),
    "1080p": (1920, 1080),
}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ac-converter",
        description=(
            "Download and convert Adobe Connect recorded classes (versions 9 - 11.2+) "
            "with synchronized PDF/PowerPoint slides and screenshare."
        ),
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="Adobe Connect URL, local .zip archive, or downloaded work directory (e.g. ./debug_v2)",
    )
    parser.add_argument(
        "-b",
        "--batch",
        metavar="FILE",
        help="Text file containing one URL or local path per line (lines starting with # are ignored)",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output directory for rendered MP4/MP3 files (default: Desktop/Adobe Connect Downloads)",
    )
    parser.add_argument(
        "-n",
        "--name",
        default="",
        help="Custom output filename (without extension; applies to single target)",
    )
    parser.add_argument(
        "-f",
        "--format",
        choices=("mp4", "mp3"),
        default="mp4",
        help="Output format: mp4 (video + audio) or mp3 (audio only) (default: mp4)",
    )
    parser.add_argument(
        "-q",
        "--quality",
        choices=("720p", "1080p"),
        default="720p",
        help="Output video resolution preset for MP4 (default: 720p)",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=6,
        help="Output video frame rate (default: 6)",
    )
    parser.add_argument(
        "-m",
        "--mode",
        choices=("auto", "rtmps", "zip"),
        default="auto",
        help="Download mode for URLs: auto (RTMPS -> ZIP fallback), rtmps, or zip (default: auto)",
    )
    parser.add_argument(
        "--no-export-slides",
        action="store_true",
        help="Do not copy original PDF/PPTX presentation files into <name>/",
    )
    parser.add_argument(
        "--keep-zip",
        action="store_true",
        help="Keep downloaded .zip archive after conversion",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing output MP4/MP3 files",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _load_batch_targets(batch_file: str) -> list[str]:
    targets: list[str] = []
    with open(batch_file, "r", encoding="utf-8") as bf:
        for raw_line in bf:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            targets.append(line)
    return targets


def run_cli(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    targets: list[str] = []
    if args.batch:
        if not os.path.isfile(args.batch):
            print(f"[!] Batch file not found: {args.batch}", file=sys.stderr)
            return 2
        targets.extend(_load_batch_targets(args.batch))
    if args.target:
        targets.append(args.target)

    if not targets:
        parser.print_help()
        return 1

    width, height = QUALITY_PRESETS[args.quality]
    out_dir = os.path.abspath(args.output or get_default_output_dir())
    os.makedirs(out_dir, exist_ok=True)

    cancel_event = threading.Event()
    last_status = {"text": ""}

    def _on_status(text: str, _pct: float | None) -> None:
        if text != last_status["text"]:
            last_status["text"] = text
            sys.stdout.write(f"\r    {text:<72}")
            sys.stdout.flush()

    def _on_log(msg: str) -> None:
        if last_status["text"]:
            sys.stdout.write("\r" + " " * 78 + "\r")
            last_status["text"] = ""
        print(msg, flush=True)

    engine = ConversionEngine(log_fn=_on_log, status_fn=_on_status, cancel_event=cancel_event)

    def _handle_sigint(_signum, _frame) -> None:
        _on_log("\n[!] Ctrl+C received — cancelling active operation...")
        engine.cancel()

    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _handle_sigint)

    ok_count = 0
    skip_count = 0
    fail_count = 0

    try:
        total = len(targets)
        for idx, item in enumerate(targets, 1):
            if cancel_event.is_set():
                break

            _on_log("=" * 64)
            _on_log(f"[{idx}/{total}] Target: {item}")

            custom_name = args.name if (total == 1 and args.name) else ""
            cfg = JobConfig(
                output_dir=out_dir,
                output_name=custom_name,
                output_format=args.format,
                width=width,
                height=height,
                fps=max(1, int(args.fps)),
                download_mode=args.mode,
                delete_zip=not args.keep_zip,
                export_slides=not args.no_export_slides,
                overwrite=args.overwrite,
            )

            if os.path.isdir(item):
                default_stem = os.path.basename(os.path.abspath(item)) or "session"
                res = engine.process_work_dir(
                    item, cfg, default_stem=default_stem, preserve_source_dir=True
                )
            elif os.path.isfile(item) and item.lower().endswith(".zip"):
                res = engine.process_local_zip(item, cfg)
            else:
                res = engine.process_url(item, cfg)

            if res.status == "ok":
                ok_count += 1
            elif res.status == "skipped":
                skip_count += 1
            elif res.status == "cancelled":
                break
            else:
                fail_count += 1
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        if last_status["text"]:
            sys.stdout.write("\n")
            sys.stdout.flush()

    _on_log("=" * 64)
    if cancel_event.is_set():
        _on_log("[-] Cancelled by user.")
        return 130

    _on_log(f"[+] Summary: {ok_count} succeeded | {skip_count} skipped | {fail_count} failed")
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run_cli())
