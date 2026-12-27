"""Render PDF pages and PowerPoint slides to video-sized frames and build FFmpeg concat scripts."""

from __future__ import annotations

import os
import threading
from typing import Callable

from PIL import Image

try:
    import pypdfium2 as pdfium
    HAS_PDFIUM = True
except ImportError:
    pdfium = None
    HAS_PDFIUM = False

from .models import FetchedAssets, PresenterSlideAsset, SlideSegment


class SlideRenderCancelledError(Exception):
    """Raised when the user cancels slide rendering."""


def fit_image_to_canvas(
    img: Image.Image,
    width: int,
    height: int,
    bg_color: tuple[int, int, int] = (0, 0, 0),
) -> Image.Image:
    """Resize an image preserving aspect ratio and center it on an RGB canvas."""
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
        return Image.new("RGB", (width, height), bg_color)

    scale = min(width / src_w, height / src_h)
    new_w = max(1, int(round(src_w * scale)))
    new_h = max(1, int(round(src_h * scale)))

    resized = src.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (width, height), bg_color)
    offset_x = (width - new_w) // 2
    offset_y = (height - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y))
    return canvas


def render_pdf_page_from_doc(
    doc,
    page_index: int,
    width: int,
    height: int,
    rotation: int = 0,
) -> Image.Image:
    """Render a single page from an open pypdfium2.PdfDocument onto a fitted RGB canvas."""
    total_pages = len(doc)
    if total_pages <= 0:
        return Image.new("RGB", (width, height), (0, 0, 0))

    clamped_idx = max(0, min(page_index, total_pages - 1))
    page = doc[clamped_idx]
    try:
        pw, ph = page.get_size()
        if rotation % 180 == 90:
            pw, ph = ph, pw
        if pw > 0 and ph > 0:
            scale = min(width / pw, height / ph)
            # Clamp scale for crisp text without excessive memory usage
            scale = max(0.5, min(scale, 3.0))
        else:
            scale = 1.5
        bitmap = page.render(scale=scale, rotation=rotation % 360)
        pil_img = bitmap.to_pil()
        try:
            return fit_image_to_canvas(pil_img, width, height)
        finally:
            pil_img.close()
    finally:
        page.close()


def render_presenter_slide(
    slide_asset: PresenterSlideAsset,
    width: int,
    height: int,
) -> Image.Image:
    """Compose a producer-hybrid PowerPoint slide from its downloaded image layers."""
    if not slide_asset.image_paths:
        return Image.new("RGB", (width, height), (0, 0, 0))

    # Single-image slide (most common when Presenter renders full slide PNG/JPG)
    if len(slide_asset.image_paths) == 1:
        with Image.open(slide_asset.image_paths[0]) as im:
            return fit_image_to_canvas(im, width, height)

    # Multi-layer composition (background + positioned overlays)
    base_w = max(1, slide_asset.width or width)
    base_h = max(1, slide_asset.height or height)
    composed = Image.new("RGBA", (base_w, base_h), (255, 255, 255, 255))

    def _blend_layer(canvas_rgba: Image.Image, layer_rgba: Image.Image, bx: int, by: int) -> None:
        """Alpha-composite `layer_rgba` onto `canvas_rgba` even when (bx, by) is negative or extends off-canvas."""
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
                # Full-slide layer without explicit box
                if layer.size != (base_w, base_h):
                    if idx == 0:
                        layer = layer.resize((base_w, base_h), Image.Resampling.LANCZOS)
                        composed.alpha_composite(layer, dest=(0, 0))
                    else:
                        # Center unpositioned overlay without distorting aspect ratio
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
        return fit_image_to_canvas(composed, width, height)
    finally:
        composed.close()


def _escape_concat_path(path: str) -> str:
    """Escape an absolute file path for FFmpeg concat demuxer single-quoted strings."""
    return os.path.abspath(path).replace("\\", "/").replace("'", "'\\''")


