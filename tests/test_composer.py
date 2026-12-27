"""Unit tests for FFmpeg command generation, slide+screenshare layering, and progress parsing."""

import io
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from ac_converter.composer import build_ffmpeg_command, format_sec, render_session
from ac_converter.models import SessionTimeline, SlideSegment, TimelineClip


class _FakeProcess:
    def __init__(self, lines: list[str], output_path: str, retcode: int = 0):
        self.stdout = io.StringIO("\n".join(lines) + "\n")
        self._output_path = output_path
        self._retcode = retcode
        self.terminated = False

    def poll(self):
        return self._retcode if self.terminated else None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True

    def wait(self, timeout=None):
        if self._retcode == 0 and not self.terminated:
            with open(self._output_path, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        return self._retcode


class TestComposer(unittest.TestCase):
    def test_format_sec(self) -> None:
        self.assertEqual(format_sec(0), "00:00:00")
        self.assertEqual(format_sec(65.9), "00:01:05")
        self.assertEqual(format_sec(3661), "01:01:01")

    def test_build_mp4_with_slides_and_screenshare(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            concat_p = os.path.join(td, "slides_concat.txt")
            with open(concat_p, "w", encoding="utf-8") as f:
                f.write("ffconcat version 1.0\n")

            tl = SessionTimeline(
                total_duration_ms=120000,
                audio_clips=[
                    TimelineClip("cameraVoip_0_3", "/a/a1.flv", "cameraVoip", 5000, 60000, 55.0),
                    TimelineClip("cameraVoip_0_4", "/a/a2.flv", "cameraVoip", 70000, 115000, 45.0),
                ],
                video_clips=[
                    TimelineClip("screenshare_1_2", "/v/s1.flv", "screenshare", 20000, 45000, 25.0),
                ],
                slide_segments=[
                    SlideSegment(start_ms=0, end_ms=120000, ct_id="9", page_index=0),
                ],
            )
            out_mp4 = os.path.join(td, "out.mp4")
            cmd, fc, dur = build_ffmpeg_command(
                tl,
                out_mp4,
                td,
                output_format="mp4",
                width=1920,
                height=1080,
                fps=6,
                slides_concat_path=concat_p,
                ffmpeg_path="ffmpeg",
            )
            self.assertAlmostEqual(dur, 120.0, places=2)
            # Concat slide input must be present
            self.assertIn("-f", cmd)
            self.assertIn("concat", cmd)
            self.assertIn(concat_p, cmd)
            # Audio adelay + amix
            self.assertIn("adelay=5000:all=1", fc)
            self.assertIn("adelay=70000:all=1", fc)
            self.assertIn("amix=inputs=3", fc)
            # Slide base overlaid onto bg_black with eof_action=repeat
            self.assertIn("[bg_black][slides_v]overlay=eof_action=repeat:shortest=0[bg0]", fc)
            # Screenshare overlaid on top of slides [bg0] -> [bg1]
            self.assertIn("enable='between(t,20.00,45.00)'[bg1]", fc)
            self.assertIn("[bg1]", cmd)
            self.assertIn("+faststart", cmd)
            self.assertIn("trim=duration=120.00[slides_v]", fc)
            self.assertIn("-t", cmd)
            self.assertIn("120.00", cmd)

    def test_build_mp3_audio_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tl = SessionTimeline(
                total_duration_ms=40000,
                audio_clips=[
                    TimelineClip("cameraVoip_0_1", "/a/a1.flv", "cameraVoip", 1000, 40000, 39.0),
                ],
            )
            out_mp3 = os.path.join(td, "out.mp3")
            cmd, fc, dur = build_ffmpeg_command(
                tl, out_mp3, td, output_format="mp3", ffmpeg_path="ffmpeg"
            )
            self.assertAlmostEqual(dur, 40.0, places=2)
            self.assertIn("-vn", cmd)
            self.assertIn("libmp3lame", cmd)
            self.assertNotIn("color=c=black", fc)
            self.assertNotIn("[bg0]", fc)

    def test_render_session_progress_and_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tl = SessionTimeline(
                total_duration_ms=10000,
                audio_clips=[
                    TimelineClip("cameraVoip_0_1", "/a/a1.flv", "cameraVoip", 0, 10000, 10.0),
                ],
            )
            out_mp4 = os.path.join(td, "lecture.mp4")
            fake_lines = ["out_time_us=5000000", "progress=continue", "progress=end"]
            progress_updates: list[tuple[float, float, float]] = []

            with patch(
                "ac_converter.composer.subprocess.Popen",
                return_value=_FakeProcess(fake_lines, out_mp4, retcode=0),
            ):
                ok = render_session(
                    tl,
                    out_mp4,
                    td,
                    log_fn=lambda _m: None,
                    progress_fn=lambda c, t, p: progress_updates.append((c, t, p)),
                    ffmpeg_path="ffmpeg",
                )

            self.assertTrue(ok)
            self.assertTrue(os.path.exists(out_mp4))
            self.assertEqual(len(progress_updates), 2)
            self.assertAlmostEqual(progress_updates[0][2], 50.0, places=1)
            self.assertAlmostEqual(progress_updates[1][2], 100.0, places=1)

    def test_render_session_cancel_cleans_incomplete_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tl = SessionTimeline(
                total_duration_ms=10000,
                audio_clips=[
                    TimelineClip("cameraVoip_0_1", "/a/a1.flv", "cameraVoip", 0, 10000, 10.0),
                ],
            )
            out_mp4 = os.path.join(td, "cancelled.mp4")
            with open(out_mp4, "wb") as f:
                f.write(b"partial")
            cancel_ev = threading.Event()
            cancel_ev.set()

            ok = render_session(
                tl,
                out_mp4,
                td,
                log_fn=lambda _m: None,
                cancel_event=cancel_ev,
                ffmpeg_path="ffmpeg",
            )
            self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
