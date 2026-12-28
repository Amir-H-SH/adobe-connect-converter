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



    def test_multi_ftcontent_pause_resume_compaction_and_whiteboard(self) -> None:
        """Replicates a paused/resumed session with multiple ftcontent* files and whiteboard strokes."""
        with tempfile.TemporaryDirectory() as td:
            # 2 audio clips in 2 separate recording epochs with a 60s pause gap between them
            for stem in ("cameraVoip_0_3", "cameraVoip_0_7"):
                with open(os.path.join(td, f"{stem}.flv"), "wb") as f:
                    f.write(b"FLV" + b"\x00" * 2048)

            # Epoch 1: 0s -> 10s (page 44)
            ft1 = os.path.join(td, "ftcontent1.json")
            with open(ft1, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {"time_ms": 0, "values": ["onMetaData", {"duration": 10.0}]},
                        {"time_ms": 0, "values": ["playEvent", {"id": 1.0, "time": 28.0}, "__registerSo__", [{"soEventName": "setContentSo", "soName": "presenters/all/20_Content"}]]},
                        {"time_ms": 0, "values": ["playEvent", {"id": 2.0, "time": 30.0}, "setContentSo", [{"name": "ctID", "newValue": 5.0}]]},
                        {"time_ms": 0, "values": ["playEvent", {"id": 3.0, "time": 96.0}, "setPdfContentSo", [{"name": "memento", "newValue": "|rotn-0|tPgNum-44|bPgNum-44|tPgPct-0|bPgPct-1"}]]},
                        {"time_ms": 10000, "values": ["playEvent", "__stop__"]},
                    ],
                    f,
                )

            # 60s Pause gap -> Epoch 2: 70s -> 100s (page 45 + green stroke at 80s + erase at 90s)
            ft5 = os.path.join(td, "ftcontent5.json")
            with open(ft5, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {"time_ms": 0, "values": ["onMetaData", {"duration": 30.0}]},
                        {"time_ms": 0, "values": ["playEvent", {"id": 44.0, "time": 70000.0}, "__registerSo__", [{"soEventName": "setContentSo", "soName": "presenters/all/20_Content"}]]},
                        {"time_ms": 0, "values": ["playEvent", {"id": 45.0, "time": 70005.0}, "setContentSo", [{"name": "ctID", "newValue": 5.0}]]},
                        {"time_ms": 0, "values": ["playEvent", {"id": 46.0, "time": 70010.0}, "setPdfContentSo", [{"name": "memento", "newValue": "|rotn-0|tPgNum-45|bPgNum-45|tPgPct-0|bPgPct-1"}]]},
                        {"time_ms": 0, "values": ["playEvent", {"id": 47.0, "time": 70015.0}, "setWBSo", [{"name": "nativeWidth", "newValue": 792.0}, {"name": "nativeHeight", "newValue": 612.0}]]},
                        {"time_ms": 10000, "values": ["playEvent", {"id": 48.0, "time": 80000.0}, "set_WB_So_45", [{"code": "change", "name": "1", "newValue": {"type": "pencil", "x": 100.0, "y": 100.0, "width": 200.0, "height": 50.0, "strokeCol": 65280.0, "strokeWeight": 4.0, "alpha": 1.0, "depth": 0.0, "pts": [{"x": 0.0, "y": 0.5}, {"x": 1.0, "y": 0.5}]}}]]},
                        {"time_ms": 20000, "values": ["playEvent", {"id": 49.0, "time": 90000.0}, "set_WB_So_45", [{"code": "delete", "name": "1", "newValue": None}]]},
                        {"time_ms": 30000, "values": ["playEvent", "__stop__"]},
                    ],
                    f,
                )

            with open(os.path.join(td, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "media_streams": [
                            {"stem": "cameraVoip_0_3", "stream_type": "cameraVoip", "start_ms": 0, "end_ms": 10000},
                            {"stem": "cameraVoip_0_7", "stream_type": "cameraVoip", "start_ms": 70000, "end_ms": 100000},
                        ],
                        "pod_streams": [
                            {"file_name": "FtContent1", "pod_type": "FtContent", "events_path": ft1},
                            {"file_name": "FtContent5", "pod_type": "FtContent", "events_path": ft5},
                        ],
                        "contents": {"5": {"ct_id": "5", "name": "ultrasound.pdf", "content_type": "pdf2swf"}},
                    },
                    f,
                )

            tl = build_session_timeline(td, probe_fn=lambda p: (True, False, 10.0 if "0_3" in p else 30.0))
            # 60s pause gap must be removed: 10s + 30s = 40s!
            self.assertEqual(tl.total_duration_ms, 40000)
            self.assertEqual(tl.audio_clips[0].start_ms, 0)
            self.assertEqual(tl.audio_clips[1].start_ms, 10000)

            # 4 slide segments: [0..10s p44], [10..20s p45 clean], [20..30s p45 +1 stroke], [30..40s p45 erased]
            self.assertEqual(len(tl.slide_segments), 4)
            self.assertEqual([(s.start_ms, s.end_ms, s.page_index, len(s.wb_shapes)) for s in tl.slide_segments], [
                (0, 10000, 44, 0),
                (10000, 20000, 45, 0),
                (20000, 30000, 45, 1),
                (30000, 40000, 45, 0),
            ])
            self.assertEqual(tl.slide_segments[2].wb_native_size, (792.0, 612.0))

    def test_late_start_preroll_compaction_and_secondary_share_pod_gap_fill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "cameraVoip_0_1.flv"), "wb") as f:
                f.write(b"FLV" + b"\x00" * 2048)

            # Room opened 20 minutes early; actual class runs 1200s -> 1240s (40s active).
            # Pod A shows ctID=5 during 1200s..1220s then stops sharing (-1);
            # Pod B shows ctID=6 during 1220s..1240s.
            ft_a = os.path.join(td, "ftcontent1.json")
            with open(ft_a, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {"time_ms": 0, "values": ["onMetaData", {"duration": 40.0}]},
                        {"time_ms": 0, "values": ["playEvent", {"time": 1200000.0}, "__registerSo__", [{"soEventName": "setContentSo", "soName": "presenters/all/20_Content"}]]},
                        {"time_ms": 0, "values": ["playEvent", {"time": 1200000.0}, "setContentSo", [{"name": "ctID", "newValue": 5.0}]]},
                        {"time_ms": 20000, "values": ["playEvent", {"time": 1220000.0}, "setContentSo", [{"name": "ctID", "newValue": -1.0}]]},
                        {"time_ms": 40000, "values": ["playEvent", "__stop__"]},
                    ],
                    f,
                )

            ft_b = os.path.join(td, "ftcontent2.json")
            with open(ft_b, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {"time_ms": 0, "values": ["onMetaData", {"duration": 40.0}]},
                        {"time_ms": 0, "values": ["playEvent", {"time": 1200000.0}, "__registerSo__", [{"soEventName": "setContentSo", "soName": "presenters/all/99_Content"}]]},
                        {"time_ms": 20000, "values": ["playEvent", {"time": 1220000.0}, "setContentSo", [{"name": "ctID", "newValue": 6.0}]]},
                        {"time_ms": 40000, "values": ["playEvent", "__stop__"]},
                    ],
                    f,
                )

            with open(os.path.join(td, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "media_streams": [
                            {"stem": "cameraVoip_0_1", "stream_type": "cameraVoip", "start_ms": 1200000, "end_ms": 1240000},
                        ],
                        "pod_streams": [
                            {"file_name": "FtContent1", "pod_type": "FtContent", "events_path": ft_a},
                            {"file_name": "FtContent2", "pod_type": "FtContent", "events_path": ft_b},
                        ],
                        "contents": {
                            "5": {"ct_id": "5", "name": "part1.pdf", "content_type": "pdf2swf"},
                            "6": {"ct_id": "6", "name": "part2.pdf", "content_type": "pdf2swf"},
                        },
                    },
                    f,
                )

            tl = build_session_timeline(td, probe_fn=lambda _p: (True, False, 40.0))
            # 20-minute empty pre-roll stripped -> exact 40s active duration!
            self.assertEqual(tl.total_duration_ms, 40000)
            self.assertEqual(tl.audio_clips[0].start_ms, 0)
            # Both Pod A (0..20s -> ctID=5) and Pod B (20..40s -> ctID=6) preserved!
            self.assertEqual(
                [(s.start_ms, s.end_ms, s.ct_id) for s in tl.slide_segments],
                [(0, 20000, "5"), (20000, 40000, "6")],
            )


if __name__ == "__main__":
    unittest.main()
