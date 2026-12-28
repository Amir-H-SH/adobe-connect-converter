"""Download presentation assets (PDFs and Adobe Presenter HTML5 slides) for Adobe Connect."""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import shutil
import threading
import urllib.parse
from typing import Any, Callable

from .models import ContentAsset, FetchedAssets, PresenterSlideAsset, SessionMeta
from .url_parser import open_url_with_session, sanitize_filename

PDF_MAGIC = b"%PDF-"
PPT_OOXML_MAGIC = b"PK\x03\x04"
PPT_OLE2_MAGIC = b"\xd0\xcf\x11\xe0"
PPT_MAGICS = (PPT_OOXML_MAGIC, PPT_OLE2_MAGIC)
IMAGE_MAGICS = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"RIFF")
IGNORED_PRESENTER_IMAGES = {
    "slidetemp.png",
    "desktop.png",
    "common.png",
    "pn_html5_player_spinner.gif",
    "spinner_800x600px_light.gif",
}
HA_IMAGE_RE = re.compile(r"(?:data/resources/)?ha/([A-Za-z0-9_.-]+\.(?:png|jpe?g))", re.IGNORECASE)
FORM_ACTION_RE = re.compile(r'<form\b[^>]*\baction=["\']([^"\']+)["\']', re.IGNORECASE)


class AssetFetchCancelledError(Exception):
    """Raised when the user cancels an asset download."""


def _http_get_bytes(
    url: str,
    session_token: str = "",
    timeout: int = 30,
    cancel_event: threading.Event | None = None,
    cookie_jar: http.cookiejar.CookieJar | None = None,
) -> bytes:
    """Download raw bytes from an HTTPS URL with Adobe Connect session cookie & SSL fallback support."""
    if cancel_event and cancel_event.is_set():
        raise AssetFetchCancelledError("Cancelled by user.")

    resp = open_url_with_session(
        url,
        session_token=session_token,
        headers={"Accept": "*/*"},
        timeout=timeout,
        cookie_jar=cookie_jar,
    )
    with resp:
        chunks: list[bytes] = []
        while True:
            if cancel_event and cancel_event.is_set():
                raise AssetFetchCancelledError("Cancelled by user.")
            block = resp.read(1024 * 128)
            if not block:
                break
            chunks.append(block)
        return b"".join(chunks)


def _strip_account_prefix(path: str) -> str:
    """Strip leading `/_a7` account prefix if present so both path variants can be tested."""
    return re.sub(r"^/_a\d+/", "/", path)


def _with_auth_query(url: str, meta: SessionMeta, extra_params: list[tuple[str, str]] | None = None) -> str:
    """Append extra query parameters plus session/ticket if not already present."""
    parsed = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    existing_keys = {k.lower() for k, _ in pairs}

    if extra_params:
        for k, v in extra_params:
            if k.lower() not in existing_keys:
                pairs.append((k, v))
                existing_keys.add(k.lower())

    if meta.session_token and "session" not in existing_keys:
        pairs.append(("session", meta.session_token))
        existing_keys.add("session")
    elif meta.ticket and "ticket" not in existing_keys:
        pairs.append(("ticket", meta.ticket))

    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(pairs), "")
    )


def _extract_source_dir_and_name(asset: ContentAsset) -> tuple[str, str]:
    """Derive (`/ _a7/<id>/source/`, filename) from downloadUrl or contentOutputPath."""
    source_dir = ""
    file_name = asset.name.strip()

    if asset.download_url:
        parsed = urllib.parse.urlsplit(asset.download_url)
        q = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        if q.get("download-url"):
            source_dir = q["download-url"].strip()
        if q.get("name"):
            file_name = q["name"].strip()

    if not source_dir and asset.content_output_path:
        p = asset.content_output_path.strip()
        if "/default" in p:
            source_dir = re.sub(r"/default/?$", "/source/", p)
        else:
            source_dir = p.rstrip("/") + "/source/"

    if source_dir:
        if not source_dir.startswith("/"):
            source_dir = "/" + source_dir
        if not source_dir.endswith("/"):
            source_dir = source_dir + "/"

    return source_dir, file_name


