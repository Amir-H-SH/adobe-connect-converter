"""URL parsing, filename sanitization, and Adobe Connect launch-page metadata extraction."""

from __future__ import annotations

import html
import http.cookiejar
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from .models import RTMPEndpoint, SessionMeta


class MetadataError(Exception):
    """Base error when fetching or parsing Adobe Connect session metadata."""


class MetadataAuthError(MetadataError):
    """Raised when the session token has expired or login is required."""


def sanitize_filename(name: str) -> str:
    """Remove characters that are invalid in Windows/Linux filenames."""
    cleaned = re.sub(r'[\\/*?:"<>|]', "_", name).strip()
    if cleaned.lower().endswith(".mp4"):
        cleaned = cleaned[:-4]
    return cleaned.strip(" .") or "output_video"


def normalize_url(raw_url: str) -> str:
    """Ensure a URL has an http:// or https:// scheme."""
    url = raw_url.strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = f"https://{url}"
    return url


def prepare_zip_download_request(raw_url: str) -> tuple[str, str | None]:
    """
    Convert an Adobe Connect recording URL into a direct HTTP ZIP download URL
    while preserving authentication parameters (`session`, `ticket`).

    Returns:
        (download_url, session_token)
    """
    url = normalize_url(raw_url)
    if not url:
        return "", None

    parsed = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)

    session_token: str | None = None
    has_download_zip = False
    preserved_params: list[tuple[str, str]] = []

    for key, val in query_pairs:
        k_low = key.lower()
        if k_low == "session" and val:
            session_token = val
            preserved_params.append((key, val))
        elif k_low == "ticket" and val:
            preserved_params.append((key, val))
        elif k_low == "download" and val.lower() == "zip":
            has_download_zip = True

    path = parsed.path.rstrip("/")
    path_low = path.lower()

    if not path_low.endswith(".zip"):
        if path_low.endswith("/output"):
            path = f"{path}/meeting.zip"
        elif "/output/" not in path_low:
            path = f"{path}/output/meeting.zip"

    final_params = query_pairs if (has_download_zip and query_pairs) else [("download", "zip")] + preserved_params
    final_query = urllib.parse.urlencode(final_params)
    download_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, final_query, ""))
    return download_url, session_token


def _multi_unquote(text: str, max_rounds: int = 3) -> str:
    cur = text
    for _ in range(max_rounds):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def extract_launch_params(raw_text: str) -> dict[str, str]:
    """Extract Adobe Connect launch parameters from recording HTML/JS/swfUrl blobs."""
    params: dict[str, str] = {}
    unescaped = html.unescape(raw_text)

    # Prefer fully unquoted swfUrl/launchApp blobs first so %26 turns into & before matching.
    candidates: list[str] = []
    for m in re.finditer(r'(?:swfUrl|launchApp\?)[^"\'\s<>]+', unescaped, re.IGNORECASE):
        candidates.append(_multi_unquote(m.group(0), max_rounds=3))
    candidates.append(_multi_unquote(unescaped, max_rounds=3))
    candidates.append(unescaped)

    key_patterns = {
        "conStrings": r"(?:^|[?&;\"'])\bconStrings=([^&\"\'\s<>]+)",
        "appInstance": r"(?:^|[?&;\"'])\bappInstance=([^&\"\'\s<>]+)",
        "streamName": r"(?:^|[?&;\"'])\bstreamName=([^&\"\'\s<>]+)",
        "ticket": r"(?:^|[?&;\"'])\bticket=([^&\"\'\s<>]+)",
        "session": r"(?:^|[?&;\"'])\bsession=([^&\"\'\s<>]+)",
        "ott": r"(?:^|[?&;\"'])\bott=([^&\"\'\s<>]+)",
        "sco_id": r"(?:^|[?&;\"'])\bsco-id=([^&\"\'\s<>]+)",
        "account_id": r"(?:^|[?&;\"'])\baccount_id=([^&\"\'\s<>]+)",
        "host": r"(?:^|[?&;\"'])\bhost=([^&\"\'\s<>]+)",
        "path": r"(?:^|[?&;\"'])\bpath=([^&\"\'\s<>]+)",
        "room": r"(?:^|[?&;\"'])\broom=([^&\"\'\s<>]+)",
    }

    for blob in candidates:
        for name, pat in key_patterns.items():
            if params.get(name):
                continue
            m = re.search(pat, blob)
            if m:
                val = _multi_unquote(m.group(1), max_rounds=2).split("&", 1)[0].strip()
                if val:
                    params[name] = val

    for blob in candidates:
        m_swf = re.search(r"(https?://[^\"\'\s<>?=&]+?shell\.swf)", blob, re.IGNORECASE)
        if m_swf:
            params["swfUrl"] = m_swf.group(1)
            break

    return params


