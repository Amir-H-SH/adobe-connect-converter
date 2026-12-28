"""URL parsing, filename sanitization, and Adobe Connect launch-page metadata extraction."""

from __future__ import annotations

import html
import http.cookiejar
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from .models import RTMPEndpoint, SessionMeta


class MetadataError(Exception):
    """Base error when fetching or parsing Adobe Connect session metadata."""


class MetadataAuthError(MetadataError):
    """Raised when the session token has expired or login is required."""


_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_PRESERVED_ASSET_EXTS = (".pdf", ".pptx", ".ppt", ".ppsx", ".pps", ".pptm", ".png", ".jpg", ".jpeg", ".gif", ".zip")


def sanitize_filename(name: str, max_chars: int = 100, max_bytes: int = 180) -> str:
    """
    Sanitize a filename across Windows, Linux, and macOS:
      - Removes control characters and invalid path characters (`\\ / * ? : " < > |`)
      - Strips trailing `.mp4` / `.mp3` media extensions
      - Guards Windows reserved device names (`CON`, `AUX`, `NUL`, `COM1`..`9`, `LPT1`..`9`)
      - Bounds character count and UTF-8 byte length so `<stem>/<stem>.mp4` never hits
        Linux 255-byte `NAME_MAX` or Windows 260-char `MAX_PATH` on long Persian titles.
    """
    no_ctrl = re.sub(r"[\x00-\x1f\x7f]+", " ", name or "")
    cleaned = re.sub(r'[\\/*?:"<>|]', "_", no_ctrl).strip()
    if cleaned.lower().endswith((".mp4", ".mp3")):
        cleaned = cleaned[:-4]
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return "output_video"

    # Preserve recognized asset extensions (.pdf, .pptx, ...) if truncating long names
    ext = ""
    stem = cleaned
    if cleaned.lower().endswith(_PRESERVED_ASSET_EXTS):
        dot_idx = cleaned.rfind(".")
        if dot_idx > 0:
            stem, ext = cleaned[:dot_idx], cleaned[dot_idx:]

    max_stem_chars = max(16, max_chars - len(ext))
    max_stem_bytes = max(32, max_bytes - len(ext.encode("utf-8")))
    if len(stem) > max_stem_chars:
        stem = stem[:max_stem_chars]
    while len(stem.encode("utf-8")) > max_stem_bytes and len(stem) > 1:
        stem = stem[:-1]
    stem = stem.rstrip(" .") or "output_video"

    if stem.split(".", 1)[0].strip().upper() in _WIN_RESERVED_NAMES:
        stem = f"_{stem}"

    return f"{stem}{ext}"


def normalize_url(raw_url: str) -> str:
    """Ensure a URL has an http:// or https:// scheme."""
    url = raw_url.strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = f"https://{url}"
    return url


def extract_recording_path(raw_url: str) -> str:
    """
    Resolve the logical recording path from an Adobe Connect URL, unwrapping HTML5
    player wrappers such as `/system/get-player?urlPath=/p123456/`.
    """
    url = normalize_url(raw_url)
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    for key, val in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower() == "urlpath" and val.strip():
            inner_path = urllib.parse.urlsplit(val.strip()).path.strip()
            if inner_path:
                if not inner_path.startswith("/"):
                    inner_path = "/" + inner_path
                return inner_path.rstrip("/")
    return parsed.path.rstrip("/")


def _is_ssl_cert_error(exc: BaseException) -> bool:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return True
    if isinstance(reason, ssl.SSLError) and "CERTIFICATE_VERIFY_FAILED" in str(reason):
        return True
    return False


def seed_session_cookie(
    cookie_jar: http.cookiejar.CookieJar,
    host: str,
    session_token: str | None,
) -> None:
    """Seed `BREEZESESSION` into `cookie_jar` without blocking `Set-Cookie` updates."""
    clean_host = (host or "").strip().lower()
    token = (session_token or "").strip()
    if not clean_host or not token:
        return
    for existing in cookie_jar:
        if existing.name.upper() == "BREEZESESSION" and existing.value:
            return
    eff_domain = f"{clean_host}.local" if "." not in clean_host else clean_host
    cookie = http.cookiejar.Cookie(
        version=0,
        name="BREEZESESSION",
        value=token,
        port=None,
        port_specified=False,
        domain=eff_domain,
        domain_specified=False,
        domain_initial_dot=False,
        path="/",
        path_specified=True,
        secure=False,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )
    cookie_jar.set_cookie(cookie)