def build_pdf_candidate_urls(asset: ContentAsset, meta: SessionMeta) -> list[str]:
    """
    Return prioritized HTTPS URLs to fetch a PDF presentation.
    Priority 1: Direct `/source/<filename>` and `/source/?download=true` (works on AC 11.2+ LMS).
    Priority 2: `connect.pdf` from playback/content output directories.
    Priority 3: Original `download_url` wrapper (auto-followed in fetch_pdf_asset if HTML form).
    """
    base = f"https://{meta.host}"
    candidates: list[str] = []

    # Priority 1: Direct /source/ URLs (verified working with application/pdf on AC 11.2+)
    source_dir, file_name = _extract_source_dir_and_name(asset)
    if source_dir:
        encoded_name = urllib.parse.quote(file_name) if file_name else ""
        for dir_variant in (source_dir, _strip_account_prefix(source_dir)):
            if encoded_name:
                candidates.append(
                    _with_auth_query(f"{base}{dir_variant}{encoded_name}", meta, [("download", "true")])
                )
            candidates.append(
                _with_auth_query(f"{base}{dir_variant}", meta, [("download", "true")])
            )

    # Priority 2: playback/content connect.pdf
    for raw_dir in (asset.playback_output_path, asset.content_output_path):
        d = (raw_dir or "").strip()
        if not d:
            continue
        if not d.startswith("/"):
            d = "/" + d
        if not d.endswith("/"):
            d = d + "/"
        for path_variant in (d, _strip_account_prefix(d)):
            candidates.append(
                _with_auth_query(
                    f"{base}{path_variant}connect.pdf",
                    meta,
                    [("pdfhtmlclientrecording", "true")],
                )
            )
            candidates.append(_with_auth_query(f"{base}{path_variant}connect.pdf", meta))

    # Priority 3: /system/download wrapper
    if asset.download_url:
        dl = asset.download_url.strip()
        if not dl.startswith("http"):
            dl = f"{base}{'' if dl.startswith('/') else '/'}{dl}"
        candidates.append(_with_auth_query(dl, meta))

    return list(dict.fromkeys(candidates))


def build_presentation_source_urls(asset: ContentAsset, meta: SessionMeta) -> list[str]:
    """
    Return prioritized HTTPS URLs to fetch an original uploaded PowerPoint (.pptx / .ppt).
    Tries direct `/source/<filename>` and `/source/?download=true` first, then `download_url`.
    """
    base = f"https://{meta.host}"
    candidates: list[str] = []

    source_dir, file_name = _extract_source_dir_and_name(asset)
    if source_dir:
        encoded_name = urllib.parse.quote(file_name) if file_name else ""
        for dir_variant in (source_dir, _strip_account_prefix(source_dir)):
            if encoded_name:
                candidates.append(
                    _with_auth_query(f"{base}{dir_variant}{encoded_name}", meta, [("download", "true")])
                )
            candidates.append(
                _with_auth_query(f"{base}{dir_variant}", meta, [("download", "true")])
            )

    if asset.download_url:
        dl = asset.download_url.strip()
        if not dl.startswith("http"):
            dl = f"{base}{'' if dl.startswith('/') else '/'}{dl}"
        candidates.append(_with_auth_query(dl, meta))

    return list(dict.fromkeys(candidates))


def _unique_export_path(
    export_dir: str,
    raw_name: str,
    fallback_stem: str,
    valid_exts: tuple[str, ...],
    preferred_ext: str,
) -> str:
    """Build a non-colliding file path in `export_dir` preserving valid extensions."""
    os.makedirs(export_dir, exist_ok=True)
    cleaned = sanitize_filename(raw_name or fallback_stem)
    if cleaned.lower().endswith(valid_exts):
        stem, ext = os.path.splitext(cleaned)
    else:
        stem, ext = cleaned, preferred_ext
    stem = stem.strip(" .") or fallback_stem

    cand = os.path.join(export_dir, f"{stem}{ext}")
    if not os.path.exists(cand):
        return cand
    suffix = 2
    while True:
        cand = os.path.join(export_dir, f"{stem}_{suffix}{ext}")
        if not os.path.exists(cand):
            return cand
        suffix += 1