def parse_con_string(con_string: str, fallback_host: str) -> RTMPEndpoint:
    """
    Parse Adobe Connect conStrings values such as:
      - rtmps://online4.tabrizu.ac.ir:2443/?rtmp://localhost:8506/
      - rtmps://host:2443/
      - rtmp://host:1935/
    """
    first = con_string.split(",")[0].strip() if con_string else ""
    if not first:
        return RTMPEndpoint(
            scheme="rtmps",
            host=fallback_host,
            port=2443,
            use_tls=True,
            origin_prefix="",
        )

    origin_prefix = ""
    edge_part = first
    low = first.lower()
    if "/?rtmp" in low:
        idx = low.find("/?rtmp")
        edge_part = first[:idx]
        origin_prefix = first[idx + 2 :].rstrip("/") + "/"
    elif "?rtmp" in low:
        idx = low.find("?rtmp")
        edge_part = first[:idx]
        origin_prefix = first[idx + 1 :].rstrip("/") + "/"

    parsed = urllib.parse.urlsplit(edge_part)
    scheme = (parsed.scheme or "rtmps").lower()
    use_tls = scheme in ("rtmps", "rtmpts")
    host = parsed.hostname or fallback_host
    port = parsed.port or (2443 if use_tls else 1935)

    return RTMPEndpoint(
        scheme=scheme,
        host=host,
        port=port,
        use_tls=use_tls,
        origin_prefix=origin_prefix,
    )


def fetch_session_metadata(
    raw_url: str,
    session_token: str | None = None,
    log_fn: Callable[[str], None] | None = None,
    timeout: int = 30,
) -> SessionMeta:
    """Fetch the Adobe Connect launch page and parse streaming & auth metadata."""
    url = normalize_url(raw_url)
    if not url:
        raise MetadataError("Empty recording URL.")

    parsed = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if not session_token:
        for k, v in query_pairs:
            if k.lower() == "session" and v:
                session_token = v
                break

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if session_token:
        headers["Cookie"] = f"BREEZESESSION={session_token}"

    fallback_q = dict(query_pairs)
    fallback_q["html-view"] = "false"
    fallback_url = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(fallback_q), "")
    )

    merged: dict[str, str] = {}
    final_page_url = url

    for attempt_idx, target_url in enumerate([url, fallback_url]):
        if attempt_idx > 0 and merged.get("conStrings") and merged.get("appInstance"):
            break

        req = urllib.request.Request(target_url, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                final_page_url = resp.geturl()
                body = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            if attempt_idx == 0:
                raise MetadataAuthError(f"Failed to load recording page (HTTP {e.code}).") from e
            continue
        except Exception as e:
            if attempt_idx == 0:
                raise MetadataError(f"Failed to load recording page: {e}") from e
            continue

        low = body.lower()
        if (
            ("breezelogin" in low or ('type="password"' in low and "login" in low))
            and "appInstance" not in body
            and "conStrings" not in body
        ):
            raise MetadataAuthError(
                "Session expired or login required. Re-open the recording in LMS and copy a fresh URL with ?session=..."
            )

        for k, v in extract_launch_params(body).items():
            if v and not merged.get(k):
                merged[k] = v

        for cookie in cj:
            if cookie.name.upper() == "BREEZESESSION" and cookie.value:
                merged.setdefault("session", cookie.value)

    if session_token and not merged.get("session"):
        merged["session"] = session_token

    if not merged.get("appInstance") and not merged.get("streamName"):
        raise MetadataError(
            "Could not find Adobe Connect RTMP parameters (appInstance/conStrings) on the recording page. "
            "Ensure you copied the full URL including ?session=... from the browser address bar."
        )

    host = merged.get("host") or (parsed.hostname or "")
    endpoint = parse_con_string(merged.get("conStrings", ""), host)
    swf_url = merged.get("swfUrl") or f"https://{host}/common/meetingAS3/shell/shell.swf"

    meta = SessionMeta(
        raw_url=url,
        page_url=final_page_url,
        host=host,
        rtmp=endpoint,
        app_instance=merged.get("appInstance", ""),
        stream_name=merged.get("streamName", ""),
        session_token=merged.get("session", ""),
        ticket=merged.get("ticket", ""),
        ott=merged.get("ott", ""),
        sco_id=merged.get("sco_id", ""),
        account_id=merged.get("account_id", ""),
        swf_url=swf_url,
    )

    if log_fn:
        log_fn(
            f"[*] Endpoint detected: {endpoint.scheme}://{endpoint.host}:{endpoint.port} "
            f"| appInstance={meta.app_instance or '-'}"
        )
    return meta