def open_url_with_session(
    url: str,
    session_token: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    cookie_jar: http.cookiejar.CookieJar | None = None,
    log_fn: Callable[[str], None] | None = None,
):
    """
    Open an HTTP(S) URL with `HTTPCookieProcessor` session management and automatic
    fallback when a university server presents a self-signed or incomplete TLS chain.
    """
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    cj = cookie_jar if cookie_jar is not None else http.cookiejar.CookieJar()
    seed_session_cookie(cj, host, session_token)

    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    if headers:
        for k, v in headers.items():
            if k.lower() != "cookie":
                req_headers[k] = v

    def _open_with_context(ssl_ctx: ssl.SSLContext):
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl_ctx),
            urllib.request.HTTPCookieProcessor(cj),
        )
        req = urllib.request.Request(url, headers=dict(req_headers))
        return opener.open(req, timeout=timeout)

    try:
        return _open_with_context(ssl.create_default_context())
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, ssl.SSLError) as e:
        if _is_ssl_cert_error(e):
            if log_fn:
                log_fn(
                    f"[-] Warning: SSL certificate verification failed for '{host}'; "
                    "retrying with unverified TLS."
                )
            return _open_with_context(ssl._create_unverified_context())
        raise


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
    has_url_path_wrapper = False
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
        elif k_low == "urlpath" and val.strip():
            has_url_path_wrapper = True

    path = extract_recording_path(url)
    path_low = path.lower()

    if not path_low.endswith(".zip"):
        if path_low.endswith("/output"):
            path = f"{path}/meeting.zip"
        elif "/output/" in path_low:
            out_idx = path_low.find("/output/")
            path = f"{path[:out_idx]}/output/meeting.zip"
        else:
            path = f"{path}/output/meeting.zip"

    use_original_query = has_download_zip and query_pairs and not has_url_path_wrapper
    final_params = query_pairs if use_original_query else [("download", "zip")] + preserved_params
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


def _parse_single_con_entry(entry: str, fallback_host: str) -> RTMPEndpoint:
    origin_prefix = ""
    edge_part = entry
    low = entry.lower()
    if "/?rtmp" in low:
        idx = low.find("/?rtmp")
        edge_part = entry[:idx]
        origin_prefix = entry[idx + 2 :].rstrip("/") + "/"
    elif "?rtmp" in low:
        idx = low.find("?rtmp")
        edge_part = entry[:idx]
        origin_prefix = entry[idx + 1 :].rstrip("/") + "/"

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


def parse_con_strings(con_string: str, fallback_host: str) -> list[RTMPEndpoint]:
    """
    Parse all comma-separated Adobe Connect `conStrings` endpoints in priority order.
    Direct TCP/TLS RTMP schemes (`rtmps`, `rtmp`) are prioritized ahead of HTTP-tunneled
    `rtmpt`/`rtmpts` entries.
    """
    parts = [p.strip() for p in (con_string or "").split(",") if p.strip()]
    if not parts:
        return [
            RTMPEndpoint(
                scheme="rtmps",
                host=fallback_host,
                port=2443,
                use_tls=True,
                origin_prefix="",
            )
        ]

    direct_eps: list[RTMPEndpoint] = []
    other_eps: list[RTMPEndpoint] = []
    seen: set[tuple[str, str, int, str]] = set()

    for item in parts:
        ep = _parse_single_con_entry(item, fallback_host)
        sig = (ep.scheme, ep.host, ep.port, ep.origin_prefix)
        if sig in seen:
            continue
        seen.add(sig)
        if ep.scheme in ("rtmps", "rtmp"):
            direct_eps.append(ep)
        else:
            other_eps.append(ep)

    return direct_eps + other_eps


def parse_con_string(con_string: str, fallback_host: str) -> RTMPEndpoint:
    """
    Parse the primary Adobe Connect `conStrings` endpoint, such as:
      - rtmps://online4.tabrizu.ac.ir:2443/?rtmp://localhost:8506/
      - rtmps://host:2443/
      - rtmp://host:1935/
    """
    return parse_con_strings(con_string, fallback_host)[0]



