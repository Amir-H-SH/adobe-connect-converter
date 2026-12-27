"""Download presentation assets (PDFs and Adobe Presenter HTML5 slides) for Adobe Connect."""

from __future__ import annotations

import json
import os
import re
import shutil
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .models import ContentAsset, FetchedAssets, PresenterSlideAsset, SessionMeta
from .url_parser import sanitize_filename

PDF_MAGIC = b"%PDF-"
IGNORED_PRESENTER_IMAGES = {
    "slidetemp.png",
    "desktop.png",
    "common.png",
    "pn_html5_player_spinner.gif",
    "spinner_800x600px_light.gif",
}
HA_IMAGE_RE = re.compile(r"(?:data/resources/)?ha/([A-Za-z0-9_.-]+\.(?:png|jpe?g))", re.IGNORECASE)


class AssetFetchCancelledError(Exception):
    """Raised when the user cancels an asset download."""


def _make_ssl_context(verify: bool = True) -> ssl.SSLContext:
    if verify:
        return ssl.create_default_context()
    return ssl._create_unverified_context()


def _http_get_bytes(
    url: str,
    session_token: str = "",
    timeout: int = 30,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Download raw bytes from an HTTPS URL with Adobe Connect session cookie support."""
    if cancel_event and cancel_event.is_set():
        raise AssetFetchCancelledError("Cancelled by user.")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
    }
    if session_token:
        headers["Cookie"] = f"BREEZESESSION={session_token}"

    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout, context=_make_ssl_context(True))
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            resp = urllib.request.urlopen(req, timeout=timeout, context=_make_ssl_context(False))
        else:
            raise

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


def build_pdf_candidate_urls(asset: ContentAsset, meta: SessionMeta) -> list[str]:
    """Return prioritized HTTPS URLs to fetch a PDF presentation."""
    base = f"https://{meta.host}"
    ticket_q = f"pdfhtmlclientrecording=true&ticket={urllib.parse.quote(meta.ticket)}" if meta.ticket else "pdfhtmlclientrecording=true"

    candidates: list[str] = []
    for raw_dir in (asset.playback_output_path, asset.content_output_path):
        d = (raw_dir or "").strip()
        if not d:
            continue
        if not d.startswith("/"):
            d = "/" + d
        if not d.endswith("/"):
            d = d + "/"
        for path_variant in (d, _strip_account_prefix(d)):
            candidates.append(f"{base}{path_variant}connect.pdf?{ticket_q}")
            candidates.append(f"{base}{path_variant}connect.pdf")

    if asset.download_url:
        dl = asset.download_url.strip()
        if not dl.startswith("http"):
            dl = f"{base}{'' if dl.startswith('/') else '/'}{dl}"
        if meta.ticket and "ticket=" not in dl.lower():
            sep = "&" if "?" in dl else "?"
            candidates.append(f"{dl}{sep}ticket={urllib.parse.quote(meta.ticket)}")
        candidates.append(dl)

    return list(dict.fromkeys(candidates))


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


def _extract_json_object_from_js(js_text: str) -> dict[str, Any] | None:
    """Attempt to extract a top-level JSON object from Adobe Presenter Project.js."""
    stripped = js_text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    # Common wrapper: `cp.D = {...};` or `var prData = {...};`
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
    """Extract (x, y, w, h) bounding box from a Presenter/Captivate layer dict if present."""
    b = obj.get("b")
    if isinstance(b, list) and len(b) == 4 and all(isinstance(v, (int, float)) for v in b):
        # Captivate/Presenter `b` is [x1, y1, x2, y2]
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
            # Prioritize background (`bg` / `ip` / `src`) before child items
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
      1. Structured Captivate/Presenter JSON (`cp.D` with `project.sh/sw` and `Slide\d+` or `slides` list)
      2. Regex fallback grouping `Slide\d+` sections and `ha/<hash>.jpg|png` assets.
    """
    result: dict[int, tuple[int, int, list[tuple[str, tuple[int, int, int, int] | None]]]] = {}
    parsed = _extract_json_object_from_js(js_text)

    if isinstance(parsed, dict):
        proj = parsed.get("project") if isinstance(parsed.get("project"), dict) else {}
        sw = int(proj.get("sw") or proj.get("w") or default_width)
        sh = int(proj.get("sh") or proj.get("h") or default_height)

        # Format A: `slides` list of slide objects
        slides_list = parsed.get("slides") or proj.get("slides")
        if isinstance(slides_list, list) and slides_list:
            for idx, slide_obj in enumerate(slides_list):
                if isinstance(slide_obj, str) and slide_obj in parsed:
                    slide_obj = parsed[slide_obj]
                imgs = _collect_ha_images_from_obj(slide_obj)
                if imgs:
                    result[idx] = (sw, sh, imgs)

        # Format B: Top-level `Slide<N>` keys (Adobe Presenter / Captivate `cp.D` format)
        if not result:
            slide_keys = [
                k for k in parsed.keys()
                if re.match(r"^Slide\d+$", str(k), re.IGNORECASE)
            ]
            # Sort by numeric slide id or explicit `id` / `si` / `index`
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
                # Also resolve child item references listed in `si` / `items` pointing to top-level keys
                if isinstance(sobj, dict):
                    for list_key in ("si", "items", "c", "children"):
                        refs = sobj.get(list_key)
                        if isinstance(refs, list):
                            for ref in refs:
                                ref_name = ref.get("n") if isinstance(ref, dict) else (ref if isinstance(ref, str) else None)
                                if ref_name and ref_name in parsed:
                                    for fn, bx in _collect_ha_images_from_obj(parsed[ref_name]):
                                        if all(existing[0] != fn for existing in imgs):
                                            imgs.append((fn, bx))
                if imgs:
                    result[idx] = (sw, sh, imgs)

    # Format C: Regex fallback when Project.js is non-JSON JavaScript
    if not result:
        slide_markers = list(re.finditer(r'["\']?(Slide\d+)["\']?\s*[:=]', js_text))
        if slide_markers:
            for idx, m in enumerate(slide_markers):
                start = m.start()
                end = slide_markers[idx + 1].start() if idx + 1 < len(slide_markers) else len(js_text)
                chunk = js_text[start:end]
                imgs: list[tuple[str, tuple[int, int, int, int] | None]] = []
                seen: set[str] = set()
                for im in HA_IMAGE_RE.finditer(chunk):
                    fn = im.group(1)
                    if fn.lower() in IGNORED_PRESENTER_IMAGES or fn in seen:
                        continue
                    seen.add(fn)
                    imgs.append((fn, None))
                if imgs:
                    result[len(result)] = (default_width, default_height, imgs)

    # Last-resort fallback: if we know expected_slides and found individual JPG backgrounds
    if not result:
        jpgs = []
        seen_j: set[str] = set()
        for im in HA_IMAGE_RE.finditer(js_text):
            fn = im.group(1)
            if fn.lower() in IGNORED_PRESENTER_IMAGES or fn in seen_j:
                continue
            seen_j.add(fn)
            if fn.lower().endswith((".jpg", ".jpeg")):
                jpgs.append(fn)
        for idx, fn in enumerate(jpgs[: expected_slides or len(jpgs)]):
            result[idx] = (default_width, default_height, [(fn, None)])

    return result


def fetch_pdf_asset(
    asset: ContentAsset,
    meta: SessionMeta,
    assets_dir: str,
    export_dir: str | None = None,
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> str | None:
    """Download a PDF presentation asset and optionally copy it to export_dir."""
    os.makedirs(assets_dir, exist_ok=True)
    dest_path = os.path.join(assets_dir, f"ct_{asset.ct_id}.pdf")

    for url in build_pdf_candidate_urls(asset, meta):
        try:
            data = _http_get_bytes(url, session_token=meta.session_token, cancel_event=cancel_event)
            if data.startswith(PDF_MAGIC):
                with open(dest_path, "wb") as f:
                    f.write(data)
                asset.local_source_path = dest_path
                size_mb = len(data) / (1024 * 1024)
                if log_fn:
                    log_fn(f"[+] Downloaded PDF '{asset.name or asset.ct_id}' ({size_mb:.2f} MB)")
                if export_dir:
                    os.makedirs(export_dir, exist_ok=True)
                    nice_name = sanitize_filename(asset.name or f"document_{asset.ct_id}")
                    if not nice_name.lower().endswith(".pdf"):
                        nice_name += ".pdf"
                    shutil.copy2(dest_path, os.path.join(export_dir, nice_name))
                return dest_path
        except AssetFetchCancelledError:
            raise
        except Exception:
            continue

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
    ct_dir = os.path.join(assets_dir, f"ct_{asset.ct_id}")
    res_dir = os.path.join(ct_dir, "resources")
    os.makedirs(res_dir, exist_ok=True)

    project_js_text = ""
    working_base = ""
    ticket_suffix = f"?ticket={urllib.parse.quote(meta.ticket)}" if meta.ticket else ""

    for base_url in build_presenter_base_urls(asset, meta):
        for suffix in (ticket_suffix, ""):
            proj_url = f"{base_url}data/html/Project.js{suffix}"
            try:
                raw = _http_get_bytes(proj_url, session_token=meta.session_token, cancel_event=cancel_event)
                text = raw.decode("utf-8", errors="ignore")
                if "ha/" in text or "Slide" in text or "slides" in text:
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
            local_img = os.path.join(res_dir, fn)
            if not os.path.exists(local_img):
                img_url = f"{working_base}data/resources/ha/{urllib.parse.quote(fn)}{ticket_suffix}"
                try:
                    raw_img = _http_get_bytes(
                        img_url, session_token=meta.session_token, cancel_event=cancel_event
                    )
                    if len(raw_img) > 64:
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

    # Optionally export original .pptx if download_url exists
    if export_dir and asset.download_url:
        try:
            base = f"https://{meta.host}"
            dl = asset.download_url
            if not dl.startswith("http"):
                dl = f"{base}{'' if dl.startswith('/') else '/'}{dl}"
            raw_pptx = _http_get_bytes(dl, session_token=meta.session_token, cancel_event=cancel_event)
            if raw_pptx.startswith(b"PK\x03\x04"):
                os.makedirs(export_dir, exist_ok=True)
                nice_name = sanitize_filename(asset.name or f"presentation_{asset.ct_id}")
                if not nice_name.lower().endswith(".pptx"):
                    nice_name += ".pptx"
                with open(os.path.join(export_dir, nice_name), "wb") as pf:
                    pf.write(raw_pptx)
        except AssetFetchCancelledError:
            raise
        except Exception:
            pass

    return out_slides


def fetch_session_assets(
    contents: dict[str, ContentAsset],
    meta: SessionMeta,
    work_dir: str,
    needed_pages_by_ct: dict[str, set[int]] | None = None,
    export_dir: str | None = None,
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> FetchedAssets:
    """
    Download all PDF and PowerPoint assets needed for rendering the slide timeline.

    Args:
        contents: Mapping `ct_id -> ContentAsset` from manifest/timeline.
        meta: SessionMeta providing host, ticket, and session cookie.
        work_dir: Working folder where temporary asset files are stored.
        needed_pages_by_ct: If provided, only fetches `ct_id`s present in this dict
                            (and for PPTX, only slide indices in the corresponding set).
        export_dir: Optional user-visible folder where original PDFs/PPTXs are copied.
    """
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
