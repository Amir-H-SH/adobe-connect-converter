"""Render PDF pages, PowerPoint slides, and Whiteboard annotations to video frames for FFmpeg."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import html
import json
import math
import os
import re
import threading
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

try:
    import pypdfium2 as pdfium
    HAS_PDFIUM = True
except ImportError:
    pdfium = None
    HAS_PDFIUM = False

from .bidi_ui import format_ui_text, has_rtl_chars
from .models import FetchedAssets, PresenterSlideAsset, SlideSegment

HTML_TAG_RE = re.compile(r"<[^>]+>")
HTML_BR_RE = re.compile(r"<(?:br\s*/?|/p\s*>\s*<p\b[^>]*|/div\s*>\s*<div\b[^>]*)>", re.IGNORECASE)
HTML_FONT_SIZE_RE = re.compile(r'\bsize=["\']?(\d+)["\']?', re.IGNORECASE)
MAX_BASE_PAGE_CACHE = 24

_UNICODE_FONT_CANDIDATES = (
    # Windows
    "C:/Windows/Fonts/tahoma.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    # Linux (Ubuntu/Debian/Fedora/Arch)
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    # macOS
    "/System/Library/Fonts/Supplemental/Tahoma.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
)


def _load_whiteboard_font(px_size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    size = max(10, int(px_size))
    for cand in _UNICODE_FONT_CANDIDATES:
        if os.path.isfile(cand):
            try:
                return ImageFont.truetype(cand, size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _extract_whiteboard_text(raw_html: str) -> tuple[str, int]:
    """Convert Adobe Connect whiteboard `htmlText` into clean unescaped multi-line text and point size."""
    if not raw_html:
        return "", 16
    font_pt = 16
    m_sz = HTML_FONT_SIZE_RE.search(raw_html)
    if m_sz:
        try:
            parsed_sz = int(m_sz.group(1))
            if 6 <= parsed_sz <= 144:
                font_pt = parsed_sz
        except ValueError:
            pass
    with_newlines = HTML_BR_RE.sub("\n", raw_html)
    stripped = html.unescape(HTML_TAG_RE.sub("", with_newlines))
    lines = [ln.strip() for ln in stripped.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln).strip()
    return cleaned, font_pt


class SlideRenderCancelledError(Exception):
    """Raised when the user cancels slide rendering."""


def fit_image_to_canvas_with_box(
    img: Image.Image,
    width: int,
    height: int,
    bg_color: tuple[int, int, int] = (0, 0, 0),
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """
    Resize an image preserving aspect ratio and center it on an RGB canvas.

    Returns:
        (canvas_rgb, (offset_x, offset_y, fitted_w, fitted_h))
    """
    if img.mode == "RGBA":
        white_bg = Image.new("RGB", img.size, (255, 255, 255))
        white_bg.paste(img, mask=img.split()[3])
        src = white_bg
    elif img.mode != "RGB":
        src = img.convert("RGB")
    else:
        src = img

    src_w, src_h = src.size
    if src_w <= 0 or src_h <= 0:
        return Image.new("RGB", (width, height), bg_color), (0, 0, width, height)

    scale = min(width / src_w, height / src_h)
    new_w = max(1, int(round(src_w * scale)))
    new_h = max(1, int(round(src_h * scale)))

    resized = src.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (width, height), bg_color)
    offset_x = (width - new_w) // 2
    offset_y = (height - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y))
    return canvas, (offset_x, offset_y, new_w, new_h)


def fit_image_to_canvas(
    img: Image.Image,
    width: int,
    height: int,
    bg_color: tuple[int, int, int] = (0, 0, 0),
) -> Image.Image:
    canvas, _box = fit_image_to_canvas_with_box(img, width, height, bg_color=bg_color)
    return canvas


def render_pdf_page_from_doc_with_meta(
    doc,
    page_index: int,
    width: int,
    height: int,
    rotation: int = 0,
) -> tuple[Image.Image, tuple[int, int, int, int], tuple[float, float]]:
    """Render one page from an open pypdfium2.PdfDocument returning (canvas, content_box, (pw, ph))."""
    total_pages = len(doc)
    if total_pages <= 0:
        return Image.new("RGB", (width, height), (0, 0, 0)), (0, 0, width, height), (float(width), float(height))

    clamped_idx = max(0, min(page_index, total_pages - 1))
    page = doc[clamped_idx]
    try:
        pw, ph = page.get_size()
        if rotation % 180 == 90:
            pw, ph = ph, pw
        if pw > 0 and ph > 0:
            scale = min(width / pw, height / ph)
            scale = max(0.5, min(scale, 3.0))
        else:
            scale = 1.5
            pw, ph = float(width), float(height)
        bitmap = page.render(scale=scale, rotation=rotation % 360)
        pil_img = bitmap.to_pil()
        try:
            canvas, box = fit_image_to_canvas_with_box(pil_img, width, height)
            return canvas, box, (float(pw), float(ph))
        finally:
            pil_img.close()
    finally:
        page.close()


def render_pdf_page_from_doc(
    doc,
    page_index: int,
    width: int,
    height: int,
    rotation: int = 0,
) -> Image.Image:
    canvas, _box, _native = render_pdf_page_from_doc_with_meta(doc, page_index, width, height, rotation)
    return canvas


def render_presenter_slide_with_meta(
    slide_asset: PresenterSlideAsset,
    width: int,
    height: int,
) -> tuple[Image.Image, tuple[int, int, int, int], tuple[float, float]]:
    """Compose a producer-hybrid PowerPoint slide returning (canvas, content_box, (base_w, base_h))."""
    base_w = max(1, slide_asset.width or width)
    base_h = max(1, slide_asset.height or height)

    if not slide_asset.image_paths:
        return Image.new("RGB", (width, height), (0, 0, 0)), (0, 0, width, height), (float(base_w), float(base_h))

    if len(slide_asset.image_paths) == 1:
        box0 = slide_asset.layer_boxes[0] if slide_asset.layer_boxes else None
        if box0 is None or box0 == (0, 0, base_w, base_h):
            try:
                with Image.open(slide_asset.image_paths[0]) as im:
                    if im.size == (base_w, base_h) and im.mode == "RGB":
                        canvas, box = fit_image_to_canvas_with_box(im, width, height)
                        return canvas, box, (float(base_w), float(base_h))
            except Exception:
                pass

    composed = Image.new("RGBA", (base_w, base_h), (255, 255, 255, 255))

    def _blend_layer(canvas_rgba: Image.Image, layer_rgba: Image.Image, bx: int, by: int) -> None:
        cw, ch = canvas_rgba.size
        lw, lh = layer_rgba.size
        src_x0 = max(0, -bx)
        src_y0 = max(0, -by)
        dst_x0 = max(0, bx)
        dst_y0 = max(0, by)
        copy_w = min(lw - src_x0, cw - dst_x0)
        copy_h = min(lh - src_y0, ch - dst_y0)
        if copy_w <= 0 or copy_h <= 0:
            return
        cropped = layer_rgba.crop((src_x0, src_y0, src_x0 + copy_w, src_y0 + copy_h))
        canvas_rgba.alpha_composite(cropped, dest=(dst_x0, dst_y0))

    for idx, img_path in enumerate(slide_asset.image_paths):
        box = slide_asset.layer_boxes[idx] if idx < len(slide_asset.layer_boxes) else None
        try:
            with Image.open(img_path) as raw:
                layer = raw.convert("RGBA")
                if box is not None:
                    bx, by, bw, bh = box
                    if bw > 0 and bh > 0:
                        if layer.size != (bw, bh):
                            layer = layer.resize((bw, bh), Image.Resampling.LANCZOS)
                        _blend_layer(composed, layer, bx, by)
                        continue
                if layer.size != (base_w, base_h):
                    if idx == 0:
                        layer = layer.resize((base_w, base_h), Image.Resampling.LANCZOS)
                        composed.alpha_composite(layer, dest=(0, 0))
                    else:
                        scale = min(base_w / layer.width, base_h / layer.height)
                        nw = max(1, int(round(layer.width * scale)))
                        nh = max(1, int(round(layer.height * scale)))
                        layer = layer.resize((nw, nh), Image.Resampling.LANCZOS)
                        composed.alpha_composite(layer, dest=((base_w - nw) // 2, (base_h - nh) // 2))
                else:
                    composed.alpha_composite(layer, dest=(0, 0))
        except Exception:
            continue

    try:
        canvas, cbox = fit_image_to_canvas_with_box(composed, width, height)
        return canvas, cbox, (float(base_w), float(base_h))
    finally:
        composed.close()


def render_presenter_slide(
    slide_asset: PresenterSlideAsset,
    width: int,
    height: int,
) -> Image.Image:
    canvas, _box, _native = render_presenter_slide_with_meta(slide_asset, width, height)
    return canvas


def _int_to_rgba(color_val: Any, alpha_val: Any = 1.0) -> tuple[int, int, int, int]:
    """Convert Adobe Connect 24-bit integer color (0xRRGGBB) + float alpha to RGBA tuple."""
    try:
        col = int(float(color_val or 0)) & 0xFFFFFF
    except (TypeError, ValueError):
        col = 0
    try:
        a_f = max(0.0, min(1.0, float(alpha_val if alpha_val is not None else 1.0)))
    except (TypeError, ValueError):
        a_f = 1.0
    return ((col >> 16) & 0xFF, (col >> 8) & 0xFF, col & 0xFF, int(round(a_f * 255)))


def draw_whiteboard_overlay(
    base_rgb: Image.Image,
    shapes: list[dict[str, Any]],
    content_box: tuple[int, int, int, int],
    native_size: tuple[float, float],
    supersample: int = 2,
) -> Image.Image:
    """
    Composite Adobe Connect whiteboard shapes (`set_WB_So_*`) onto a copy of `base_rgb`
    using supersampled anti-aliasing (SSAA) for smooth, crisp handwriting and vector shapes.

    Coordinates in Adobe Connect whiteboard shapes are in native whiteboard units
    `(0..nat_w, 0..nat_h)` with `pts` normalized inside each shape's `(x, y, width, height)`.
    """
    if not shapes:
        return base_rgb.copy()

    ox, oy, cw, ch = content_box
    nat_w, nat_h = native_size
    if nat_w <= 0 or nat_h <= 0:
        nat_w, nat_h = float(cw), float(ch)

    scale_x = cw / nat_w
    scale_y = ch / nat_h
    avg_scale = (scale_x + scale_y) / 2.0

    # Render only the content region at 2x (or 3x on smaller canvases) and downsample with LANCZOS
    # so strokes have smooth anti-aliased edges without allocating huge full-frame buffers.
    ss = max(1, int(supersample))
    if cw * ss > 3840 or ch * ss > 2160:
        ss = 2 if (cw * 2 <= 3840 and ch * 2 <= 2160) else 1

    # Coordinates local to the content_box, multiplied by `ss`
    def _to_ss(nx: float, ny: float) -> tuple[float, float]:
        return (nx * scale_x * ss, ny * scale_y * ss)

    ov_w = max(1, cw * ss)
    ov_h = max(1, ch * ss)
    overlay_hi = Image.new("RGBA", (ov_w, ov_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay_hi)
    has_drawn = False

    def _composite_clipped(
        bounds: tuple[float, float, float, float],
        pad: float,
        translucent: bool,
        render_fn: Callable[[ImageDraw.ImageDraw, int, int], None],
    ) -> None:
        nonlocal has_drawn
        if not translucent or not has_drawn:
            render_fn(draw, 0, 0)
            has_drawn = True
            return
        bx0 = max(0, int(math.floor(bounds[0] - pad)))
        by0 = max(0, int(math.floor(bounds[1] - pad)))
        bx1 = min(ov_w, int(math.ceil(bounds[2] + pad)))
        by1 = min(ov_h, int(math.ceil(bounds[3] + pad)))
        if bx1 <= bx0 or by1 <= by0:
            return
        patch = Image.new("RGBA", (bx1 - bx0, by1 - by0), (0, 0, 0, 0))
        try:
            pdraw = ImageDraw.Draw(patch)
            render_fn(pdraw, -bx0, -by0)
            overlay_hi.alpha_composite(patch, dest=(bx0, by0))
            has_drawn = True
        finally:
            patch.close()

    for sh in shapes:
        if not isinstance(sh, dict):
            continue
        stype = str(sh.get("type", "pencil")).lower().strip()
        alpha = sh.get("alpha", 1.0)
        if stype == "highlighter" and (alpha is None or float(alpha) >= 0.99):
            alpha = 0.40
        stroke_rgba = _int_to_rgba(sh.get("strokeCol", 0), alpha)

        try:
            sx = float(sh.get("x", 0.0) or 0.0)
            sy = float(sh.get("y", 0.0) or 0.0)
            sw = float(sh.get("width", 0.0) or 0.0)
            sh_h = float(sh.get("height", 0.0) or 0.0)
            raw_weight = float(sh.get("strokeWeight", 2.0) or 2.0)
        except (TypeError, ValueError):
            continue

        line_w = max(ss, int(round(raw_weight * avg_scale * ss)))
        pts = sh.get("pts")
        is_translucent = stroke_rgba[3] < 255

        if stype in ("pencil", "highlighter", "freehand", "polyline") or (
            isinstance(pts, list)
            and len(pts) > 0
            and stype not in ("line", "arrow", "rect", "rectangle", "ellipse", "oval", "circle", "text")
        ):
            if not isinstance(pts, list) or not pts:
                continue
            screen_pts: list[tuple[float, float]] = []
            for p in pts:
                if not isinstance(p, dict):
                    continue
                px_n = float(p.get("x", 0.0) or 0.0)
                py_n = float(p.get("y", 0.0) or 0.0)
                pt = _to_ss(sx + px_n * sw, sy + py_n * sh_h)
                if not screen_pts or (abs(pt[0] - screen_pts[-1][0]) >= 0.25 or abs(pt[1] - screen_pts[-1][1]) >= 0.25):
                    screen_pts.append(pt)
            if not screen_pts:
                continue
            r = max(0.5 * ss, line_w / 2.0)
            xs = [pt[0] for pt in screen_pts]
            ys = [pt[1] for pt in screen_pts]
            p_bounds = (min(xs), min(ys), max(xs), max(ys))

            def _draw_poly(target_draw: ImageDraw.ImageDraw, dx_off: int, dy_off: int) -> None:
                shifted = [(px + dx_off, py + dy_off) for px, py in screen_pts]
                if len(shifted) == 1:
                    cx, cy = shifted[0]
                    target_draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=stroke_rgba)
                else:
                    target_draw.line(shifted, fill=stroke_rgba, width=line_w, joint="curve")
                    for cx, cy in (shifted[0], shifted[-1]):
                        target_draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=stroke_rgba)

            _composite_clipped(p_bounds, r + 2.0, is_translucent, _draw_poly)
            continue

        if stype in ("line", "arrow"):
            if isinstance(pts, list) and len(pts) >= 2 and isinstance(pts[0], dict) and isinstance(pts[-1], dict):
                p0 = _to_ss(sx + float(pts[0].get("x", 0)) * sw, sy + float(pts[0].get("y", 0)) * sh_h)
                p1 = _to_ss(sx + float(pts[-1].get("x", 1)) * sw, sy + float(pts[-1].get("y", 1)) * sh_h)
            else:
                p0 = _to_ss(sx, sy)
                p1 = _to_ss(sx + sw, sy + sh_h)
            head_len = max(8.0 * ss, line_w * 4.0) if stype == "arrow" else float(line_w)
            l_bounds = (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]))

            def _draw_line_arrow(target_draw: ImageDraw.ImageDraw, dx_off: int, dy_off: int) -> None:
                q0 = (p0[0] + dx_off, p0[1] + dy_off)
                q1 = (p1[0] + dx_off, p1[1] + dy_off)
                target_draw.line([q0, q1], fill=stroke_rgba, width=line_w)
                if stype == "arrow":
                    dx, dy = q1[0] - q0[0], q1[1] - q0[1]
                    ang = math.atan2(dy, dx)
                    left = (q1[0] - head_len * math.cos(ang - 0.45), q1[1] - head_len * math.sin(ang - 0.45))
                    right = (q1[0] - head_len * math.cos(ang + 0.45), q1[1] - head_len * math.sin(ang + 0.45))
                    target_draw.polygon([q1, left, right], fill=stroke_rgba)

            _composite_clipped(l_bounds, head_len + 2.0, is_translucent, _draw_line_arrow)
            continue

        x0, y0 = _to_ss(sx, sy)
        x1, y1 = _to_ss(sx + sw, sy + sh_h)
        bbox = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

        fill_rgba = None
        if sh.get("fillCol") is not None and int(float(sh.get("fillCol", -1))) >= 0:
            fill_rgba = _int_to_rgba(sh.get("fillCol"), alpha)
        shape_translucent = is_translucent or (fill_rgba is not None and fill_rgba[3] < 255)

        if stype in ("rect", "rectangle"):
            _composite_clipped(
                bbox,
                line_w + 2.0,
                shape_translucent,
                lambda td, dx_o, dy_o: td.rectangle(
                    (bbox[0] + dx_o, bbox[1] + dy_o, bbox[2] + dx_o, bbox[3] + dy_o),
                    fill=fill_rgba,
                    outline=stroke_rgba,
                    width=line_w,
                ),
            )
        elif stype in ("ellipse", "oval", "circle"):
            _composite_clipped(
                bbox,
                line_w + 2.0,
                shape_translucent,
                lambda td, dx_o, dy_o: td.ellipse(
                    (bbox[0] + dx_o, bbox[1] + dy_o, bbox[2] + dx_o, bbox[3] + dy_o),
                    fill=fill_rgba,
                    outline=stroke_rgba,
                    width=line_w,
                ),
            )
        elif stype == "text":
            raw_html = str(sh.get("htmlText", "") or sh.get("text", "") or "")
            txt, font_pt = _extract_whiteboard_text(raw_html)
            if txt:
                if has_rtl_chars(txt):
                    txt = format_ui_text(txt, force=True)
                px_font = max(10 * ss, int(round(font_pt * avg_scale * ss)))
                wb_font = _load_whiteboard_font(px_font)
                draw.text((bbox[0], bbox[1]), txt, fill=stroke_rgba, font=wb_font)
                has_drawn = True

    if ss > 1:
        overlay = overlay_hi.resize((cw, ch), Image.Resampling.LANCZOS)
        overlay_hi.close()
    else:
        overlay = overlay_hi

    out = base_rgb.copy()
    try:
        out.paste(overlay, (ox, oy), overlay)
        return out
    finally:
        overlay.close()


def _escape_concat_path(path: str) -> str:
    """Escape an absolute file path for FFmpeg concat demuxer single-quoted strings."""
    return os.path.abspath(path).replace("\\", "/").replace("'", "'\\''")


def write_ffmpeg_concat_file(segments: list[SlideSegment], concat_path: str) -> str:
    """
    Write an FFmpeg `concat` demuxer manifest for the rendered slide segments.
    Repeats the final file entry with an explicit minimal duration so FFmpeg holds
    the last frame without extending the video past its true end time.
    """
    valid_segments = [s for s in segments if s.image_path and s.duration_ms > 0]
    if not valid_segments:
        raise ValueError("No valid rendered slide segments to write to concat file.")

    lines = ["ffconcat version 1.0"]
    for seg in valid_segments:
        dur_sec = max(0.04, seg.duration_ms / 1000.0)
        lines.append(f"file '{_escape_concat_path(seg.image_path)}'")
        lines.append(f"duration {dur_sec:.3f}")

    lines.append(f"file '{_escape_concat_path(valid_segments[-1].image_path)}'")
    lines.append("duration 0.040")

    with open(concat_path, "w", encoding="utf-8") as cf:
        cf.write("\n".join(lines) + "\n")

    return concat_path


def render_slide_timeline(
    segments: list[SlideSegment],
    fetched_assets: FetchedAssets,
    work_dir: str,
    width: int = 1280,
    height: int = 720,
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
    progress_fn: Callable[[int, int], None] | None = None,
) -> str | None:
    """
    Render every unique slide + whiteboard state referenced in `segments` into
    `work_dir/rendered_slides/`, populate `seg.image_path`, and generate `slides_concat.txt`.
    """
    if not segments:
        return None

    slides_dir = os.path.join(work_dir, "rendered_slides")
    os.makedirs(slides_dir, exist_ok=True)

    blank_path = os.path.join(slides_dir, "blank.png")
    if not os.path.exists(blank_path):
        Image.new("RGB", (width, height), (0, 0, 0)).save(blank_path, format="PNG")

    open_pdf_docs: dict[str, object] = {}
    # Bounded LRU RAM cache of rendered base pages: (ct_id, page_idx, rot) -> (PIL.Image, content_box, native_page_size)
    base_page_cache: OrderedDict[
        tuple[str, int, int], tuple[Image.Image, tuple[int, int, int, int], tuple[float, float]]
    ] = OrderedDict()
    # Cache final saved PNG paths (including whiteboard hash)
    png_cache: dict[tuple[str, int, int, str], str] = {}
    rendered_count = 0

    def _put_base_cache(
        bkey: tuple[str, int, int],
        val: tuple[Image.Image, tuple[int, int, int, int], tuple[float, float]],
    ) -> None:
        while len(base_page_cache) >= MAX_BASE_PAGE_CACHE:
            _old_key, (old_img, _old_box, _old_nat) = base_page_cache.popitem(last=False)
            try:
                old_img.close()
            except Exception:
                pass
        base_page_cache[bkey] = val

    def _get_base_page(
        ct_id: str, page_index: int, rot: int
    ) -> tuple[Image.Image, tuple[int, int, int, int], tuple[float, float]] | None:
        bkey = (ct_id, page_index, rot)
        if bkey in base_page_cache:
            base_page_cache.move_to_end(bkey)
            return base_page_cache[bkey]

        # Case 1: PDF presentation
        if ct_id in fetched_assets.pdf_paths:
            if not HAS_PDFIUM:
                if log_fn:
                    log_fn("[!] pypdfium2 is not installed; falling back to blank slide for PDF.")
                return None
            doc = open_pdf_docs.get(ct_id)
            if doc is None:
                doc = pdfium.PdfDocument(fetched_assets.pdf_paths[ct_id])
                open_pdf_docs[ct_id] = doc
            res = render_pdf_page_from_doc_with_meta(doc, page_index, width, height, rotation=rot)
            _put_base_cache(bkey, res)
            return res

        # Case 2: PowerPoint producer-hybrid presentation
        ppt_map = fetched_assets.presenter_slides.get(ct_id)
        if ppt_map:
            slide_asset = ppt_map.get(page_index)
            if slide_asset is None:
                nearest_idx = min(ppt_map.keys(), key=lambda k: abs(k - page_index))
                slide_asset = ppt_map[nearest_idx]
            res = render_presenter_slide_with_meta(slide_asset, width, height)
            _put_base_cache(bkey, res)
            return res

        return None

    total_segments = len(segments)
    try:
        for seg_idx, seg in enumerate(segments, 1):
            if cancel_event and cancel_event.is_set():
                raise SlideRenderCancelledError("Slide rendering cancelled by user.")

            if not seg.ct_id:
                seg.image_path = blank_path
                continue

            rot = seg.rotation % 360
            wb_hash = ""
            if seg.wb_shapes:
                raw_wb = json.dumps(
                    {"n": seg.wb_native_size, "s": seg.wb_shapes},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                wb_hash = hashlib.sha1(raw_wb).hexdigest()[:10]

            fkey = (seg.ct_id, seg.page_index, rot, wb_hash)
            if fkey in png_cache:
                seg.image_path = png_cache[fkey]
                continue

            base_entry = _get_base_page(seg.ct_id, seg.page_index, rot)
            if base_entry is None:
                # Standalone whiteboard without PDF/PPTX backing -> white canvas if shapes exist
                if seg.wb_shapes:
                    nw, nh = seg.wb_native_size
                    if nw <= 0 or nh <= 0:
                        nw, nh = float(width), float(height)
                    wb_canvas = Image.new("RGB", (width, height), (255, 255, 255))
                    final_img = draw_whiteboard_overlay(wb_canvas, seg.wb_shapes, (0, 0, width, height), (nw, nh))
                    wb_canvas.close()
                else:
                    png_cache[fkey] = blank_path
                    seg.image_path = blank_path
                    continue
            else:
                base_img, content_box, page_native = base_entry
                if seg.wb_shapes:
                    nat_w, nat_h = seg.wb_native_size
                    if nat_w <= 0 or nat_h <= 0:
                        nat_w, nat_h = page_native
                    final_img = draw_whiteboard_overlay(base_img, seg.wb_shapes, content_box, (nat_w, nat_h))
                else:
                    final_img = base_img.copy()

            suffix = f"_wb{wb_hash}" if wb_hash else ""
            out_png = os.path.join(slides_dir, f"ct{seg.ct_id}_p{seg.page_index}_r{rot}{suffix}.png")
            try:
                final_img.save(out_png, format="PNG")
            finally:
                final_img.close()

            png_cache[fkey] = out_png
            seg.image_path = out_png
            rendered_count += 1
            if progress_fn:
                progress_fn(seg_idx, total_segments)

        if log_fn:
            wb_frames = sum(1 for k in png_cache if k[3])
            wb_note = f" ({wb_frames} with whiteboard annotations)" if wb_frames else ""
            log_fn(
                f"[+] Rendered {rendered_count} unique slide frame(s){wb_note} across "
                f"{len(segments)} timeline segment(s)."
            )

        concat_path = os.path.join(work_dir, "slides_concat.txt")
        return write_ffmpeg_concat_file(segments, concat_path)
    finally:
        for img, _box, _nat in base_page_cache.values():
            try:
                img.close()
            except Exception:
                pass
        for doc in open_pdf_docs.values():
            try:
                doc.close()
            except Exception:
                pass
