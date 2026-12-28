"""FFmpeg media prober and video/audio composer (slides + screenshare + multi-part audio)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from typing import Callable

from .models import SessionTimeline, TimelineClip

AUDIO_SAMPLE_RATE = 44100
_FFMPEG_MAJOR_CACHE: dict[str, int] = {}


def get_resource_path(filename: str) -> str | None:
    """Locate a bundled resource (PyInstaller _MEIPASS) or file next to the executable/package."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        bundled = os.path.join(sys._MEIPASS, filename)  # type: ignore[attr-defined]
        if os.path.exists(bundled):
            return bundled

    base_dirs = [
        os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)),
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        os.getcwd(),
    ]
    for d in base_dirs:
        candidate = os.path.join(d, filename)
        if os.path.exists(candidate):
            return candidate
        asset_candidate = os.path.join(d, "assets", filename)
        if os.path.exists(asset_candidate):
            return asset_candidate

    return None


def get_ffmpeg_path() -> str:
    """Locate ffmpeg in PyInstaller bundle, project directory, or system PATH."""
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    found = get_resource_path(exe_name)
    return found if found else "ffmpeg"


def get_subprocess_kwargs() -> dict:
    """Prevent console window popups when invoking FFmpeg on Windows."""
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def format_sec(sec: float) -> str:
    """Format seconds as HH:MM:SS."""
    total = max(0, int(sec))
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def _get_ffmpeg_major_version(ffmpeg_bin: str) -> int:
    """Return cached FFmpeg major version (e.g. 6, 7, 8), or 0 if unknown."""
    if ffmpeg_bin in _FFMPEG_MAJOR_CACHE:
        return _FFMPEG_MAJOR_CACHE[ffmpeg_bin]
    major = 0
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=5,
            **get_subprocess_kwargs(),
        )
        m = re.search(r"ffmpeg version\s+(?:n|N-)?(\d+)\.", (res.stdout or "") + (res.stderr or ""))
        if m:
            major = int(m.group(1))
    except Exception:
        major = 0
    _FFMPEG_MAJOR_CACHE[ffmpeg_bin] = major
    return major


def _pack_audio_tracks(
    audio_clips: list[TimelineClip],
    max_end_sec: float,
) -> list[list[tuple[int, TimelineClip, float, float]]]:
    """
    Pack positioned audio clips into the minimum number of non-overlapping sequential
    tracks using greedy interval scheduling. Avoids multi-gigabyte `adelay` RAM buffers
    when a lecture contains dozens of sequential `cameraVoip` clips.
    """
    positioned: list[tuple[int, TimelineClip, float, float]] = []
    for orig_idx, clip in enumerate(audio_clips):
        start_s = max(0.0, clip.start_ms / 1000.0)
        if start_s >= max_end_sec:
            continue
        if clip.end_ms is not None and clip.end_ms > clip.start_ms:
            raw_end_s = clip.end_ms / 1000.0
        elif clip.duration_s > 0:
            raw_end_s = start_s + clip.duration_s
        else:
            raw_end_s = max_end_sec
        end_s = min(max_end_sec, max(start_s + 0.02, raw_end_s))
        positioned.append((orig_idx, clip, start_s, end_s))

    positioned.sort(key=lambda item: (item[2], item[3], item[0]))

    tracks: list[list[tuple[int, TimelineClip, float, float]]] = []
    track_ends: list[float] = []
    for entry in positioned:
        _orig_idx, _clip, start_s, end_s = entry
        placed = False
        for t_idx, cur_end in enumerate(track_ends):
            if cur_end <= start_s + 1e-4:
                tracks[t_idx].append(entry)
                track_ends[t_idx] = end_s
                placed = True
                break
        if not placed:
            tracks.append([entry])
            track_ends.append(end_s)
    return tracks


def probe_media(filepath: str, ffmpeg_path: str | None = None) -> tuple[bool, bool, float]:
    """
    Inspect a media file using FFmpeg.

    Returns:
        (has_audio, has_video, duration_seconds)
    """
    cmd = [ffmpeg_path or get_ffmpeg_path(), "-i", filepath]
    res = subprocess.run(
        cmd,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
        **get_subprocess_kwargs(),
    )
    err = res.stderr or ""

    has_audio = bool(re.search(r"Stream #\d+:\d+.*Audio:", err))
    has_video = bool(re.search(r"Stream #\d+:\d+.*Video:", err))

    duration = 0.0
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", err)
    if match:
        duration = (
            int(match.group(1)) * 3600
            + int(match.group(2)) * 60
            + float(match.group(3))
        )

    return has_audio, has_video, duration


