"""Unit tests for asset_fetcher (URL builders, Project.js parser) and slide_renderer (PDF + PPTX)."""

import json
import os
import tempfile
import unittest

from PIL import Image

from ac_converter.asset_fetcher import (
    build_pdf_candidate_urls,
    build_presenter_base_urls,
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
        self.assertEqual(
            pdf_urls[0],
            "https://online4.tabrizu.ac.ir/_a7/p7i6jsvdjckb/default/connect.pdf?pdfhtmlclientrecording=true&ticket=T123",
        )
        self.assertIn(
            "https://online4.tabrizu.ac.ir/p7i6jsvdjckb/default/connect.pdf?pdfhtmlclientrecording=true&ticket=T123",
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

    def test_parse_presenter_project_js_structured(self) -> None:
        fake_cp = {
            "project": {"sw": 960, "sh": 540},
            "Slide100": {"id": 1, "bg": "data/resources/ha/aaa111.jpg", "si": [{"n": "Item1"}]},
            "Item1": {"b": [100, 50, 400, 250], "ip": "data/resources/ha/bbb222.png"},
            "Slide200": {"id": 2, "bg": "data/resources/ha/ccc333.jpg"},
        }
        js = f"cp.D = {json.dumps(fake_cp)};"
        parsed = parse_presenter_project_js(js)
        self.assertEqual(sorted(parsed.keys()), [0, 1])
        sw, sh, layers0 = parsed[0]
        self.assertEqual((sw, sh), (960, 540))
        self.assertEqual(layers0[0][0], "aaa111.jpg")
        self.assertEqual(layers0[1], ("bbb222.png", (100, 50, 300, 200)))
        self.assertEqual(parsed[1][2][0][0], "ccc333.jpg")

    def test_render_pdf_and_pptx_slide_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Generate a real 2-page PDF via Pillow (no extra dependency needed)
            pdf_path = os.path.join(td, "sample.pdf")
            with Image.new("RGB", (600, 400), (255, 255, 255)) as p1, Image.new(
                "RGB", (600, 400), (220, 240, 255)
            ) as p2:
              p1.save(pdf_path, "PDF", save_all=True, append_images=[p2])

            # Generate a 2-layer PPTX slide image
            bg_img = os.path.join(td, "bg.jpg")
            ov_img = os.path.join(td, "ov.png")
            Image.new("RGB", (960, 540), (240, 240, 255)).save(bg_img)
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
                            layer_boxes=[None, (50, 50, 200, 100)],
                        )
                    }
                },
            )

            segments = [
                SlideSegment(start_ms=0, end_ms=5000, ct_id="9", page_index=0),
                SlideSegment(start_ms=5000, end_ms=8000, ct_id="", page_index=0),
                SlideSegment(start_ms=8000, end_ms=15000, ct_id="8", page_index=0),
                SlideSegment(start_ms=15000, end_ms=22000, ct_id="9", page_index=1),
                # Repeated page 0 should reuse cached PNG!
                SlideSegment(start_ms=22000, end_ms=25000, ct_id="9", page_index=0),
            ]

            concat_path = render_slide_timeline(segments, fetched, td, width=640, height=360)
            self.assertIsNotNone(concat_path)
            assert concat_path is not None
            self.assertTrue(os.path.exists(concat_path))

            # Verify cached reuse and exact output dimensions
            self.assertEqual(segments[0].image_path, segments[4].image_path)
            for seg in segments:
                self.assertTrue(os.path.exists(seg.image_path))
                with Image.open(seg.image_path) as im:
                    self.assertEqual(im.size, (640, 360))

            with open(concat_path, encoding="utf-8") as cf:
                concat_txt = cf.read()
            self.assertTrue(concat_txt.startswith("ffconcat version 1.0"))
            # 5 segments + 1 final frame repeat = 6 file entries
            self.assertEqual(concat_txt.count("file '"), 6)
            self.assertIn("duration 5.000", concat_txt)
            self.assertIn("duration 3.000", concat_txt)


if __name__ == "__main__":
    unittest.main()
