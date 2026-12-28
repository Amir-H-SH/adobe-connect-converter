"""Unit tests for asset_fetcher (URL builders, Project.js parsers) and slide_renderer (PDF + PPTX)."""

import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from ac_converter.asset_fetcher import (
    build_pdf_candidate_urls,
    build_presentation_source_urls,
    build_presenter_base_urls,
    fetch_session_assets,
    parse_presenter_project_js,
)
from ac_converter.models import (
    ContentAsset,
    FetchedAssets,
    PresenterSlideAsset,
    RTMPEndpoint,
    SessionMeta,
    SlideSegment,
)
from ac_converter.slide_renderer import render_slide_timeline


class TestAssetFetcherAndRenderer(unittest.TestCase):
    def test_build_pdf_and_presenter_urls(self) -> None:
        meta = SessionMeta(
            raw_url="https://online4.tabrizu.ac.ir/p1/",
            page_url="https://online4.tabrizu.ac.ir/p1/",
            host="online4.tabrizu.ac.ir",
            rtmp=RTMPEndpoint(host="online4.tabrizu.ac.ir"),
            session_token="breezSESS",
            ticket="T123",
        )
        pdf_asset = ContentAsset(
            ct_id="9",
            name="eraee.pdf",
            content_type="pdf2swf",
            content_output_path="/_a7/p4vevopxwc77/default/",
            playback_output_path="/_a7/p7i6jsvdjckb/default/",
            download_url="/system/download?download-url=/_a7/p4vevopxwc77/source/&name=eraee.pdf",
        )
        pdf_urls = build_pdf_candidate_urls(pdf_asset, meta)
        # Priority 1 must be direct /source/<name> with download=true&session=...
        self.assertEqual(
            pdf_urls[0],
            "https://online4.tabrizu.ac.ir/_a7/p4vevopxwc77/source/eraee.pdf?download=true&session=breezSESS",
        )
        self.assertIn(
            "https://online4.tabrizu.ac.ir/_a7/p4vevopxwc77/source/?download=true&session=breezSESS",
            pdf_urls,
        )

        ppt_asset = ContentAsset(
            ct_id="8",
            name="slides.pptx",
            content_type="producer-hybrid",
            playback_file_html="/_a7/pxg24akgz2cg/default/viewer.swf",
        )
        ppt_bases = build_presenter_base_urls(ppt_asset, meta)
        self.assertEqual(ppt_bases[0], "https://online4.tabrizu.ac.ir/_a7/pxg24akgz2cg/default/")
        self.assertEqual(ppt_bases[1], "https://online4.tabrizu.ac.ir/pxg24akgz2cg/default/")

    def test_parse_presenter_projectdata_dy_format(self) -> None:
        """Exact Adobe Presenter 11 Project.js format observed on online4.tabrizu.ac.ir."""
        js = (
            "var projectdata = {"
            "dy256: {dn_: 'dy256', b_: [0, 0, 960, 540], de: 960, df: 540, "
            "pxi_:["
            "{ca:10018,bu:1080,bv:730,ip_:'bg_hash.jpg'},"
            "{ca:10019,bu:436,bv:546,ip_:'ov_hash.png'}"
            "],"
            "bg_:{ny_1:{bw:[0,-54,961,595],bk:[{bl:3,bt:0,ca:10018,cb:[0.888889,0.887671,0,0,0,-54]}]}},"
            "ny_3:{bw:[564,104,856,470],bk:[{bl:3,bt:0,ca:10019,cb:[0.667431,0.668498,0,0,564,104]}]}"
            "},"
            "dy258: {dn_: 'dy258', de: 960, df: 540, "
            "pxi_:[{ca:10025,bu:960,bv:540,ip_:'slide2.jpg'}],"
            "bg_:{ny_1:{bk:[{bl:3,bt:0,ca:10025,cb:[1,1,0,0,0,0]}]}}"
            "},"
            "dy10001: {dn_: 'dy10001', de: 960, df: 540, "
            "pxi_:[{ca:10099,bu:960,bv:540,ip_:'master.jpg'}],"
            "bg_:{ny_1:{bk:[{bl:3,bt:0,ca:10099,cb:[1,1,0,0,0,0]}]}}"
            "}"
            "};"
        )
        parsed = parse_presenter_project_js(js)
        # dy10001 master slide must be excluded; only dy256 (0) and dy258 (1) remain
        self.assertEqual(sorted(parsed.keys()), [0, 1])
        sw, sh, layers0 = parsed[0]
        self.assertEqual((sw, sh), (960, 540))
        self.assertEqual(layers0[0], ("bg_hash.jpg", (0, -54, 960, 648)))
        self.assertEqual(layers0[1], ("ov_hash.png", (564, 104, 291, 365)))
        self.assertEqual(parsed[1][2][0], ("slide2.jpg", (0, 0, 960, 540)))

    def test_parse_presenter_project_js_structured_cp(self) -> None:
        fake_cp = {
            "project": {"sw": 960, "sh": 540},
            "Slide100": {"id": 1, "bg": "data/resources/ha/aaa111.jpg", "si": [{"n": "Item1"}]},
            "Item1": {"b": [100, 50, 400, 250], "ip": "data/resources/ha/bbb222.png"},
            "Slide200": {"id": 2, "bg": "data/resources/ha/ccc333.jpg"},
        }
        js = f"cp.D = {json.dumps(fake_cp)};"
        parsed = parse_presenter_project_js(js)
        self.assertEqual(sorted(parsed.keys()), [0, 1])
        self.assertEqual(parsed[0][2][0][0], "aaa111.jpg")
        self.assertEqual(parsed[0][2][1], ("bbb222.png", (100, 50, 300, 200)))

    def test_render_pdf_and_pptx_slide_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Generate a real 2-page PDF via Pillow (no external reportlab dependency)
            pdf_path = os.path.join(td, "sample.pdf")
            with Image.new("RGB", (600, 400), (255, 255, 255)) as p1, Image.new(
                "RGB", (600, 400), (220, 240, 255)
            ) as p2:
                p1.save(pdf_path, "PDF", save_all=True, append_images=[p2])

            # Generate a 2-layer PPTX slide including negative y=-54 crop!
            bg_img = os.path.join(td, "bg.jpg")
            ov_img = os.path.join(td, "ov.png")
            Image.new("RGB", (1080, 730), (240, 240, 255)).save(bg_img)
            Image.new("RGBA", (200, 100), (255, 0, 0, 180)).save(ov_img)

            fetched = FetchedAssets(
                pdf_paths={"9": pdf_path},
                presenter_slides={
                    "8": {
                        0: PresenterSlideAsset(
                            slide_index=0,
                            width=960,
                            height=540,
                            image_paths=[bg_img, ov_img],
                            layer_boxes=[(0, -54, 960, 648), (50, 50, 200, 100)],
                        )
                    }
                },
            )

            segments = [
                SlideSegment(start_ms=0, end_ms=5000, ct_id="9", page_index=0),
                SlideSegment(start_ms=5000, end_ms=8000, ct_id="", page_index=0),
                SlideSegment(start_ms=8000, end_ms=15000, ct_id="8", page_index=0),
                SlideSegment(start_ms=15000, end_ms=22000, ct_id="9", page_index=1),
                SlideSegment(start_ms=22000, end_ms=25000, ct_id="9", page_index=0),
            ]

            concat_path = render_slide_timeline(segments, fetched, td, width=640, height=360)
            self.assertIsNotNone(concat_path)
            assert concat_path is not None
            self.assertTrue(os.path.exists(concat_path))
            self.assertEqual(segments[0].image_path, segments[4].image_path)

            for seg in segments:
                self.assertTrue(os.path.exists(seg.image_path))
                with Image.open(seg.image_path) as im:
                    self.assertEqual(im.size, (640, 360))

            with open(concat_path, encoding="utf-8") as cf:
                concat_txt = cf.read()
            self.assertTrue(concat_txt.startswith("ffconcat version 1.0"))
            self.assertEqual(concat_txt.count("file '"), 6)



    def test_render_pdf_with_whiteboard_strokes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf_path = os.path.join(td, "white.pdf")
            with Image.new("RGB", (792, 612), (255, 255, 255)) as p1:
                p1.save(pdf_path, "PDF")

            fetched = FetchedAssets(pdf_paths={"5": pdf_path})
            green_line = {
                "type": "pencil",
                "x": 100.0,
                "y": 300.0,
                "width": 592.0,
                "height": 10.0,
                "strokeCol": 65280.0,  # #00FF00
                "strokeWeight": 12.0,
                "alpha": 1.0,
                "depth": 0.0,
                "pts": [{"x": 0.0, "y": 0.5}, {"x": 1.0, "y": 0.5}],
            }
            segs = [
                SlideSegment(start_ms=0, end_ms=5000, ct_id="5", page_index=0),
                SlideSegment(
                    start_ms=5000,
                    end_ms=10000,
                    ct_id="5",
                    page_index=0,
                    wb_shapes=[green_line],
                    wb_native_size=(792.0, 612.0),
                ),
            ]
            concat = render_slide_timeline(segs, fetched, td, width=640, height=360)
            self.assertIsNotNone(concat)
            self.assertNotEqual(segs[0].image_path, segs[1].image_path)

            # Center pixel of seg[0] should be white; center pixel of seg[1] should be bright green!
            with Image.open(segs[0].image_path) as im0, Image.open(segs[1].image_path) as im1:
                r0, g0, b0 = im0.getpixel((320, 180))
                r1, g1, b1 = im1.getpixel((320, 180))
                self.assertGreater(r0, 240)
                self.assertLess(r1, 30)
                self.assertGreater(g1, 220)
                self.assertLess(b1, 30)



    def test_whiteboard_supersampling_antialiases_diagonal(self) -> None:
        from ac_converter.slide_renderer import draw_whiteboard_overlay

        base = Image.new("RGB", (400, 300), (255, 255, 255))
        diag = {
            "type": "pencil",
            "x": 20.0,
            "y": 20.0,
            "width": 360.0,
            "height": 260.0,
            "strokeCol": 0.0,
            "strokeWeight": 3.0,
            "alpha": 1.0,
            "pts": [{"x": 0.0, "y": 0.0}, {"x": 1.0, "y": 1.0}],
        }
        out = draw_whiteboard_overlay(base, [diag], (0, 0, 400, 300), (400.0, 300.0), supersample=2)
        try:
            # Anti-aliased diagonal must contain intermediate gray edge pixels (neither 0 nor 255)
            grays = {val for val in out.getchannel("R").tobytes() if 20 < val < 235}
            self.assertGreater(len(grays), 0)
        finally:
            base.close()
            out.close()

    def test_single_layer_presenter_slide_respects_layer_box_and_canvas_aspect(self) -> None:
        from ac_converter.slide_renderer import render_presenter_slide_with_meta

        with tempfile.TemporaryDirectory() as td:
            # Small red diagram positioned in bottom-right of a 960x540 (16:9) slide
            red_img = os.path.join(td, "diagram.png")
            Image.new("RGB", (120, 80), (240, 20, 20)).save(red_img)

            slide = PresenterSlideAsset(
                slide_index=0,
                width=960,
                height=540,
                image_paths=[red_img],
                layer_boxes=[(600, 300, 240, 160)],
            )
            canvas, cbox, native = render_presenter_slide_with_meta(slide, width=640, height=360)
            try:
                self.assertEqual(cbox, (0, 0, 640, 360))
                self.assertEqual(native, (960.0, 540.0))
                # Top-left of the slide must stay white (not stretched red across the whole frame)
                self.assertEqual(canvas.getpixel((80, 80)), (255, 255, 255))
                # Bottom-right inside scaled (600,300)->(400,200) box must be red
                r, g, b = canvas.getpixel((450, 240))
                self.assertGreater(r, 200)
                self.assertLess(g, 50)
                self.assertLess(b, 50)
            finally:
                canvas.close()

    def test_pptx_export_follows_download_form_and_deduplicates_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = os.path.join(td, "work")
            export_dir = os.path.join(td, "exports")
            buf = io.BytesIO()
            Image.new("RGB", (320, 180), (200, 210, 255)).save(buf, format="JPEG")
            sample_jpg = buf.getvalue()
            fake_pptx_1 = b"PK\x03\x04" + b"PPTX_ONE_CONTENT"
            fake_pptx_2 = b"PK\x03\x04" + b"PPTX_TWO_CONTENT"

            proj_js = (
                "var projectdata = {dy256: {de: 960, df: 540, "
                "pxi_:[{ca:10018,bu:960,bv:540,ip_:'slide1.jpg'}],"
                "bg_:{ny_1:{bk:[{bl:3,bt:0,ca:10018,cb:[1,1,0,0,0,0]}]}}}};"
            ).encode("utf-8")

            def _fake_http_get(url: str, session_token: str = "", timeout: int = 30, cancel_event=None, cookie_jar=None) -> bytes:
                if "Project.js" in url:
                    return proj_js
                if "slide1.jpg" in url:
                    return sample_jpg
                if "/system/download" in url and "p_one" in url:
                    return b'<html><body><form id="downloadForm" action="/_a7/p_one/output/slides.zip"></form></body></html>'
                if "/_a7/p_one/output/slides.zip" in url:
                    return fake_pptx_1
                if "/_a7/p_two/source/" in url:
                    return fake_pptx_2
                raise OSError(f"404 for {url}")

            meta = SessionMeta(
                raw_url="https://uni.ac.ir/p1/",
                page_url="https://uni.ac.ir/p1/",
                host="uni.ac.ir",
                rtmp=RTMPEndpoint(host="uni.ac.ir"),
                session_token="sess1",
            )
            contents = {
                "8": ContentAsset(
                    ct_id="8",
                    name="slides.pptx",
                    content_type="producer-hybrid",
                    playback_file_html="/_a7/p_one/default/viewer.swf",
                    download_url="/system/download?download-url=/_a7/p_one_wrapped/&name=slides.pptx",
                ),
                "9": ContentAsset(
                    ct_id="9",
                    name="slides.pptx",
                    content_type="producer-hybrid",
                    playback_file_html="/_a7/p_two/default/viewer.swf",
                    download_url="/system/download?download-url=/_a7/p_two/source/&name=slides.pptx",
                ),
            }
            self.assertTrue(build_presentation_source_urls(contents["9"], meta))

            with patch("ac_converter.asset_fetcher._http_get_bytes", side_effect=_fake_http_get):
                fetched = fetch_session_assets(
                    contents,
                    meta,
                    work_dir,
                    needed_pages_by_ct={"8": {0}, "9": {0}},
                    export_dir=export_dir,
                )

            exported_names = [os.path.basename(p) for p in fetched.exported_files]
            self.assertEqual(exported_names, ["slides.pptx", "slides_2.pptx"])
            with open(os.path.join(export_dir, "slides.pptx"), "rb") as f1, open(
                os.path.join(export_dir, "slides_2.pptx"), "rb"
            ) as f2:
                self.assertEqual(f1.read(), fake_pptx_1)
                self.assertEqual(f2.read(), fake_pptx_2)

    def test_bounded_lru_slide_cache_renders_past_capacity_cleanly(self) -> None:
        from ac_converter.slide_renderer import MAX_BASE_PAGE_CACHE

        with tempfile.TemporaryDirectory() as td:
            total_pages = MAX_BASE_PAGE_CACHE + 6
            pages = [Image.new("RGB", (320, 180), (i * 5 % 255, 100, 180)) for i in range(total_pages)]
            pdf_path = os.path.join(td, "big.pdf")
            try:
                pages[0].save(pdf_path, "PDF", save_all=True, append_images=pages[1:])
            finally:
                for p in pages:
                    p.close()

            # Access all pages + revisit page 0 (evicted earlier) with whiteboard stroke
            segs = [
                SlideSegment(start_ms=i * 1000, end_ms=(i + 1) * 1000, ct_id="1", page_index=i)
                for i in range(total_pages)
            ]
            segs.append(
                SlideSegment(
                    start_ms=total_pages * 1000,
                    end_ms=(total_pages + 1) * 1000,
                    ct_id="1",
                    page_index=0,
                    wb_shapes=[{"type": "rect", "x": 10, "y": 10, "width": 50, "height": 50, "strokeCol": 255}],
                    wb_native_size=(320.0, 180.0),
                )
            )
            concat = render_slide_timeline(segs, FetchedAssets(pdf_paths={"1": pdf_path}), td, width=320, height=180)
            self.assertIsNotNone(concat)
            self.assertTrue(all(os.path.exists(s.image_path) for s in segs))

    def test_highlighter_over_pencil_preserves_ink_and_reports_slide_progress(self) -> None:
        from ac_converter.slide_renderer import _extract_whiteboard_text, draw_whiteboard_overlay

        txt, pt = _extract_whiteboard_text('<P><FONT SIZE="22">Formula &amp; Proof</FONT></P><P>Step 2</P>')
        self.assertEqual(txt, "Formula & Proof\nStep 2")
        self.assertEqual(pt, 22)

        base = Image.new("RGB", (400, 300), (255, 255, 255))
        black_pen = {
            "type": "pencil",
            "x": 50.0,
            "y": 145.0,
            "width": 300.0,
            "height": 10.0,
            "strokeCol": 0x000000,
            "strokeWeight": 14.0,
            "alpha": 1.0,
            "pts": [{"x": 0.0, "y": 0.5}, {"x": 1.0, "y": 0.5}],
        }
        yellow_hl = {
            "type": "highlighter",
            "x": 195.0,
            "y": 50.0,
            "width": 10.0,
            "height": 200.0,
            "strokeCol": 0xFFFF00,
            "strokeWeight": 28.0,
            "alpha": 1.0,  # highlighter auto-clamps to 0.40 alpha
            "pts": [{"x": 0.5, "y": 0.0}, {"x": 0.5, "y": 1.0}],
        }
        out = draw_whiteboard_overlay(base, [black_pen, yellow_hl], (0, 0, 400, 300), (400.0, 300.0), supersample=2)
        try:
            # Intersection at (200, 150) must stay dark (yellow 0.4 over black 1.0 -> ~102,102,0),
            # NOT faded pale yellow over white (~255,255,153)!
            r, g, b = out.getpixel((200, 150))
            self.assertLess(r, 130)
            self.assertLess(g, 130)
            self.assertLess(b, 20)
        finally:
            base.close()
            out.close()

        with tempfile.TemporaryDirectory() as td:
            pdf_p = os.path.join(td, "p.pdf")
            with Image.new("RGB", (320, 180), (255, 255, 255)) as im:
                im.save(pdf_p, "PDF")
            progress_events: list[tuple[int, int]] = []
            segs = [SlideSegment(start_ms=0, end_ms=2000, ct_id="1", page_index=0)]
            render_slide_timeline(
                segs,
                FetchedAssets(pdf_paths={"1": pdf_p}),
                td,
                width=320,
                height=180,
                progress_fn=lambda d, t: progress_events.append((d, t)),
            )
            self.assertEqual(progress_events, [(1, 1)])


if __name__ == "__main__":
    unittest.main()
