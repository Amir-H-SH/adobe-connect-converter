"""Direct HTTP ZIP downloader with access-error detection and magic-byte verification."""

from __future__ import annotations

import os
import threading
import urllib.error
from typing import Callable

from .url_parser import open_url_with_session

ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
DEFAULT_HTTP_TIMEOUT = 180


class DownloadAccessError(Exception):
    """Raised when the server blocks ZIP downloads, requires login, or sends non-ZIP content."""


class DownloadCancelledError(Exception):
    """Raised when the user cancels an active download."""


def classify_non_zip_response(sample_bytes: bytes, content_type: str = "") -> str:
    """Return a user-friendly diagnosis when an HTTP response is not a ZIP archive."""
    text = sample_bytes.decode("utf-8", errors="ignore").lower()
    ct_low = (content_type or "").lower()

    if any(k in text for k in ("do not have permission", "not have permission", "access denied", "forbidden")):
        return (
            "Permission denied: Server blocked ZIP download for this class "
            "(disabled by server/host or insufficient access)."
        )

    if (
        "breezelogin" in text
        or 'type="password"' in text
        or "type='password'" in text
        or ("login" in text and ("username" in text or "password" in text or "sign in" in text))
    ):
        return (
            "Login required: Server returned a login page instead of a ZIP file "
            "(class is private or session token expired)."
        )

    if "text/html" in ct_low or "<html" in text:
        return (
            "Invalid server response: Received an HTML page instead of a ZIP archive "
            "(check URL, session validity, or server download permissions)."
        )

    return (
        f"Invalid server response: Expected a ZIP archive but received "
        f"'{content_type or 'unknown content'}'."
    )


def download_zip_archive(
    download_url: str,
    dest_path: str,
    session_token: str | None = None,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> str:
    """
    Download an Adobe Connect meeting.zip archive directly over HTTP(S).

    Args:
        download_url: Direct ZIP download URL.
        dest_path: Output `.zip` file path.
        session_token: Optional BREEZESESSION cookie value.
        timeout: Socket read timeout in seconds (default 180s for large server-generated ZIPs).
        cancel_event: Optional threading.Event to abort mid-download.
        progress_cb: Optional callback `(downloaded_bytes, total_bytes)`.
        log_fn: Optional logger callback.
    """
    if cancel_event and cancel_event.is_set():
        raise DownloadCancelledError("Download cancelled by user.")

    try:
        resp = open_url_with_session(
            download_url,
            session_token=session_token,
            timeout=timeout,
            log_fn=log_fn,
        )
    except urllib.error.HTTPError as e:
        body_sample = b""
        try:
            body_sample = e.read(16384)
        except Exception:
            pass
        if e.code in (401, 403):
            msg = classify_non_zip_response(body_sample, e.headers.get("Content-Type", ""))
            raise DownloadAccessError(f"HTTP {e.code} — {msg}") from e
        if e.code == 404:
            raise DownloadAccessError(
                "HTTP 404 — Recording archive not found (ZIP download may be disabled on the server)."
            ) from e
        raise DownloadAccessError(f"HTTP {e.code} — {e.reason}") from e

    with resp:
        content_type = resp.headers.get("Content-Type", "")
        ct_low = content_type.lower()
        try:
            total_size = int(resp.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            total_size = 0

        chunk_size = 1024 * 256
        first_chunk = resp.read(chunk_size)

        if cancel_event and cancel_event.is_set():
            raise DownloadCancelledError("Download cancelled by user.")

        if (
            "text/html" in ct_low
            or "application/xml" in ct_low
            or "text/xml" in ct_low
            or not first_chunk.startswith(ZIP_MAGIC_PREFIXES)
        ):
            raise DownloadAccessError(classify_non_zip_response(first_chunk, content_type))

        downloaded = 0
        try:
            with open(dest_path, "wb") as out_file:
                chunk = first_chunk
                while chunk:
                    if cancel_event and cancel_event.is_set():
                        raise DownloadCancelledError("Download cancelled by user.")
                    out_file.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total_size)
                    chunk = resp.read(chunk_size)
        except Exception:
            if os.path.exists(dest_path):
                try:
                    os.remove(dest_path)
                except OSError:
                    pass
            raise

    return dest_path