def _download_binary_with_form_follow(
    candidate_urls: list[str],
    magic_prefixes: tuple[bytes, ...],
    meta: SessionMeta,
    cancel_event: threading.Event | None = None,
) -> bytes | None:
    """
    Try candidate URLs in order, automatically following Adobe Connect `/system/download`
    HTML `downloadForm` auto-submit wrappers until a file matching `magic_prefixes` is returned.
    """
    base = f"https://{meta.host}"
    cj = http.cookiejar.CookieJar()

    for url in candidate_urls:
        try:
            data = _http_get_bytes(
                url,
                session_token=meta.session_token,
                cancel_event=cancel_event,
                cookie_jar=cj,
            )
            if any(data.startswith(sig) for sig in magic_prefixes):
                return data

            if b"downloadForm" in data:
                html_txt = data.decode("utf-8", errors="ignore")
                m_act = FORM_ACTION_RE.search(html_txt)
                if m_act:
                    act = m_act.group(1).strip()
                    if not act.startswith("http"):
                        act = f"{base}{'' if act.startswith('/') else '/'}{act}"
                    act_url = _with_auth_query(act, meta, [("download", "true")])
                    data2 = _http_get_bytes(
                        act_url,
                        session_token=meta.session_token,
                        cancel_event=cancel_event,
                        cookie_jar=cj,
                    )
                    if any(data2.startswith(sig) for sig in magic_prefixes):
                        return data2
        except AssetFetchCancelledError:
            raise
        except Exception:
            continue
    return None


def build_presenter_base_urls(asset: ContentAsset, meta: SessionMeta) -> list[str]:
    """Return prioritized base directories (ending in `/`) for a producer-hybrid PPTX."""
    base = f"https://{meta.host}"
    raw_paths = [asset.playback_file_html, asset.playback_output_path, asset.content_output_path]
    dirs: list[str] = []

    for rp in raw_paths:
        p = (rp or "").strip()
        if not p:
            continue
        if not p.startswith("/"):
            p = "/" + p
        if p.lower().endswith((".swf", ".htm", ".html")):
            p = p.rsplit("/", 1)[0] + "/"
        elif not p.endswith("/"):
            p = p + "/"
        for variant in (p, _strip_account_prefix(p)):
            dirs.append(f"{base}{variant}")

    return list(dict.fromkeys(dirs))


# ==========================================
# Adobe Presenter Project.js Parsers
# ==========================================

def _extract_balanced_block(text: str, open_brace_idx: int) -> tuple[str, int]:
    """Extract a `{ ... }` JS object slice starting at `open_brace_idx`, ignoring braces in strings."""
    depth = 0
    in_str: str | None = None
    escaped = False
    n = len(text)

    for i in range(open_brace_idx, n):
        ch = text[i]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue

        if ch in ("'", '"'):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx : i + 1], i + 1

    return text[open_brace_idx:], n