def write_ffmpeg_concat_file(segments: list[SlideSegment], concat_path: str) -> str:
    """
    Write an FFmpeg `concat` demuxer manifest for the rendered slide segments.
    Repeats the final file entry so FFmpeg holds the last frame for its full duration.
    """
    valid_segments = [s for s in segments if s.image_path and s.duration_ms > 0]
    if not valid_segments:
        raise ValueError("No valid rendered slide segments to write to concat file.")

    lines = ["ffconcat version 1.0"]
    for seg in valid_segments:
        dur_sec = max(0.04, seg.duration_ms / 1000.0)
        lines.append(f"file '{_escape_concat_path(seg.image_path)}'")
        lines.append(f"duration {dur_sec:.3f}")

    # Repeat final frame per FFmpeg concat demuxer specification with an explicit
    # minimal duration so FFmpeg does not inherit the previous segment's duration.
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
) -> str | None:
    """
    Render every unique slide/page referenced in `segments` into `work_dir/rendered_slides/`,
    populate `seg.image_path` on each segment, and generate `work_dir/slides_concat.txt`.

    Returns:
        Path to `slides_concat.txt`, or None if `segments` is empty.
    """
    if not segments:
        return None

    slides_dir = os.path.join(work_dir, "rendered_slides")
    os.makedirs(slides_dir, exist_ok=True)

    blank_path = os.path.join(slides_dir, "blank.png")
    if not os.path.exists(blank_path):
        Image.new("RGB", (width, height), (0, 0, 0)).save(blank_path, format="PNG")

    # Cache open PdfDocument handles per ct_id for fast multi-page rendering
    open_pdf_docs: dict[str, object] = {}
    rendered_cache: dict[tuple[str, int, int], str] = {}
    rendered_count = 0

    try:
        for seg in segments:
            if cancel_event and cancel_event.is_set():
                raise SlideRenderCancelledError("Slide rendering cancelled by user.")

            if not seg.ct_id:
                seg.image_path = blank_path
                continue

            key = (seg.ct_id, seg.page_index, seg.rotation % 360)
            if key in rendered_cache:
                seg.image_path = rendered_cache[key]
                continue

            out_png = os.path.join(
                slides_dir, f"ct{seg.ct_id}_p{seg.page_index}_r{seg.rotation % 360}.png"
            )

            # Case 1: PDF presentation
            if seg.ct_id in fetched_assets.pdf_paths:
                if not HAS_PDFIUM:
                    if log_fn:
                        log_fn("[!] pypdfium2 is not installed; falling back to blank slide for PDF.")
                    seg.image_path = blank_path
                    rendered_cache[key] = blank_path
                    continue

                doc = open_pdf_docs.get(seg.ct_id)
                if doc is None:
                    doc = pdfium.PdfDocument(fetched_assets.pdf_paths[seg.ct_id])
                    open_pdf_docs[seg.ct_id] = doc

                img = render_pdf_page_from_doc(
                    doc, seg.page_index, width, height, rotation=seg.rotation
                )
                try:
                    img.save(out_png, format="PNG")
                finally:
                    img.close()
                rendered_cache[key] = out_png
                seg.image_path = out_png
                rendered_count += 1
                continue

            # Case 2: PowerPoint producer-hybrid presentation
            ppt_map = fetched_assets.presenter_slides.get(seg.ct_id)
            if ppt_map:
                slide_asset = ppt_map.get(seg.page_index)
                if slide_asset is None:
                    # Clamp to nearest available slide index
                    nearest_idx = min(ppt_map.keys(), key=lambda k: abs(k - seg.page_index))
                    slide_asset = ppt_map[nearest_idx]
                img = render_presenter_slide(slide_asset, width, height)
                try:
                    img.save(out_png, format="PNG")
                finally:
                    img.close()
                rendered_cache[key] = out_png
                seg.image_path = out_png
                rendered_count += 1
                continue

            # Asset unavailable -> blank frame
            rendered_cache[key] = blank_path
            seg.image_path = blank_path

        if log_fn:
            log_fn(
                f"[+] Rendered {rendered_count} unique slide frame(s) across "
                f"{len(segments)} timeline segment(s)."
            )

        concat_path = os.path.join(work_dir, "slides_concat.txt")
        return write_ffmpeg_concat_file(segments, concat_path)
    finally:
        for doc in open_pdf_docs.values():
            try:
                doc.close()
            except Exception:
                pass