_GENERIC_TITLES = {
    "",
    "adobe connect",
    "adobe connect central",
    "adobe connect central login",
    "adobe connect meeting",
    "adobe connect file share",
    "not found",
    "error",
    "login",
    "sign in",
    "untitled",
    "loading",
    "loading...",
}

_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_DOC_TITLE_RE = re.compile(r"""document\.title\s*=\s*(['"])(.*?)\1""")


def extract_page_title(html_text: str) -> str:
    """
    Extract a clean, human-readable class/recording title from an Adobe Connect page HTML.
    Returns an empty string if the page only contains a generic login/error title.
    """
    if not html_text:
        return ""

    candidates: list[str] = []
    m_tag = _TITLE_TAG_RE.search(html_text)
    if m_tag:
        candidates.append(m_tag.group(1))
    m_js = _DOC_TITLE_RE.search(html_text)
    if m_js:
        candidates.append(m_js.group(2))

    for raw in candidates:
        cleaned = re.sub(r"\s+", " ", html.unescape(raw)).strip()
        # Strip trailing branding suffixes like " - Adobe Connect"
        cleaned = re.sub(r"\s*[-|–—]\s*Adobe\s+Connect.*$", "", cleaned, flags=re.IGNORECASE).strip()
        if cleaned and cleaned.lower() not in _GENERIC_TITLES:
            return sanitize_filename(cleaned)

    return ""


def fetch_page_title(
    raw_url: str,
    session_token: str | None = None,
    timeout: int = 10,
) -> str:
    """
    Lightweight fetch of an Adobe Connect recording's browser tab title.
    Never raises on network errors; returns "" if unavailable.
    """
    url = normalize_url(raw_url)
    if not url:
        return ""

    parsed = urllib.parse.urlsplit(url)
    if not session_token:
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
            if k.lower() == "session" and v:
                session_token = v
                break

    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        with open_url_with_session(
            url,
            session_token=session_token,
            headers=headers,
            timeout=timeout,
        ) as resp:
            chunk = resp.read(256 * 1024)
            body = chunk.decode("utf-8", errors="ignore")
            return extract_page_title(body)
    except Exception:
        return ""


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
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    fallback_pairs = [(k, v) for k, v in query_pairs if k.lower() != "html-view"]
    fallback_pairs.append(("html-view", "false"))
    fallback_url = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(fallback_pairs), "")
    )

    merged: dict[str, str] = {}
    final_page_url = url
    page_title = ""

    for attempt_idx, target_url in enumerate([url, fallback_url]):
        if attempt_idx > 0 and merged.get("conStrings") and merged.get("appInstance"):
            break

        try:
            with open_url_with_session(
                target_url,
                session_token=session_token,
                headers=headers,
                timeout=timeout,
                cookie_jar=cj,
                log_fn=log_fn if attempt_idx == 0 else None,
            ) as resp:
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

        if not page_title:
            page_title = extract_page_title(body)

        for k, v in extract_launch_params(body).items():
            if v and not merged.get(k):
                merged[k] = v

        # Prefer the freshest BREEZESESSION cookie issued by the server if refreshed
        for cookie in cj:
            if cookie.name.upper() == "BREEZESESSION" and cookie.value:
                merged["session"] = cookie.value

    if session_token and not merged.get("session"):
        merged["session"] = session_token

    if not merged.get("appInstance") and not merged.get("streamName"):
        raise MetadataError(
            "Could not find Adobe Connect RTMP parameters (appInstance/conStrings) on the recording page. "
            "Ensure you copied the full URL including ?session=... from the browser address bar."
        )

    host = merged.get("host") or (parsed.hostname or "")
    endpoints = parse_con_strings(merged.get("conStrings", ""), host)
    endpoint = endpoints[0]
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
        title=page_title,
        rtmp_endpoints=endpoints,
    )

    if log_fn:
        log_fn(
            f"[*] Endpoint detected: {endpoint.scheme}://{endpoint.host}:{endpoint.port} "
            f"| appInstance={meta.app_instance or '-'}"
        )
    return meta