def _parse_projectdata_dy_slides(
    js_text: str,
    default_width: int = 960,
    default_height: int = 540,
    expected_slides: int = 0,
) -> dict[int, tuple[int, int, list[tuple[str, tuple[int, int, int, int] | None]]]]:
    """
    Parse Adobe Presenter 11 HTML5 `var projectdata = { dy256: {...}, dy258: {...}, ... }` format.
    Each `dy<N>` block (with N < 10000; N >= 10000 are master/layout slides) contains:
      - canvas size `de` x `df` (e.g. 960 x 540)
      - image table `pxi_: [{ca:10018, bu:1080, bv:730, ip_:'hash.jpg'}, ...]`
      - draw items with `bk:[{..., ca:10018, cb:[sx, sy, 0, 0, tx, ty]}]` and `bw:[x1, y1, x2, y2]`
    """
    if "pxi_" not in js_text or "projectdata" not in js_text:
        return {}

    dy_entries: list[tuple[int, str]] = []
    for m in re.finditer(r"(?:^|[,{\s])dy(\d+)\s*:\s*\{", js_text):
        dy_num = int(m.group(1))
        brace_idx = m.end() - 1
        block, _ = _extract_balanced_block(js_text, brace_idx)
        # Only keep blocks that actually define slide content (`pxi_` or `de:`)
        if "pxi_" in block or "de:" in block:
            dy_entries.append((dy_num, block))

    if not dy_entries:
        return {}

    # Filter out master/layout slides (dy10001+, dy20001+) when normal slides exist
    normal_slides = [(num, blk) for num, blk in dy_entries if num < 10000]
    selected_slides = normal_slides if normal_slides else dy_entries
    if expected_slides > 0 and len(selected_slides) > expected_slides:
        selected_slides = selected_slides[:expected_slides]

    pxi_item_re = re.compile(
        r"ca\s*:\s*(\d+)\s*,\s*bu\s*:\s*([0-9.]+)\s*,\s*bv\s*:\s*([0-9.]+)\s*,\s*ip_\s*:\s*['\"]([^'\"]+)['\"]"
    )
    # Match draw items with `ca` and `cb:[sx,sy,sh1,sh2,tx,ty]`
    draw_cb_re = re.compile(
        r"ca\s*:\s*(\d+)\s*,\s*cb\s*:\s*\[\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*\]"
    )
    # Fallback draw item with `bw:[x1,y1,x2,y2]` followed by `ca:<id>`
    draw_bw_re = re.compile(
        r"bw\s*:\s*\[\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*\][^{}]{0,120}?ca\s*:\s*(\d+)"
    )

    result: dict[int, tuple[int, int, list[tuple[str, tuple[int, int, int, int] | None]]]] = {}

    for slide_idx, (_dy_num, block) in enumerate(selected_slides):
        m_de = re.search(r"\bde\s*:\s*(\d+)", block)
        m_df = re.search(r"\bdf\s*:\s*(\d+)", block)
        sw = int(m_de.group(1)) if m_de else default_width
        sh = int(m_df.group(1)) if m_df else default_height

        pxi_map: dict[int, tuple[str, float, float]] = {}
        for pm in pxi_item_re.finditer(block):
            ca_id = int(pm.group(1))
            bu = float(pm.group(2))
            bv = float(pm.group(3))
            ip_name = pm.group(4).strip()
            if ip_name.lower() not in IGNORED_PRESENTER_IMAGES:
                pxi_map[ca_id] = (ip_name, bu, bv)

        layers: list[tuple[str, tuple[int, int, int, int] | None]] = []
        seen_layers: set[tuple[str, tuple[int, int, int, int] | None]] = set()

        # Primary: exact affine matrix `cb` gives pixel-accurate position & scale
        for dm in draw_cb_re.finditer(block):
            ca_id = int(dm.group(1))
            if ca_id not in pxi_map:
                continue
            ip_name, bu, bv = pxi_map[ca_id]
            sx = abs(float(dm.group(2)))
            sy = abs(float(dm.group(3)))
            tx = float(dm.group(6))
            ty = float(dm.group(7))
            w = max(1, int(round(bu * sx)))
            h = max(1, int(round(bv * sy)))
            box = (int(round(tx)), int(round(ty)), w, h)
            entry = (ip_name, box)
            if entry not in seen_layers:
                seen_layers.add(entry)
                layers.append(entry)

        # Secondary: bounding box `bw` if `cb` was absent
        if not layers:
            for bm in draw_bw_re.finditer(block):
                ca_id = int(bm.group(5))
                if ca_id not in pxi_map:
                    continue
                ip_name, _bu, _bv = pxi_map[ca_id]
                x1, y1, x2, y2 = (float(bm.group(i)) for i in (1, 2, 3, 4))
                w = max(1, int(round(x2 - x1)))
                h = max(1, int(round(y2 - y1)))
                box = (int(round(x1)), int(round(y1)), w, h)
                entry = (ip_name, box)
                if entry not in seen_layers:
                    seen_layers.add(entry)
                    layers.append(entry)

        # Last fallback within slide: use pxi_ entries directly
        if not layers and pxi_map:
            for ip_name, _bu, _bv in pxi_map.values():
                layers.append((ip_name, None))

        if layers:
            result[slide_idx] = (sw, sh, layers)

    return result


