"""Unit tests for PDF/PPTX slide timeline reconstruction and legacy XML timeline parsing."""

import json
import os
import tempfile
import unittest

from ac_converter.models import ContentAsset
from ac_converter.timeline import (
    build_session_timeline,
    parse_pdf_memento,
    parse_pod_slide_events,
)


class TestTimeline(unittest.TestCase):
    def test_parse_pdf_memento(self) -> None:
        # Normal page-by-page view (page 1 full + 8.5% of page 2) -> page 1
        self.assertEqual(
            parse_pdf_memento("|rotn-0|tPgNum-1|bPgNum-2|tPgPct-0|bPgPct-0.0849|zmR-1"),
            (1, 0),
        )
        # Scrolled down to page 12 (91.4% past page 11, 99.9% of page 12 visible) -> page 12
        self.assertEqual(
            parse_pdf_memento("|rotn-0|tPgNum-11|bPgNum-12|tPgPct-0.9144|bPgPct-0.9993|zmR-1"),
            (12, 0),
        )
        # Scrolled to page 3 (2.3% of page 2 at top, 100% of page 3, 4.5% of page 4) -> page 3
        self.assertEqual(
            parse_pdf_memento("|rotn-0|tPgNum-2|bPgNum-4|tPgPct-0.9771|bPgPct-0.0450|zmR-1"),
            (3, 0),
        )
        # Clamped overflow tPgPct > 1 stays within [tPgNum, bPgNum]
        self.assertEqual(
            parse_pdf_memento("|rotn-0|tPgNum-50|bPgNum-52|tPgPct-1.905529|bPgPct-1.939098|zmR-1"),
            (52, 0),
        )
        # Rotation without percentages
        self.assertEqual(parse_pdf_memento("|rotn-90|tPgNum-2|bPgNum-3|zmR-1.25"), (2, 90))
        self.assertEqual(parse_pdf_memento(""), (0, 0))

    def test_parse_pod_slide_events_real_ac11_sequence(self) -> None:
        """Uses the exact event patterns observed in online4.tabrizu.ac.ir ftcontent1.json."""
        contents = {
            "7": ContentAsset(ct_id="7", name="rehab-9.pdf", content_type="pdf2swf"),
            "8": ContentAsset(ct_id="8", name="slides.pptx", content_type="producer-hybrid"),
            "9": ContentAsset(ct_id="9", name="eraee.pdf", content_type="pdf2swf"),
        }
        pod_events = [
            {"time_ms": 0, "values": ["onMetaData", {"duration": 700.0}]},
            {
                "time_ms": 0,
                "values": ["playEvent", {"id": 2.0}, "setContentSo", [{"name": "ctID", "newValue": 7.0}]],
            },
            {
                "time_ms": 0,
                "values": [
                    "playEvent",
                    {"id": 8.0},
                    "setPdfContentSo",
                    [{"name": "memento", "newValue": "|rotn-0|tPgNum-50|bPgNum-52|zmR-1"}],
                ],
            },
            # Share stopped -> blank screen
            {
                "time_ms": 128898,
                "values": ["playEvent", {"id": 88.0}, "setContentSo", [{"name": "ctID", "newValue": -1.0}]],
            },
            # Share cleared -> still blank (should merge with previous blank!)
            {
                "time_ms": 170236,
                "values": ["playEvent", {"id": 98.0}, "setContentSo", [{"name": "ctID", "newValue": 0.0}]],
            },
            # PowerPoint loaded
            {
                "time_ms": 296717,
                "values": ["playEvent", {"id": 132.0}, "setContentSo", [{"name": "ctID", "newValue": 8.0}]],
            },
            # Volume change only (must NOT split segment)
            {
                "time_ms": 345581,
                "values": ["playEvent", {"id": 175.0}, "setPptLoaderSo", [{"name": "volume", "newValue": 0.0}]],
            },
            # PPTX flips to slide 1
            {
                "time_ms": 360000,
                "values": [
                    "playEvent",
                    {"id": 180.0},
                    "setPptLoaderSo",
                    [{"name": "slideIndex", "newValue": 1.0}, {"name": "slideTitle", "newValue": "Intro"}],
                ],
            },
            # PDF #9 loaded (starts on page 0 by default)
            {
                "time_ms": 446386,
                "values": ["playEvent", {"id": 219.0}, "setContentSo", [{"name": "ctID", "newValue": 9.0}]],
            },
            # Scroll on same page 0 (must merge with page 0)
            {
                "time_ms": 483913,
                "values": [
                    "playEvent",
                    {"id": 242.0},
                    "setPdfContentSo",
                    [{"name": "memento", "newValue": "|rotn-0|tPgNum-0|bPgNum-0|tPgPct-0.05"}],
                ],
            },
            # Flip to page 1
            {
                "time_ms": 485674,
                "values": [
                    "playEvent",
                    {"id": 244.0},
                    "setPdfContentSo",
                    [{"name": "memento", "newValue": "|rotn-0|tPgNum-1|bPgNum-1|tPgPct-0"}],
                ],
            },
            {"time_ms": 700000, "values": ["playEvent", "__stop__"]},
        ]

        segs, max_ms = parse_pod_slide_events(pod_events, contents=contents)
        self.assertEqual(max_ms, 700000)
        summary = [(s.start_ms, s.end_ms, s.ct_id, s.page_index) for s in segs]
        self.assertEqual(
            summary,
            [
                (0, 128898, "7", 50),
                (128898, 296717, "", 0),
                (296717, 360000, "8", 0),
                (360000, 446386, "8", 1),
                (446386, 485674, "9", 0),
                (485674, 700000, "9", 1),
            ],
        )

    def test_build_session_timeline_rtmps_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Write dummy audio FLV > 1KB
            audio_p = os.path.join(td, "cameraVoip_0_3.flv")
            with open(audio_p, "wb") as f:
                f.write(b"FLV" + b"\x00" * 2048)

            ft_path = os.path.join(td, "ftcontent1.json")
            with open(ft_path, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {"time_ms": 0, "values": ["onMetaData", {"duration": 60.0}]},
                        {"time_ms": 0, "values": ["playEvent", {}, "setContentSo", [{"name": "ctID", "newValue": 9.0}]]},
                        {"time_ms": 30000, "values": ["playEvent", {}, "setPdfContentSo", [{"name": "memento", "newValue": "|rotn-0|tPgNum-1"}]]},
                    ],
                    f,
                )

            with open(os.path.join(td, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "media_streams": [
                            {"stem": "cameraVoip_0_3", "stream_type": "cameraVoip", "start_ms": 15000, "end_ms": 50000}
                        ],
                        "pod_streams": [{"file_name": "FtContent1", "pod_type": "FtContent", "events_path": ft_path}],
                        "contents": {"9": {"ct_id": "9", "name": "eraee.pdf", "content_type": "pdf2swf"}},
                    },
                    f,
                )

            tl = build_session_timeline(td, probe_fn=lambda _p: (True, False, 35.0))
            self.assertEqual(tl.base_start_ms, 0)
            self.assertEqual(tl.total_duration_ms, 60000)
            self.assertEqual(len(tl.audio_clips), 1)
            self.assertEqual(tl.audio_clips[0].start_ms, 15000)
            self.assertEqual(len(tl.slide_segments), 2)
            self.assertEqual(tl.slide_segments[1].page_index, 1)


if __name__ == "__main__":
    unittest.main()
