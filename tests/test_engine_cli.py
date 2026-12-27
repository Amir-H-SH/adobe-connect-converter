"""Unit tests for ConversionEngine orchestration and CLI argument parsing."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from ac_converter.cli import build_arg_parser, run_cli
from ac_converter.engine import ConversionEngine, derive_name_from_url
from ac_converter.models import FetchedAssets, JobConfig


class TestEngineAndCLI(unittest.TestCase):
    def test_derive_name_from_url(self) -> None:
        self.assertEqual(
            derive_name_from_url("https://online4.tabrizu.ac.ir/pqlz7mmoj417/?page=m&session=abc"),
            "pqlz7mmoj417",
        )
        self.assertEqual(
            derive_name_from_url("https://example.com/room123/output/meeting.zip?download=zip"),
            "room123",
        )

    def test_cli_arg_parser_defaults_and_flags(self) -> None:
        parser = build_arg_parser()
        args = parser.parse_args(
            ["https://online4.tabrizu.ac.ir/p1/?session=x", "-f", "mp3", "-q", "1080p", "-m", "rtmps", "--overwrite"]
        )
        self.assertEqual(args.format, "mp3")
        self.assertEqual(args.quality, "1080p")
        self.assertEqual(args.mode, "rtmps")
        self.assertTrue(args.overwrite)

    def test_process_work_dir_end_to_end_with_slides_mocked_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = os.path.join(td, "session_raw")
            out_dir = os.path.join(td, "out")
            os.makedirs(work_dir)
            os.makedirs(out_dir)

            # Dummy audio FLV >= 1KB
            with open(os.path.join(work_dir, "cameraVoip_0_3.flv"), "wb") as f:
                f.write(b"FLV" + b"\x00" * 2048)

            # Real 2-page PDF created via Pillow
            pdf_path = os.path.join(td, "eraee.pdf")
            with Image.new("RGB", (600, 400), (255, 255, 255)) as p1, Image.new(
                "RGB", (600, 400), (220, 235, 255)
            ) as p2:
                p1.save(pdf_path, "PDF", save_all=True, append_images=[p2])

            ft_path = os.path.join(work_dir, "ftcontent1.json")
            with open(ft_path, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {"time_ms": 0, "values": ["onMetaData", {"duration": 30.0}]},
                        {"time_ms": 0, "values": ["playEvent", {}, "setContentSo", [{"name": "ctID", "newValue": 9.0}]]},
                        {"time_ms": 15000, "values": ["playEvent", {}, "setPdfContentSo", [{"name": "memento", "newValue": "|rotn-0|tPgNum-1"}]]},
                    ],
                    f,
                )

            with open(os.path.join(work_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "meta": {
                            "raw_url": "https://online4.tabrizu.ac.ir/p1/",
                            "page_url": "https://online4.tabrizu.ac.ir/p1/",
                            "host": "online4.tabrizu.ac.ir",
                            "rtmp": {"scheme": "rtmps", "host": "online4.tabrizu.ac.ir", "port": 2443, "use_tls": True, "origin_prefix": ""},
                            "session_token": "breezDEMO",
                        },
                        "media_streams": [
                            {"stem": "cameraVoip_0_3", "stream_type": "cameraVoip", "start_ms": 1000, "end_ms": 28000}
                        ],
                        "pod_streams": [{"file_name": "FtContent1", "pod_type": "FtContent", "events_path": ft_path}],
                        "contents": {"9": {"ct_id": "9", "name": "eraee.pdf", "content_type": "pdf2swf"}},
                    },
                    f,
                )

            captured_concat: list[str | None] = []

            def fake_render(**kwargs):
                captured_concat.append(kwargs.get("slides_concat_path"))
                with open(kwargs["output_filepath"], "wb") as out_f:
                    out_f.write(b"\x00" * 1024)
                return True

            with (
                patch("ac_converter.engine.probe_media", return_value=(True, False, 27.0)),
                patch(
                    "ac_converter.engine.fetch_session_assets",
                    return_value=FetchedAssets(pdf_paths={"9": pdf_path}, exported_files=[pdf_path]),
                ),
                patch("ac_converter.engine.render_session", side_effect=fake_render),
            ):
                engine = ConversionEngine(log_fn=lambda _m: None)
                cfg = JobConfig(output_dir=out_dir, output_name="rehab_class", output_format="mp4")
                res = engine.process_work_dir(work_dir, cfg)

            self.assertEqual(res.status, "ok")
            expected_bundle = os.path.join(out_dir, "rehab_class")
            self.assertEqual(res.output_path, os.path.join(expected_bundle, "rehab_class.mp4"))
            self.assertTrue(os.path.exists(os.path.join(expected_bundle, "eraee.pdf")))
            self.assertEqual(len(captured_concat), 1)
            self.assertIsNotNone(captured_concat[0])
            assert captured_concat[0] is not None
            self.assertTrue(os.path.exists(captured_concat[0]))

            # Running again without overwrite must skip cleanly
            res2 = engine.process_work_dir(work_dir, cfg)
            self.assertEqual(res2.status, "skipped")

    def test_cli_runs_on_directory_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = os.path.join(td, "my_class")
            out_dir = os.path.join(td, "out")
            os.makedirs(work_dir)
            with open(os.path.join(work_dir, "cameraVoip_0_1.flv"), "wb") as f:
                f.write(b"FLV" + b"\x00" * 2048)
            with open(os.path.join(work_dir, "mainstream.xml"), "w", encoding="utf-8") as f:
                f.write('<root><Message time="0">streamAdded cameraVoip_0_1</Message></root>')

            def fake_render(**kwargs):
                with open(kwargs["output_filepath"], "wb") as out_f:
                    out_f.write(b"\x00" * 512)
                return True

            with (
                patch("ac_converter.engine.probe_media", return_value=(True, False, 10.0)),
                patch("ac_converter.engine.render_session", side_effect=fake_render),
            ):
                rc = run_cli([work_dir, "-o", out_dir, "-f", "mp3", "-n", "audio_test"])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(os.path.join(out_dir, "audio_test.mp3")))



    def test_single_file_placed_directly_when_no_extra_assets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = os.path.join(td, "audio_only")
            out_dir = os.path.join(td, "out")
            os.makedirs(work_dir)
            os.makedirs(out_dir)

            with open(os.path.join(work_dir, "cameraVoip_0_1.flv"), "wb") as f:
                f.write(b"FLV" + b"\x00" * 2048)
            with open(os.path.join(work_dir, "mainstream.xml"), "w", encoding="utf-8") as f:
                f.write('<root><Message time="0">streamAdded cameraVoip_0_1</Message></root>')

            def fake_render(**kwargs):
                with open(kwargs["output_filepath"], "wb") as out_f:
                    out_f.write(b"\x00" * 512)
                return True

            with (
                patch("ac_converter.engine.probe_media", return_value=(True, False, 10.0)),
                patch("ac_converter.engine.render_session", side_effect=fake_render),
            ):
                engine = ConversionEngine(log_fn=lambda _m: None)
                cfg = JobConfig(output_dir=out_dir, output_name="solo_lecture", output_format="mp4")
                res = engine.process_work_dir(work_dir, cfg)

            self.assertEqual(res.status, "ok")
            # No slides exported -> placed directly in out_dir without subfolder!
            self.assertEqual(res.output_path, os.path.join(out_dir, "solo_lecture.mp4"))
            self.assertFalse(os.path.isdir(os.path.join(out_dir, "solo_lecture")))

    def test_default_output_dir_points_to_desktop_folder(self) -> None:
        from ac_converter.engine import DEFAULT_OUTPUT_FOLDER_NAME, get_default_output_dir

        d = get_default_output_dir()
        self.assertEqual(os.path.basename(d), DEFAULT_OUTPUT_FOLDER_NAME)


if __name__ == "__main__":
    unittest.main()