def _extract_json_object_from_js(js_text: str) -> dict[str, Any] | None:
    """Attempt to extract a top-level JSON object from Adobe Presenter/Captivate Project.js."""
    stripped = js_text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    first_brace = stripped.find("{")
    last_brace = stripped.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidate = stripped[first_brace : last_brace + 1]
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _parse_box(obj: dict[str, Any]) -> tuple[int, int, int, int] | None:
    """Extract (x, y, w, h) bounding box from a Captivate/Presenter layer dict if present."""
    b = obj.get("b")
    if isinstance(b, list) and len(b) == 4 and all(isinstance(v, (int, float)) for v in b):
        x1, y1, x2, y2 = (int(round(v)) for v in b)
        if x2 > x1 and y2 > y1:
            return (x1, y1, x2 - x1, y2 - y1)
    if all(isinstance(obj.get(k), (int, float)) for k in ("x", "y", "w", "h")):
        w = int(round(obj["w"]))
        h = int(round(obj["h"]))
        if w > 0 and h > 0:
            return (int(round(obj["x"])), int(round(obj["y"])), w, h)
    return None


def _collect_ha_images_from_obj(obj: Any) -> list[tuple[str, tuple[int, int, int, int] | None]]:
    """Recursively collect (image_filename, optional_box) references to ha/*.png|jpg."""
    found: list[tuple[str, tuple[int, int, int, int] | None]] = []
    seen_names: set[str] = set()

    def _walk(node: Any, parent_box: tuple[int, int, int, int] | None = None) -> None:
        if isinstance(node, str):
            for m in HA_IMAGE_RE.finditer(node):
                fn = m.group(1)
                if fn.lower() in IGNORED_PRESENTER_IMAGES or fn in seen_names:
                    continue
                seen_names.add(fn)
                found.append((fn, parent_box))
        elif isinstance(node, dict):
            box = _parse_box(node) or parent_box
            priority_keys = ("bg", "background", "ip", "img", "src", "image")
            for k in priority_keys:
                if k in node:
                    _walk(node[k], box)
            for k, v in node.items():
                if k not in priority_keys:
                    _walk(v, box)
        elif isinstance(node, list):
            for item in node:
                _walk(item, parent_box)

    _walk(obj)
    return found


