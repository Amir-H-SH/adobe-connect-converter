"""High-level conversion pipeline orchestrating download, slide rendering, and FFmpeg composition."""

from __future__ import annotations

from dataclasses import replace
import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import threading
import zipfile
from typing import Callable

from .asset_fetcher import AssetFetchCancelledError, fetch_session_assets
from .composer import format_sec, probe_media, render_session
from .downloader_rtmp import (
    RTMPAuthError,
    RTMPCancelledError,
    RTMPError,
    download_recording_via_rtmps,
)
from .downloader_zip import (
    DownloadAccessError,
    DownloadCancelledError,
    download_zip_archive,
)
from .models import JobConfig, JobResult, SessionMeta
from .slide_renderer import SlideRenderCancelledError, render_slide_timeline
from .timeline import build_session_timeline
from .url_parser import (
    MetadataError,
    extract_recording_path,
    fetch_page_title,
    normalize_url,
    prepare_zip_download_request,
    sanitize_filename,
)



DEFAULT_OUTPUT_FOLDER_NAME = "Adobe Connect Downloads"


def get_desktop_dir() -> str:
    """Locate the user's Desktop directory across Ubuntu/Linux, Windows (including OneDrive), and macOS."""
    home = os.path.expanduser("~")

    if os.name == "nt":
        for cand in (
            os.path.join(home, "Desktop"),
            os.path.join(home, "OneDrive", "Desktop"),
        ):
            if os.path.isdir(cand):
                return cand
        return os.path.join(home, "Desktop")

    if sys.platform.startswith("linux"):
        # Respect XDG user-dirs.dirs on Ubuntu/Linux if configured
        user_dirs_cfg = os.path.join(home, ".config", "user-dirs.dirs")
        if os.path.isfile(user_dirs_cfg):
            try:
                with open(user_dirs_cfg, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("XDG_DESKTOP_DIR="):
                            raw_val = line.split("=", 1)[1].strip().strip('"').strip("'")
                            resolved = raw_val.replace("$HOME", home)
                            if resolved:
                                return os.path.abspath(resolved)
            except OSError:
                pass

    return os.path.join(home, "Desktop")


def get_default_output_dir(folder_name: str = DEFAULT_OUTPUT_FOLDER_NAME) -> str:
    """Return the default output directory on the user's Desktop."""
    return os.path.join(get_desktop_dir(), folder_name)


def find_meeting_work_dir(extracted_root: str) -> str | None:
    """Locate the folder inside an extracted archive containing manifest.json or mainstream.xml."""
    for root, _dirs, files in os.walk(extracted_root):
        if "manifest.json" in files or "mainstream.xml" in files or "mainstream.json" in files:
            return root
    return None


def safe_extract_zip(zf: zipfile.ZipFile, dest_dir: str) -> None:
    """Extract a ZIP archive while blocking Zip Slip (`..` or absolute/drive-prefixed member paths)."""
    base_real = os.path.realpath(dest_dir)
    for member in zf.infolist():
        norm_name = member.filename.replace("\\", "/")
        if os.path.isabs(norm_name) or re.match(r"^[A-Za-z]:", norm_name):
            raise zipfile.BadZipFile(f"Unsafe absolute path in ZIP archive: {member.filename!r}")
        target_real = os.path.realpath(os.path.join(base_real, norm_name))
        if target_real != base_real and not target_real.startswith(base_real + os.sep):
            raise zipfile.BadZipFile(f"Unsafe path traversal in ZIP archive: {member.filename!r}")
        zf.extract(member, base_real)


_IGNORED_URL_SEGMENTS = {
    "output",
    "meeting.zip",
    "index.htm",
    "index.html",
    "meeting.htm",
    "meeting.html",
    "system",
    "get-player",
    "common",
    "meetinghtml",
    "meetingas3",
    "shell",
    "shell.swf",
}


def derive_name_from_url(raw_url: str, fallback: str = "adobe_connect_session") -> str:
    """Extract a clean default filename from an Adobe Connect URL path (e.g. pqlz7mmoj417)."""
    rec_path = extract_recording_path(raw_url)
    parts = [
        p
        for p in rec_path.split("/")
        if p
        and p.lower() not in _IGNORED_URL_SEGMENTS
        and not re.match(r"^_a\d+$", p.lower())
    ]
    if parts:
        return sanitize_filename(parts[-1])
    return sanitize_filename(fallback)


class ConversionEngine:
    """Orchestrates downloading, slide reconstruction, and FFmpeg rendering with instant cancellation."""

    def __init__(
        self,
        log_fn: Callable[[str], None] = print,
        status_fn: Callable[[str, float | None], None] | None = None,
        cancel_event: threading.Event | None = None,
    ):
        self.log = log_fn
        self.status_fn = status_fn
        self.cancel_event = cancel_event or threading.Event()
        self._proc_lock = threading.Lock()
        self._current_proc: subprocess.Popen | None = None
        # Maps (abs_output_dir, stem_lower) -> normalized_url for auto-named URL jobs in this batch
        self._auto_url_stems: dict[tuple[str, str], str] = {}

    def _set_status(self, text: str, pct: float | None = None) -> None:
        if self.status_fn:
            self.status_fn(text, pct)

    def _set_current_proc(self, proc: subprocess.Popen | None) -> None:
        with self._proc_lock:
            self._current_proc = proc

    def cancel(self) -> None:
        """Signal cancellation and immediately terminate any running FFmpeg process."""
        self.cancel_event.set()
        with self._proc_lock:
            proc = self._current_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _resolve_output_stem(self, config: JobConfig, default_stem: str) -> tuple[str, str]:
        os.makedirs(config.output_dir, exist_ok=True)
        ext = config.output_format.lower().strip()
        if ext not in ("mp4", "mp3"):
            ext = "mp4"
        stem = sanitize_filename(config.output_name or default_stem)
        if stem.lower().endswith(f".{ext}"):
            stem = stem[: -(len(ext) + 1)]
        return stem, ext

    def _find_existing_output(self, output_dir: str, stem: str, ext: str) -> str | None:
        """Check whether either `<output_dir>/<stem>.<ext>` or `<output_dir>/<stem>/<stem>.<ext>` already exists."""
        single_path = os.path.join(output_dir, f"{stem}.{ext}")
        if os.path.exists(single_path):
            return single_path
        bundled_path = os.path.join(output_dir, stem, f"{stem}.{ext}")
        if os.path.exists(bundled_path):
            return bundled_path
        return None

    def process_work_dir(
        self,
        work_dir: str,
        config: JobConfig,
        meta: SessionMeta | None = None,
        default_stem: str = "session",
        *,
        preserve_source_dir: bool = False,
    ) -> JobResult:
        """
        Convert an already-downloaded/extracted meeting directory into MP4 or MP3.

        When `preserve_source_dir=True` (user-supplied local folder), all intermediate files
        (downloaded slide assets, rendered PNGs, concat manifests, filter scripts) are written
        to an isolated OS temporary directory so `work_dir` remains untouched.

        Output placement:
          - If only the video/audio file is produced -> `<output_dir>/<stem>.<ext>`.
          - If presentation files (PDF/PPTX) are also exported -> creates `<output_dir>/<stem>/`
            and saves both `<stem>.<ext>` and all presentation files inside that folder.
        """
        stem, fmt = self._resolve_output_stem(config, default_stem)

        existing = self._find_existing_output(config.output_dir, stem, fmt)
        if existing and not config.overwrite:
            self.log(f"[!] Output for '{stem}.{fmt}' already exists. Skipped.")
            return JobResult(status="skipped", output_path=existing, message="Already exists")

        if self.cancel_event.is_set():
            return JobResult(status="cancelled", message="Cancelled by user")

        if meta is None:
            manifest_path = os.path.join(work_dir, "manifest.json")
            if os.path.exists(manifest_path):
                try:
                    with open(manifest_path, "r", encoding="utf-8") as mf:
                        mdata = json.load(mf)
                    if isinstance(mdata.get("meta"), dict):
                        meta = SessionMeta.from_dict(mdata["meta"])
                except Exception:
                    meta = None

        self._set_status(f"Analyzing timeline: {stem}", 5.0)
        timeline = build_session_timeline(work_dir, probe_fn=probe_media, log_fn=self.log)

        if self.cancel_event.is_set():
            return JobResult(status="cancelled", message="Cancelled by user")

        if fmt == "mp3" and not timeline.audio_clips:
            msg = "No valid audio streams found in this recording."
            self.log(f"[!] Error: {msg}")
            return JobResult(status="failed", message=msg)

        if fmt == "mp4" and not timeline.audio_clips and not timeline.video_clips and not timeline.slide_segments:
            msg = "No valid audio, video, or slide streams found in this recording."
            self.log(f"[!] Error: {msg}")
            return JobResult(status="failed", message=msg)

        owned_scratch_dir = tempfile.mkdtemp(prefix="ac_render_") if preserve_source_dir else None
        scratch_dir = owned_scratch_dir or work_dir
        stage_dir: str | None = None
        slides_concat_path: str | None = None
        staged_exports: list[str] = []

        try:
            # Fetch and render presentation slides (PDF / PowerPoint) for MP4 mode.
            # Stage exported original files inside scratch_dir first so failed/cancelled runs
            # never leave orphan folders in the user's output directory.
            if fmt == "mp4" and timeline.slide_segments and timeline.contents and meta is not None:
                needed_by_ct: dict[str, set[int]] = {}
                for seg in timeline.slide_segments:
                    if seg.ct_id:
                        needed_by_ct.setdefault(seg.ct_id, set()).add(seg.page_index)

                if needed_by_ct:
                    stage_dir = (
                        os.path.join(scratch_dir, "_staged_exports")
                        if config.export_slides
                        else None
                    )
                    if stage_dir and os.path.exists(stage_dir):
                        shutil.rmtree(stage_dir, ignore_errors=True)
                    source_assets_dir = os.path.join(work_dir, "assets")
                    try:
                        self._set_status(f"Downloading slides: {stem}", 15.0)
                        fetched = fetch_session_assets(
                            timeline.contents,
                            meta,
                            scratch_dir,
                            needed_pages_by_ct=needed_by_ct,
                            export_dir=stage_dir,
                            cancel_event=self.cancel_event,
                            log_fn=self.log,
                            cache_assets_dir=source_assets_dir if os.path.isdir(source_assets_dir) else None,
                        )
                        staged_exports = list(fetched.exported_files)

                        if fetched.pdf_paths or fetched.presenter_slides:
                            self._set_status(f"Rendering slides: {stem}", 30.0)

                            def _on_slide_prog(done_idx: int, total_segs: int) -> None:
                                if not self.cancel_event.is_set():
                                    pct = 30.0 + (done_idx / max(1, total_segs)) * 15.0
                                    self._set_status(
                                        f"Rendering slides ({done_idx}/{total_segs}): {stem}",
                                        pct,
                                    )

                            slides_concat_path = render_slide_timeline(
                                timeline.slide_segments,
                                fetched,
                                scratch_dir,
                                width=config.width,
                                height=config.height,
                                cancel_event=self.cancel_event,
                                log_fn=self.log,
                                progress_fn=_on_slide_prog,
                            )
                        else:
                            self.log("[-] No presentation assets could be downloaded; proceeding without slides.")
                    except (AssetFetchCancelledError, SlideRenderCancelledError):
                        return JobResult(status="cancelled", message="Cancelled by user")
                    except Exception as e:
                        self.log(f"[-] Slide preparation warning ({e}); proceeding without slides.")

            if self.cancel_event.is_set():
                return JobResult(status="cancelled", message="Cancelled by user")

            # Decide final placement: bundled folder `<output_dir>/<stem>/` if extra files exist,
            # otherwise single file `<output_dir>/<stem>.<ext>`.
            use_bundle_folder = bool(staged_exports)
            bundle_dir = os.path.join(config.output_dir, stem)
            created_bundle_dir = False

            if use_bundle_folder:
                created_bundle_dir = not os.path.exists(bundle_dir)
                os.makedirs(bundle_dir, exist_ok=True)
                output_path = os.path.join(bundle_dir, f"{stem}.{fmt}")
            else:
                output_path = os.path.join(config.output_dir, f"{stem}.{fmt}")

            def _on_ffmpeg_progress(cur_sec: float, total_sec: float, pct: float) -> None:
                if not self.cancel_event.is_set():
                    self._set_status(
                        f"Rendering {stem}: {pct:.0f}% ({format_sec(cur_sec)} / {format_sec(total_sec)})",
                        pct,
                    )

            self._set_status(f"Rendering {stem}: 0%", 0.0)
            try:
                ok = render_session(
                    timeline=timeline,
                    output_filepath=output_path,
                    work_dir=scratch_dir,
                    output_format=fmt,
                    width=config.width,
                    height=config.height,
                    fps=config.fps,
                    slides_concat_path=slides_concat_path,
                    log_fn=self.log,
                    progress_fn=_on_ffmpeg_progress,
                    cancel_event=self.cancel_event,
                    on_proc_change=self._set_current_proc,
                )
            except Exception as e:
                self.log(f"[!] Unexpected rendering error: {e}")
                if created_bundle_dir and os.path.isdir(bundle_dir) and not os.listdir(bundle_dir):
                    shutil.rmtree(bundle_dir, ignore_errors=True)
                return JobResult(status="failed", message=str(e))

            if self.cancel_event.is_set():
                if created_bundle_dir and os.path.isdir(bundle_dir) and not os.listdir(bundle_dir):
                    shutil.rmtree(bundle_dir, ignore_errors=True)
                return JobResult(status="cancelled", message="Cancelled by user")

            if ok:
                final_exported: list[str] = []
                if use_bundle_folder:
                    for src_file in staged_exports:
                        if not os.path.isfile(src_file):
                            continue
                        dst_file = os.path.join(bundle_dir, os.path.basename(src_file))
                        if os.path.abspath(dst_file) == os.path.abspath(output_path):
                            base_n, ext_n = os.path.splitext(os.path.basename(src_file))
                            dst_file = os.path.join(bundle_dir, f"{base_n}_slide{ext_n}")
                        shutil.copy2(src_file, dst_file)
                        final_exported.append(dst_file)

                size_mb = os.path.getsize(output_path) / (1024 * 1024)
                if final_exported:
                    self.log(
                        f"[+] Done! Saved '{os.path.basename(output_path)}' ({size_mb:.2f} MB) "
                        f"and {len(final_exported)} slide file(s) inside '{stem}/'."
                    )
                else:
                    self.log(f"[+] Done! '{os.path.basename(output_path)}' created ({size_mb:.2f} MB).")
                return JobResult(
                    status="ok",
                    output_path=output_path,
                    exported_files=final_exported,
                    duration_s=timeline.total_duration_ms / 1000.0,
                )

            if created_bundle_dir and os.path.isdir(bundle_dir) and not os.listdir(bundle_dir):
                shutil.rmtree(bundle_dir, ignore_errors=True)
            self.log(f"[!] Failed to create '{os.path.basename(output_path)}'.")
            return JobResult(status="failed", message="FFmpeg rendering failed")
        finally:
            if owned_scratch_dir and os.path.exists(owned_scratch_dir):
                shutil.rmtree(owned_scratch_dir, ignore_errors=True)
            elif stage_dir and os.path.exists(stage_dir):
                shutil.rmtree(stage_dir, ignore_errors=True)

    def process_local_zip(self, zip_path: str, config: JobConfig) -> JobResult:
        """Extract a local Adobe Connect ZIP archive in OS temp storage and render it."""
        default_stem = os.path.splitext(os.path.basename(zip_path))[0]
        stem, fmt = self._resolve_output_stem(config, default_stem)

        existing = self._find_existing_output(config.output_dir, stem, fmt)
        if existing and not config.overwrite:
            self.log(f"[!] Output for '{stem}.{fmt}' already exists. Skipped.")
            return JobResult(status="skipped", output_path=existing, message="Already exists")

        temp_extract_dir = tempfile.mkdtemp(prefix="ac_work_")
        try:
            self._set_status(f"Extracting: {stem}", 0.0)
            self.log(f"[*] Extracting ZIP archive: {os.path.basename(zip_path)}")
            with zipfile.ZipFile(zip_path, "r") as zf:
                safe_extract_zip(zf, temp_extract_dir)

            if self.cancel_event.is_set():
                return JobResult(status="cancelled", message="Cancelled by user")

            work_dir = find_meeting_work_dir(temp_extract_dir)
            if not work_dir:
                msg = "'mainstream.xml' not found inside this ZIP archive."
                self.log(f"[!] Error: {msg}")
                return JobResult(status="failed", message=msg)

            return self.process_work_dir(work_dir, config, default_stem=stem)
        except zipfile.BadZipFile:
            msg = "Invalid or corrupted ZIP archive."
            self.log(f"[!] Error: {msg}")
            return JobResult(status="failed", message=msg)
        except Exception as e:
            self.log(f"[!] Unexpected error: {e}")
            return JobResult(status="failed", message=str(e))
        finally:
            if os.path.exists(temp_extract_dir):
                shutil.rmtree(temp_extract_dir, ignore_errors=True)

    def _disambiguate_auto_url_stem(self, output_dir: str, base_stem: str, norm_url: str) -> str:
        """Ensure distinct URLs sharing the same auto-detected page title get unique stems in a batch."""
        abs_dir = os.path.abspath(output_dir)
        cand = base_stem
        suffix = 2
        while True:
            owner = self._auto_url_stems.get((abs_dir, cand.lower()))
            if owner is None or owner == norm_url:
                return cand
            cand = f"{base_stem}_{suffix}"
            suffix += 1

    def _download_rtmps_to_dir(
        self,
        raw_url: str,
        temp_rtmp_dir: str,
        stem: str,
        session_token: str | None,
    ):
        """Download recording streams via RTMPS into `temp_rtmp_dir`, returning `(dl_result, error)`."""
        try:
            dl_result = download_recording_via_rtmps(
                raw_url=raw_url,
                work_dir=temp_rtmp_dir,
                session_token=session_token,
                log_fn=self.log,
                status_fn=self._set_status,
                cancel_event=self.cancel_event,
            )
            return dl_result, None
        except RTMPCancelledError as e:
            self.log(f"[-] RTMPS download cancelled for '{stem}'.")
            return None, e
        except RTMPAuthError as e:
            self.log(f"[!] RTMPS Auth Error: {e}")
            return None, e
        except (RTMPError, MetadataError) as e:
            self.log(f"[!] RTMPS Error: {e}")
            return None, e
        except Exception as e:
            self.log(f"[!] Unexpected RTMPS error: {e}")
            return None, e

    def _run_zip_pipeline(
        self,
        dl_url: str,
        config: JobConfig,
        stem: str,
        session_token: str | None,
    ) -> JobResult:
        """Download `meeting.zip` into OS temp storage, convert it, and manage cleanup/bundling."""
        self.log(f"[*] Checking direct ZIP URL: {dl_url}")
        temp_zip_dir = tempfile.mkdtemp(prefix="ac_zip_")
        zip_path = os.path.join(temp_zip_dir, f"{stem}.zip")

        def _on_zip_prog(done: int, total: int) -> None:
            mb_done = done / (1024 * 1024)
            if total > 0:
                pct = min(100.0, (done / total) * 100.0)
                mb_tot = total / (1024 * 1024)
                self._set_status(f"Downloading ZIP: {mb_done:.1f} / {mb_tot:.1f} MB ({pct:.0f}%)", pct)
            else:
                self._set_status(f"Downloading ZIP: {mb_done:.1f} MB", None)

        try:
            try:
                self._set_status(f"Downloading ZIP: {stem}", 0.0)
                download_zip_archive(
                    dl_url,
                    zip_path,
                    session_token=session_token,
                    cancel_event=self.cancel_event,
                    progress_cb=_on_zip_prog,
                    log_fn=self.log,
                )
                self.log("[+] ZIP download complete.")
            except DownloadCancelledError:
                self.log(f"[-] Download cancelled for '{stem}'.")
                return JobResult(status="cancelled", message="Cancelled by user")
            except DownloadAccessError as e:
                self.log(f"[!] {e}")
                return JobResult(status="failed", message=str(e))
            except Exception as e:
                self.log(f"[!] ZIP download failed for '{stem}': {e}")
                return JobResult(status="failed", message=str(e))

            res = self.process_local_zip(zip_path, config)
            if not config.delete_zip and res.status == "ok" and os.path.exists(zip_path):
                # User kept the downloaded ZIP alongside the output video -> bundle both in `<output_dir>/<stem>/`
                bundle_dir = os.path.join(config.output_dir, stem)
                os.makedirs(bundle_dir, exist_ok=True)
                if os.path.dirname(os.path.abspath(res.output_path)) != os.path.abspath(bundle_dir):
                    new_vid_path = os.path.join(bundle_dir, os.path.basename(res.output_path))
                    shutil.move(res.output_path, new_vid_path)
                    res.output_path = new_vid_path
                new_zip_path = os.path.join(bundle_dir, os.path.basename(zip_path))
                shutil.move(zip_path, new_zip_path)
                res.exported_files.append(new_zip_path)
                self.log(f"[+] Bundled video and archive inside '{stem}/'.")
            elif config.delete_zip and os.path.exists(zip_path):
                self.log(f"[*] Deleted temporary archive '{os.path.basename(zip_path)}'.")

            return res
        finally:
            if os.path.exists(temp_zip_dir):
                shutil.rmtree(temp_zip_dir, ignore_errors=True)

    def process_url(self, raw_url: str, config: JobConfig) -> JobResult:
        """
        Download an Adobe Connect recording from a URL and render it.

        Modes:
          - `auto` (default): Tries RTMPS first so PDF/PPTX slides, whiteboard annotations,
            and Pause/Resume compaction are preserved; automatically falls back to HTTP ZIP
            if RTMPS streaming (port 2443) is blocked or unavailable.
          - `rtmps`: RTMPS streaming only.
          - `zip`: Direct HTTP `meeting.zip` download only.
        """
        norm_url = normalize_url(raw_url)
        dl_url, session_token = prepare_zip_download_request(raw_url)
        default_stem = derive_name_from_url(raw_url)
        is_auto_named = not bool(config.output_name.strip())

        if is_auto_named:
            fetched_title = fetch_page_title(raw_url, session_token=session_token)
            if fetched_title:
                default_stem = fetched_title
                self.log(f"[*] Detected session title: {default_stem}")

        stem, fmt = self._resolve_output_stem(config, default_stem)
        if is_auto_named:
            stem = self._disambiguate_auto_url_stem(config.output_dir, stem, norm_url)

        job_cfg = replace(config, output_name=stem)
        abs_out_dir = os.path.abspath(config.output_dir)

        def _remember_stem(result: JobResult) -> JobResult:
            if is_auto_named and result.status in ("ok", "skipped"):
                self._auto_url_stems[(abs_out_dir, stem.lower())] = norm_url
            return result

        existing = self._find_existing_output(job_cfg.output_dir, stem, fmt)
        if existing and not job_cfg.overwrite:
            self.log(f"[!] Output for '{stem}.{fmt}' already exists. Skipped.")
            return _remember_stem(
                JobResult(status="skipped", output_path=existing, message="Already exists")
            )

        mode = job_cfg.download_mode.lower().strip()
        if mode == "zip":
            return _remember_stem(self._run_zip_pipeline(dl_url, job_cfg, stem, session_token))

        # Primary path for "auto" and "rtmps": RTMPS stream downloader in OS temp storage
        temp_rtmp_dir = tempfile.mkdtemp(prefix="ac_rtmp_")
        rtmp_err: Exception | None = None
        try:
            dl_result, rtmp_err = self._download_rtmps_to_dir(
                raw_url=raw_url,
                temp_rtmp_dir=temp_rtmp_dir,
                stem=stem,
                session_token=session_token,
            )
            if isinstance(rtmp_err, RTMPCancelledError) or self.cancel_event.is_set():
                return JobResult(status="cancelled", message="Cancelled by user")

            if dl_result is not None:
                res = self.process_work_dir(
                    dl_result.work_dir, job_cfg, meta=dl_result.meta, default_stem=stem
                )
                return _remember_stem(res)
        finally:
            if os.path.exists(temp_rtmp_dir):
                shutil.rmtree(temp_rtmp_dir, ignore_errors=True)

        if mode != "auto":
            return JobResult(status="failed", message=str(rtmp_err or "RTMPS download failed"))

        self.log("[*] Switching automatically to HTTP ZIP download fallback...")
        zip_res = self._run_zip_pipeline(dl_url, job_cfg, stem, session_token)
        if zip_res.status == "failed" and rtmp_err is not None:
            combined_msg = f"RTMPS: {rtmp_err} | ZIP: {zip_res.message}"
            return JobResult(status="failed", message=combined_msg)
        return _remember_stem(zip_res)