def build_ffmpeg_command(
    timeline: SessionTimeline,
    output_filepath: str,
    work_dir: str,
    output_format: str = "mp4",
    width: int = 1280,
    height: int = 720,
    fps: int = 6,
    slides_concat_path: str | None = None,
    ffmpeg_path: str | None = None,
) -> tuple[list[str], str, float]:
    """
    Construct the FFmpeg command and filter_complex graph for MP4 or MP3 output.

    Video layering order (MP4):
      1. Solid black canvas `[bg_black]` of exact duration `max_end_sec` at `width x height @ fps`.
      2. If `slides_concat_path` exists: concat slide stream overlaid onto `[bg_black]` with `eof_action=repeat` -> `[bg0]`.
      3. Each screenshare clip overlaid onto `[bg{i-1}]` with `enable='between(t,start,end)'` and `eof_action=pass`.

    Audio mixing:
      - Silent base `anullsrc` of duration `max_end_sec` mixed with every `cameraVoip` clip delayed via `adelay`.

    Returns:
        (cmd_list, filter_complex_str, max_end_sec)
    """
    fmt = output_format.lower().strip()
    if fmt not in ("mp4", "mp3"):
        raise ValueError(f"Unsupported output format: {output_format!r}")

    max_end_sec = max(0.5, timeline.total_duration_ms / 1000.0)
    for clip in timeline.audio_clips + timeline.video_clips:
        start_s = clip.start_ms / 1000.0
        end_s = (clip.end_ms / 1000.0) if clip.end_ms is not None else (start_s + clip.duration_s)
        max_end_sec = max(max_end_sec, end_s, start_s + clip.duration_s)

    if fmt == "mp3" and not timeline.audio_clips:
        raise ValueError("Cannot export MP3: no valid audio streams found in this session.")

    if fmt == "mp4" and not timeline.audio_clips and not timeline.video_clips and not slides_concat_path:
        raise ValueError("Nothing to render: no valid audio, video, or slide streams found.")

    inputs: list[str] = []
    filter_chains: list[str] = []
    next_in_idx = 0

    # --- Low-RAM Audio graph (track-packed sequential concat + optional concurrent amix) ---
    audio_tracks = _pack_audio_tracks(timeline.audio_clips, max_end_sec)
    if not audio_tracks:
        filter_chains.append(
            f"anullsrc=r={AUDIO_SAMPLE_RATE}:cl=mono:d={max_end_sec:.3f},"
            f"aformat=sample_fmts=fltp:sample_rates={AUDIO_SAMPLE_RATE}:channel_layouts=mono[out_a]"
        )
    else:
        for t_idx, track in enumerate(audio_tracks):
            cursor = 0.0
            seg_labels: list[str] = []
            for c_pos, (_orig_idx, clip, start_s, end_s) in enumerate(track):
                inputs.extend(["-i", clip.filepath])
                in_i = next_in_idx
                next_in_idx += 1

                eff_start = max(cursor, start_s)
                gap = eff_start - cursor
                if gap >= 0.005:
                    gap_lbl = f"[agap_{t_idx}_{c_pos}]"
                    filter_chains.append(
                        f"anullsrc=r={AUDIO_SAMPLE_RATE}:cl=mono:d={gap:.3f},"
                        f"aformat=sample_fmts=fltp:sample_rates={AUDIO_SAMPLE_RATE}:channel_layouts=mono{gap_lbl}"
                    )
                    seg_labels.append(gap_lbl)

                slot_dur = max(0.02, end_s - eff_start)
                clip_lbl = f"[aclip_{t_idx}_{c_pos}]"
                filter_chains.append(
                    f"[{in_i}:a]aformat=sample_fmts=fltp:sample_rates={AUDIO_SAMPLE_RATE}:channel_layouts=mono,"
                    f"asetpts=PTS-STARTPTS,apad=whole_dur={slot_dur:.3f},"
                    f"atrim=duration={slot_dur:.3f},asetpts=PTS-STARTPTS{clip_lbl}"
                )
                seg_labels.append(clip_lbl)
                cursor = eff_start + slot_dur

            if t_idx == 0 and (max_end_sec - cursor) >= 0.005:
                tail_dur = max_end_sec - cursor
                tail_lbl = f"[atail_{t_idx}]"
                filter_chains.append(
                    f"anullsrc=r={AUDIO_SAMPLE_RATE}:cl=mono:d={tail_dur:.3f},"
                    f"aformat=sample_fmts=fltp:sample_rates={AUDIO_SAMPLE_RATE}:channel_layouts=mono{tail_lbl}"
                )
                seg_labels.append(tail_lbl)

            out_trk_lbl = "[out_a]" if len(audio_tracks) == 1 else f"[atrk_{t_idx}]"
            if len(seg_labels) == 1:
                filter_chains.append(f"{seg_labels[0]}acopy{out_trk_lbl}")
            else:
                filter_chains.append(
                    f"{''.join(seg_labels)}concat=n={len(seg_labels)}:v=0:a=1{out_trk_lbl}"
                )

        if len(audio_tracks) > 1:
            trk_inputs = "".join(f"[atrk_{i}]" for i in range(len(audio_tracks)))
            filter_chains.append(
                f"{trk_inputs}amix=inputs={len(audio_tracks)}:"
                f"duration=first:dropout_transition=0:normalize=0[out_a]"
            )

    # --- Video graph (MP4 only) ---
    final_video_label = ""
    if fmt == "mp4":
        has_slides = bool(slides_concat_path and os.path.exists(slides_concat_path))
        if has_slides:
            assert slides_concat_path is not None
            inputs.extend(["-f", "concat", "-safe", "0", "-i", slides_concat_path])
            slide_in_idx = next_in_idx
            next_in_idx += 1

            filter_chains.append(
                f"color=c=black:s={width}x{height}:r={fps}:d={max_end_sec:.2f}[bg_black]"
            )
            filter_chains.append(
                f"[{slide_in_idx}:v]fps={fps},"
                f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p,"
                f"setpts=PTS-STARTPTS,trim=duration={max_end_sec:.2f}[slides_v]"
            )
            filter_chains.append(
                "[bg_black][slides_v]overlay=eof_action=repeat:shortest=0[bg0]"
            )
        else:
            filter_chains.append(
                f"color=c=black:s={width}x{height}:r={fps}:d={max_end_sec:.2f}[bg0]"
            )

        for v_idx, vclip in enumerate(timeline.video_clips, start=1):
            inputs.extend(["-i", vclip.filepath])
            in_i = next_in_idx
            next_in_idx += 1

            start_s = max(0.0, vclip.start_ms / 1000.0)
            end_s = (
                vclip.end_ms / 1000.0
                if vclip.end_ms is not None
                else (start_s + vclip.duration_s if vclip.duration_s > 0 else 0.0)
            )

            filter_chains.append(
                f"[{in_i}:v]setpts=PTS-STARTPTS,fps={fps},"
                f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p,"
                f"setpts=PTS+{start_s:.2f}/TB[v{v_idx}]"
            )

            if end_s > start_s:
                enable_expr = f"between(t,{start_s:.2f},{end_s:.2f})"
            else:
                enable_expr = f"gte(t,{start_s:.2f})"

            filter_chains.append(
                f"[bg{v_idx - 1}][v{v_idx}]overlay=eof_action=pass:"
                f"enable='{enable_expr}'[bg{v_idx}]"
            )

        final_video_label = f"[bg{len(timeline.video_clips)}]"

    resolved_ffmpeg = ffmpeg_path or get_ffmpeg_path()
    filter_complex = ";".join(filter_chains)
    filter_script_path = os.path.join(work_dir, "filter_complex.txt")
    with open(filter_script_path, "w", encoding="utf-8") as f:
        f.write(filter_complex)

    use_script = len(filter_complex) >= 8000 or len(inputs) >= 60
    if not use_script:
        filter_args = ["-filter_complex", filter_complex]
    elif _get_ffmpeg_major_version(resolved_ffmpeg) >= 7:
        filter_args = ["-/filter_complex", filter_script_path]
    else:
        filter_args = ["-filter_complex_script", filter_script_path]

    base_cmd = [
        resolved_ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostats",
        "-progress",
        "pipe:1",
        *inputs,
        *filter_args,
    ]

    if fmt == "mp3":
        cmd = [
            *base_cmd,
            "-map",
            "[out_a]",
            "-vn",
            "-c:a",
            "libmp3lame",
            "-ac",
            "1",
            "-ar",
            str(AUDIO_SAMPLE_RATE),
            "-b:a",
            "128k",
            "-t",
            f"{max_end_sec:.2f}",
            output_filepath,
        ]
    else:
        cmd = [
            *base_cmd,
            "-map",
            final_video_label,
            "-map",
            "[out_a]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-tune",
            "stillimage",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-threads",
            "0",
            "-c:a",
            "aac",
            "-ac",
            "1",
            "-ar",
            str(AUDIO_SAMPLE_RATE),
            "-b:a",
            "96k",
            "-t",
            f"{max_end_sec:.2f}",
            "-shortest",
            output_filepath,
        ]

    return cmd, filter_complex, max_end_sec