def parse_presenter_project_js(
    js_text: str,
    default_width: int = 960,
    default_height: int = 540,
    expected_slides: int = 0,
) -> dict[int, tuple[int, int, list[tuple[str, tuple[int, int, int, int] | None]]]]:
    """
    Parse Adobe Presenter HTML5 `data/html/Project.js` into a mapping:
      slide_index (0-based) -> (width, height, [(image_filename, optional_box), ...])

    Supports:
      1. Adobe Presenter 11 `var projectdata = { dy256: { pxi_:[...], bk:[{ca, cb}] } }`
      2. Structured Captivate/Presenter JSON (`cp.D` with `Slide<N>` or `slides` list)
      3. Regex fallback grouping `Slide<N>` sections and `ha/<hash>.jpg|png` assets.
    """
    # Format 1: Adobe Presenter 11 `projectdata` with `dy<N>` + `pxi_`
    dy_parsed = _parse_projectdata_dy_slides(
        js_text,
        default_width=default_width,
        default_height=default_height,
        expected_slides=expected_slides,
    )
    if dy_parsed:
        return dy_parsed

    result: dict[int, tuple[int, int, list[tuple[str, tuple[int, int, int, int] | None]]]] = {}
    parsed = _extract_json_object_from_js(js_text)

    if isinstance(parsed, dict):
        proj = parsed.get("project") if isinstance(parsed.get("project"), dict) else {}
        sw = int(proj.get("sw") or proj.get("w") or default_width)
        sh = int(proj.get("sh") or proj.get("h") or default_height)

        slides_list = parsed.get("slides") or proj.get("slides")
        if isinstance(slides_list, list) and slides_list:
            for idx, slide_obj in enumerate(slides_list):
                if isinstance(slide_obj, str) and slide_obj in parsed:
                    slide_obj = parsed[slide_obj]
                imgs = _collect_ha_images_from_obj(slide_obj)
                if imgs:
                    result[idx] = (sw, sh, imgs)

        if not result:
            slide_keys = [
                k for k in parsed.keys()
                if re.match(r"^Slide\d+$", str(k), re.IGNORECASE)
            ]

            def _slide_sort_key(k: str) -> int:
                obj = parsed.get(k)
                if isinstance(obj, dict):
                    for field in ("si", "index", "slideNumber", "id"):
                        if isinstance(obj.get(field), (int, float)):
                            return int(obj[field])
                m = re.search(r"(\d+)$", k)
                return int(m.group(1)) if m else 0

            slide_keys.sort(key=_slide_sort_key)
            for idx, sk in enumerate(slide_keys):
                sobj = parsed[sk]
                imgs = _collect_ha_images_from_obj(sobj)
                if isinstance(sobj, dict):
                    for list_key in ("si", "items", "c", "children"):
                        refs = sobj.get(list_key)
                        if isinstance(refs, list):
                            for ref in refs:
                                ref_name = (
                                    ref.get("n")
                                    if isinstance(ref, dict)
                                    else (ref if isinstance(ref, str) else None)
                                )
                                if ref_name and ref_name in parsed:
                                    for fn, bx in _collect_ha_images_from_obj(parsed[ref_name]):
                                        if all(existing[0] != fn for existing in imgs):
                                            imgs.append((fn, bx))
                if imgs:
                    result[idx] = (sw, sh, imgs)

    if not result:
        slide_markers = list(re.finditer(r'["\']?(Slide\d+)["\']?\s*[:=]', js_text))
        if slide_markers:
            for idx, m in enumerate(slide_markers):
                start = m.start()
                end = slide_markers[idx + 1].start() if idx + 1 < len(slide_markers) else len(js_text)
                chunk = js_text[start:end]
                imgs_r: list[tuple[str, tuple[int, int, int, int] | None]] = []
                seen_r: set[str] = set()
                for im in HA_IMAGE_RE.finditer(chunk):
                    fn = im.group(1)
                    if fn.lower() in IGNORED_PRESENTER_IMAGES or fn in seen_r:
                        continue
                    seen_r.add(fn)
                    imgs_r.append((fn, None))
                if imgs_r:
                    result[len(result)] = (default_width, default_height, imgs_r)

    return result


# ==========================================
# High-Level Fetchers
# ==========================================

