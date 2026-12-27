"""High-level conversion pipeline orchestrating download, slide rendering, and FFmpeg composition."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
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
from .url_parser import prepare_zip_download_request, sanitize_filename


def find_meeting_work_dir(extracted_root: str) -> str | None:
    """Locate the folder inside an extracted archive containing manifest.json or mainstream.xml."""
    for root, _dirs, files in os.walk(extracted_root):
        if "manifest.json" in files or "mainstream.xml" in files or "mainstream.json" in files:
            return root
    return None


def derive_name_from_url(raw_url: str, fallback: str = "adobe_connect_session") -> str:
    """Extract a clean default filename from an Adobe Connect URL path (e.g. pqlz7mmoj417)."""
    parsed = urllib.parse.urlsplit(raw_url.strip())
    parts = [p for p in parsed.path.split("/") if p and p.lower() not in ("output", "meeting.zip")]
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

    def _resolve_output_path(self, config: JobConfig, default_stem: str) -> tuple[str, str]:
        os.makedirs(config.output_dir, exist_ok=True)
        ext = config.output_format.lower().strip()
        if ext not in ("mp4", "mp3"):
            ext = "mp4"
        stem = sanitize_filename(config.output_name or default_stem)
        if stem.lower().endswith(f".{ext}"):
            stem = stem[: -(len(ext) + 1)]
        return stem, os.path.join(config.output_dir, f"{stem}.{ext}")

    def process_work_dir(
        self,
        work_dir: str,
        config: JobConfig,
        meta: SessionMeta | None = None,
        default_stem: str = "session",
    ) -> JobResult:
        """
        Convert an already-downloaded/extracted meeting directory into MP4 or MP3.
        Automatically fetches and renders PDF/PPTX slides when manifest metadata is present.
        """
        stem, output_path = self._resolve_output_path(config, default_stem)
        fmt = config.output_format.lower().strip()

        if os.path.exists(output_path) and not config.overwrite:
            self.log(f"[!] File '{os.path.basename(output_path)}' already exists. Skipped.")
            return JobResult(status="skipped", output_path=output_path, message="Already exists")

        if self.cancel_event.is_set():
            return JobResult(status="cancelled", message="Cancelled by user")

        # Load SessionMeta from manifest.json if not provided explicitly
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

        slides_concat_path: str | None = None
        exported_files: list[str] = []

        # Fetch and render presentation slides (PDF / PowerPoint) for MP4 mode
        if fmt == "mp4" and timeline.slide_segments and timeline.contents and meta is not None:
            needed_by_ct: dict[str, set[int]] = {}
            for seg in timeline.slide_segments:
                if seg.ct_id:
                    needed_by_ct.setdefault(seg.ct_id, set()).add(seg.page_index)

            if needed_by_ct:
                export_dir = (
                    os.path.join(config.output_dir, f"{stem}_assets")
                    if config.export_slides
                    else None
                )
                try:
                    self._set_status(f"Downloading slides: {stem}", 15.0)
                    fetched = fetch_session_assets(
                        timeline.contents,
                        meta,
                        work_dir,
                        needed_pages_by_ct=needed_by_ct,
                        export_dir=export_dir,
                        cancel_event=self.cancel_event,
                        log_fn=self.log,
                    )
                    exported_files = fetched.exported_files

                    if fetched.pdf_paths or fetched.presenter_slides:
                        self._set_status(f"Rendering slides: {stem}", 30.0)
                        slides_concat_path = render_slide_timeline(
                            timeline.slide_segments,
                            fetched,
                            work_dir,
                            width=config.width,
                            height=config.height,
                            cancel_event=self.cancel_event,
                            log_fn=self.log,
                        )
                    else:
                        self.log("[-] No presentation assets could be downloaded; proceeding without slides.")
                except (AssetFetchCancelledError, SlideRenderCancelledError):
                    return JobResult(status="cancelled", message="Cancelled by user")
                except Exception as e:
                    self.log(f"[-] Slide preparation warning ({e}); proceeding without slides.")

        if self.cancel_event.is_set():
            return JobResult(status="cancelled", message="Cancelled by user")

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
                work_dir=work_dir,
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
            return JobResult(status="failed", message=str(e))

        if self.cancel_event.is_set():
            return JobResult(status="cancelled", message="Cancelled by user")

        if ok:
            size_mb = os.path.getsize(output_path) / (1024 * 1024)
            self.log(f"[+] Done! '{os.path.basename(output_path)}' created ({size_mb:.2f} MB).")
            if exported_files:
                self.log(f"[+] Exported {len(exported_files)} presentation file(s) to '{stem}_assets/'.")
            return JobResult(
                status="ok",
                output_path=output_path,
                exported_files=exported_files,
                duration_s=timeline.total_duration_ms / 1000.0,
            )

        self.log(f"[!] Failed to create '{os.path.basename(output_path)}'.")
        return JobResult(status="failed", message="FFmpeg rendering failed")

    def process_local_zip(self, zip_path: str, config: JobConfig) -> JobResult:
        """Extract a local Adobe Connect ZIP archive and render it."""
        default_stem = os.path.splitext(os.path.basename(zip_path))[0]
        stem, output_path = self._resolve_output_path(config, default_stem)

        if os.path.exists(output_path) and not config.overwrite:
            self.log(f"[!] File '{os.path.basename(output_path)}' already exists. Skipped.")
            return JobResult(status="skipped", output_path=output_path, message="Already exists")

        temp_extract_dir = tempfile.mkdtemp(prefix="ac_work_", dir=config.output_dir)
        try:
            self._set_status(f"Extracting: {stem}", 0.0)
            self.log(f"[*] Extracting ZIP archive: {os.path.basename(zip_path)}")
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(temp_extract_dir)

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

    def _run_rtmps_pipeline(
        self, raw_url: str, config: JobConfig, stem: str, session_token: str | None
    ) -> JobResult:
        temp_rtmp_dir = tempfile.mkdtemp(prefix="ac_rtmp_", dir=config.output_dir)
        try:
            dl_result = download_recording_via_rtmps(
                raw_url=raw_url,
                work_dir=temp_rtmp_dir,
                session_token=session_token,
                log_fn=self.log,
                status_fn=self._set_status,
                cancel_event=self.cancel_event,
            )
            if self.cancel_event.is_set():
                return JobResult(status="cancelled", message="Cancelled by user")

            return self.process_work_dir(
                dl_result.work_dir, config, meta=dl_result.meta, default_stem=stem
            )
        except RTMPCancelledError:
            self.log(f"[-] RTMPS download cancelled for '{stem}'.")
            return JobResult(status="cancelled", message="Cancelled by user")
        except RTMPAuthError as e:
            self.log(f"[!] RTMPS Auth Error: {e}")
            return JobResult(status="failed", message=str(e))
        except RTMPError as e:
            self.log(f"[!] RTMPS Error: {e}")
            return JobResult(status="failed", message=str(e))
        except Exception as e:
            self.log(f"[!] Unexpected RTMPS error: {e}")
            return JobResult(status="failed", message=str(e))
        finally:
            if os.path.exists(temp_rtmp_dir):
                shutil.rmtree(temp_rtmp_dir, ignore_errors=True)

    def process_url(self, raw_url: str, config: JobConfig) -> JobResult:
        """Download an Adobe Connect recording from a URL (ZIP / RTMPS / Auto) and render it."""
        default_stem = derive_name_from_url(raw_url)
        stem, output_path = self._resolve_output_path(config, default_stem)

        if os.path.exists(output_path) and not config.overwrite:
            self.log(f"[!] File '{os.path.basename(output_path)}' already exists. Skipped.")
            return JobResult(status="skipped", output_path=output_path, message="Already exists")

        dl_url, session_token = prepare_zip_download_request(raw_url)
        mode = config.download_mode.lower().strip()

        if mode == "rtmps":
            return self._run_rtmps_pipeline(raw_url, config, stem, session_token)

        # Try HTTP ZIP first (for "auto" and "zip" modes)
        self.log(f"[*] Checking direct ZIP URL: {dl_url}")
        zip_path = os.path.join(config.output_dir, f"{stem}.zip")
        need_rtmp_fallback = False

        def _on_zip_prog(done: int, total: int) -> None:
            mb_done = done / (1024 * 1024)
            if total > 0:
                pct = min(100.0, (done / total) * 100.0)
                mb_tot = total / (1024 * 1024)
                self._set_status(f"Downloading ZIP: {mb_done:.1f} / {mb_tot:.1f} MB ({pct:.0f}%)", pct)
            else:
                self._set_status(f"Downloading ZIP: {mb_done:.1f} MB", None)

        try:
            self._set_status(f"Downloading ZIP: {stem}", 0.0)
            download_zip_archive(
                dl_url,
                zip_path,
                session_token=session_token,
                cancel_event=self.cancel_event,
                progress_cb=_on_zip_prog,
            )
            self.log("[+] ZIP download complete.")
        except DownloadCancelledError:
            self.log(f"[-] Download cancelled for '{stem}'.")
            return JobResult(status="cancelled", message="Cancelled by user")
        except DownloadAccessError as e:
            self.log(f"[!] {e}")
            if mode == "auto":
                need_rtmp_fallback = True
                self.log("[*] Switching automatically to RTMPS stream downloader (port 2443)...")
            else:
                return JobResult(status="failed", message=str(e))
        except Exception as e:
            self.log(f"[!] ZIP download failed for '{stem}': {e}")
            if os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
            return JobResult(status="failed", message=str(e))

        if need_rtmp_fallback:
            return self._run_rtmps_pipeline(raw_url, config, stem, session_token)

        try:
            return self.process_local_zip(zip_path, config)
        finally:
            if config.delete_zip and os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                    self.log(f"[*] Deleted temporary archive '{os.path.basename(zip_path)}'.")
                except OSError:
                    pass