def render_session(
    timeline: SessionTimeline,
    output_filepath: str,
    work_dir: str,
    output_format: str = "mp4",
    width: int = 1280,
    height: int = 720,
    fps: int = 6,
    slides_concat_path: str | None = None,
    log_fn: Callable[[str], None] = print,
    progress_fn: Callable[[float, float, float], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_proc_change: Callable[[subprocess.Popen | None], None] | None = None,
    ffmpeg_path: str | None = None,
) -> bool:
    """Execute FFmpeg to render the session timeline to MP4 or MP3."""
    if cancel_event and cancel_event.is_set():
        return False

    cmd, _fc, max_end_sec = build_ffmpeg_command(
        timeline=timeline,
        output_filepath=output_filepath,
        work_dir=work_dir,
        output_format=output_format,
        width=width,
        height=height,
        fps=fps,
        slides_concat_path=slides_concat_path,
        ffmpeg_path=ffmpeg_path,
    )

    log_fn(
        f"[*] Total session duration: {format_sec(max_end_sec)} ({int(max_end_sec)}s) | "
        f"Audio parts: {len(timeline.audio_clips)} | "
        f"Screenshare parts: {len(timeline.video_clips)} | "
        f"Slide segments: {len(timeline.slide_segments)}"
    )
    if (
        output_format.lower() == "mp4"
        and not timeline.video_clips
        and not slides_concat_path
    ):
        log_fn(
            "[-] Notice: No slides or screenshare found in this recording; "
            "rendering audio over a dark background."
        )

    log_fn(f"[*] Rendering {output_format.upper()} with FFmpeg...")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="ignore",
            bufsize=1,
            **get_subprocess_kwargs(),
        )
    except FileNotFoundError:
        log_fn("[!] Error: FFmpeg executable not found. Install FFmpeg or place ffmpeg.exe next to the app.")
        return False

    if on_proc_change:
        on_proc_change(proc)

    error_lines: list[str] = []
    success = False
    try:
        if proc.stdout:
            for raw_line in proc.stdout:
                if cancel_event and cancel_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("out_time_us="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit() and max_end_sec > 0 and progress_fn:
                        cur_sec = int(val) / 1_000_000.0
                        pct = min(99.5, (cur_sec / max_end_sec) * 100.0)
                        progress_fn(cur_sec, max_end_sec, pct)
                elif line == "progress=end" and progress_fn:
                    progress_fn(max_end_sec, max_end_sec, 100.0)
                elif "=" not in line:
                    error_lines.append(line)

        if cancel_event and cancel_event.is_set() and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            return False

        retcode = proc.wait()
        if cancel_event and cancel_event.is_set():
            return False

        if retcode != 0:
            if error_lines:
                log_fn(f"[!] FFmpeg error: {' | '.join(error_lines[:4])[:350]}")
            return False

        success = os.path.exists(output_filepath) and os.path.getsize(output_filepath) > 0
        return success
    finally:
        if proc.stdout:
            try:
                proc.stdout.close()
            except Exception:
                pass
        if on_proc_change:
            on_proc_change(None)
        if not success and os.path.exists(output_filepath):
            try:
                os.remove(output_filepath)
            except OSError:
                pass