def fetch_pdf_asset(
    asset: ContentAsset,
    meta: SessionMeta,
    assets_dir: str,
    export_dir: str | None = None,
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
    cache_assets_dir: str | None = None,
) -> str | None:
    """Download a PDF presentation asset and optionally copy it to export_dir."""
    os.makedirs(assets_dir, exist_ok=True)
    safe_ct = re.sub(r"[^A-Za-z0-9_.-]", "_", str(asset.ct_id))
    dest_path = os.path.join(assets_dir, f"ct_{safe_ct}.pdf")

    lookup_paths = [dest_path]
    if cache_assets_dir:
        cached_cand = os.path.join(cache_assets_dir, f"ct_{safe_ct}.pdf")
        if cached_cand != dest_path:
            lookup_paths.insert(0, cached_cand)

    for existing_cand in lookup_paths:
        if os.path.isfile(existing_cand) and os.path.getsize(existing_cand) > len(PDF_MAGIC):
            try:
                with open(existing_cand, "rb") as existing_f:
                    if existing_f.read(len(PDF_MAGIC)) == PDF_MAGIC:
                        asset.local_source_path = existing_cand
                        if export_dir:
                            dst_exp = _unique_export_path(
                                export_dir, asset.name, f"document_{safe_ct}", (".pdf",), ".pdf"
                            )
                            shutil.copy2(existing_cand, dst_exp)
                        return existing_cand
            except OSError:
                pass

    data = _download_binary_with_form_follow(
        build_pdf_candidate_urls(asset, meta),
        (PDF_MAGIC,),
        meta,
        cancel_event=cancel_event,
    )
    if data is not None:
        with open(dest_path, "wb") as f:
            f.write(data)
        asset.local_source_path = dest_path
        size_mb = len(data) / (1024 * 1024)
        if log_fn:
            log_fn(f"[+] Downloaded PDF '{asset.name or asset.ct_id}' ({size_mb:.2f} MB)")
        if export_dir:
            dst_exp = _unique_export_path(
                export_dir, asset.name, f"document_{safe_ct}", (".pdf",), ".pdf"
            )
            shutil.copy2(dest_path, dst_exp)
        return dest_path

    if log_fn:
        log_fn(f"[-] Could not download PDF asset ctID={asset.ct_id} ('{asset.name}').")
    return None


def fetch_presenter_hybrid_asset(
    asset: ContentAsset,
    meta: SessionMeta,
    assets_dir: str,
    needed_indices: set[int] | None = None,
    export_dir: str | None = None,
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict[int, PresenterSlideAsset]:
    """Download Project.js and required slide images for a producer-hybrid PPTX."""
    safe_ct = re.sub(r"[^A-Za-z0-9_.-]", "_", str(asset.ct_id))
    ct_dir = os.path.join(assets_dir, f"ct_{safe_ct}")
    res_dir = os.path.join(ct_dir, "resources")
    os.makedirs(res_dir, exist_ok=True)
    cj = http.cookiejar.CookieJar()

    project_js_text = ""
    working_base = ""

    for base_url in build_presenter_base_urls(asset, meta):
        for proj_url in (
            _with_auth_query(f"{base_url}data/html/Project.js", meta),
            f"{base_url}data/html/Project.js",
        ):
            try:
                raw = _http_get_bytes(
                    proj_url,
                    session_token=meta.session_token,
                    cancel_event=cancel_event,
                    cookie_jar=cj,
                )
                text = raw.decode("utf-8", errors="ignore")
                if "pxi_" in text or "projectdata" in text or "ha/" in text or "Slide" in text:
                    project_js_text = text
                    working_base = base_url
                    with open(os.path.join(ct_dir, "Project.js"), "w", encoding="utf-8") as pf:
                        pf.write(text)
                    break
            except AssetFetchCancelledError:
                raise
            except Exception:
                continue
        if project_js_text:
            break

    if not project_js_text:
        if log_fn:
            log_fn(f"[-] Could not fetch Project.js for PPTX ctID={asset.ct_id} ('{asset.name}').")
        return {}

    parsed_slides = parse_presenter_project_js(
        project_js_text,
        default_width=asset.width or 960,
        default_height=asset.height or 540,
        expected_slides=asset.total_slides,
    )
    if log_fn:
        log_fn(
            f"[+] Parsed PPTX '{asset.name or asset.ct_id}': "
            f"{len(parsed_slides)} slide definition(s) found."
        )

    out_slides: dict[int, PresenterSlideAsset] = {}
    for slide_idx, (sw, sh, layers) in parsed_slides.items():
        if needed_indices is not None and slide_idx not in needed_indices:
            continue
        local_paths: list[str] = []
        boxes: list[tuple[int, int, int, int] | None] = []
        for fn, box in layers:
            safe_fn = sanitize_filename(os.path.basename(fn))
            if not safe_fn or safe_fn == "output_video":
                continue
            ext_orig = os.path.splitext(fn)[1]
            if ext_orig and not safe_fn.lower().endswith(ext_orig.lower()):
                safe_fn += ext_orig
            local_img = os.path.join(res_dir, safe_fn)
            if not os.path.exists(local_img):
                rel_res = fn.lstrip("/")
                img_url = _with_auth_query(
                    f"{working_base}data/resources/ha/{urllib.parse.quote(os.path.basename(rel_res))}",
                    meta,
                )
                try:
                    raw_img = _http_get_bytes(
                        img_url,
                        session_token=meta.session_token,
                        cancel_event=cancel_event,
                        cookie_jar=cj,
                    )
                    if any(raw_img.startswith(sig) for sig in IMAGE_MAGICS):
                        with open(local_img, "wb") as imf:
                            imf.write(raw_img)
                except AssetFetchCancelledError:
                    raise
                except Exception:
                    continue
            if os.path.exists(local_img):
                local_paths.append(local_img)
                boxes.append(box)

        if local_paths:
            out_slides[slide_idx] = PresenterSlideAsset(
                slide_index=slide_idx,
                width=sw,
                height=sh,
                image_paths=local_paths,
                layer_boxes=boxes,
            )

    if export_dir and (asset.download_url or asset.content_output_path):
        raw_ppt = _download_binary_with_form_follow(
            build_presentation_source_urls(asset, meta),
            PPT_MAGICS,
            meta,
            cancel_event=cancel_event,
        )
        if raw_ppt is not None:
            pref_ext = ".ppt" if raw_ppt.startswith(PPT_OLE2_MAGIC) else ".pptx"
            dst_ppt = _unique_export_path(
                export_dir,
                asset.name,
                f"presentation_{safe_ct}",
                (".pptx", ".ppt", ".ppsx", ".pps", ".pptm"),
                pref_ext,
            )
            with open(dst_ppt, "wb") as pf:
                pf.write(raw_ppt)

    return out_slides


def fetch_session_assets(
    contents: dict[str, ContentAsset],
    meta: SessionMeta,
    work_dir: str,
    needed_pages_by_ct: dict[str, set[int]] | None = None,
    export_dir: str | None = None,
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
    cache_assets_dir: str | None = None,
) -> FetchedAssets:
    """Download all PDF and PowerPoint assets needed for rendering the slide timeline."""
    assets_dir = os.path.join(work_dir, "assets")
    fetched = FetchedAssets()

    target_ct_ids = list(needed_pages_by_ct.keys()) if needed_pages_by_ct is not None else list(contents.keys())

    for ct_id in target_ct_ids:
        if cancel_event and cancel_event.is_set():
            raise AssetFetchCancelledError("Cancelled by user.")
        asset = contents.get(ct_id)
        if asset is None:
            continue

        ctype = (asset.content_type or "").lower()
        if ctype == "pdf2swf" or asset.name.lower().endswith(".pdf"):
            pdf_path = fetch_pdf_asset(
                asset,
                meta,
                assets_dir,
                export_dir=export_dir,
                cancel_event=cancel_event,
                log_fn=log_fn,
                cache_assets_dir=cache_assets_dir,
            )
            if pdf_path:
                fetched.pdf_paths[ct_id] = pdf_path
        elif ctype == "producer-hybrid" or asset.name.lower().endswith((".ppt", ".pptx")):
            needed = needed_pages_by_ct.get(ct_id) if needed_pages_by_ct else None
            slides = fetch_presenter_hybrid_asset(
                asset,
                meta,
                assets_dir,
                needed_indices=needed,
                export_dir=export_dir,
                cancel_event=cancel_event,
                log_fn=log_fn,
            )
            if slides:
                fetched.presenter_slides[ct_id] = slides

    if export_dir and os.path.isdir(export_dir):
        fetched.exported_files = sorted(
            os.path.join(export_dir, fn) for fn in os.listdir(export_dir)
        )

    return fetched
