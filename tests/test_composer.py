"""Unit tests for FFmpeg command generation, slide+screenshare layering, and progress parsing."""

import io
import math
import os
import shutil
import struct
import tempfile
import threading
import unittest
import wave
from unittest.mock import patch

from PIL import Image

from ac_converter.composer import _pack_audio_tracks, build_ffmpeg_command, format_sec, probe_media, render_session
from ac_converter.models import SessionTimeline, SlideSegment, TimelineClip
from ac_converter.slide_renderer import write_ffmpeg_concat_file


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
            # Low-RAM sequential audio concat (no multi-GB adelay!)
            self.assertNotIn("adelay=", fc)
            self.assertIn("anullsrc=r=44100:cl=mono:d=5.000", fc)
            self.assertIn("anullsrc=r=44100:cl=mono:d=10.000", fc)
            self.assertIn("concat=n=5:v=0:a=1[out_a]", fc)
            self.assertNotIn("amix=", fc)
            # Slide base overlaid onto bg_black with eof_action=repeat
            self.assertIn("[bg_black][slides_v]overlay=eof_action=repeat:shortest=0[bg0]", fc)
            # Screenshare normalizes PTS & FPS before Lanczos scaling, overlaid on top of slides
            self.assertIn("[3:v]setpts=PTS-STARTPTS,fps=6,scale=1920:1080", fc)
            self.assertIn("enable='between(t,20.00,45.00)'[bg1]", fc)
            self.assertIn("[bg1]", cmd)
            self.assertIn("veryfast", cmd)
            self.assertIn("+faststart", cmd)
            self.assertIn("trim=duration=120.00[slides_v]", fc)
            self.assertIn("-t", cmd)
            self.assertIn("120.00", cmd)

    def test_overlapping_audio_clips_pack_into_minimal_concurrent_tracks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            clips = [
                TimelineClip("cameraVoip_0_1", "/a/1.flv", "cameraVoip", 0, 10000, 10.0),
                TimelineClip("cameraVoip_0_2", "/a/2.flv", "cameraVoip", 15000, 25000, 10.0),
                TimelineClip("cameraVoip_1_1", "/a/overlap.flv", "cameraVoip", 18000, 22000, 4.0),
                TimelineClip("cameraVoip_0_3", "/a/3.flv", "cameraVoip", 30000, 40000, 10.0),
            ]
            tracks = _pack_audio_tracks(clips, 40.0)
            # 3 sequential clips fit in Track 0; only the 1 overlapping clip opens Track 1
            self.assertEqual(len(tracks), 2)
            self.assertEqual([c.stem for _, c, _, _ in tracks[0]], ["cameraVoip_0_1", "cameraVoip_0_2", "cameraVoip_0_3"])
            self.assertEqual([c.stem for _, c, _, _ in tracks[1]], ["cameraVoip_1_1"])

            tl = SessionTimeline(total_duration_ms=40000, audio_clips=clips)
            _cmd, fc, _dur = build_ffmpeg_command(tl, os.path.join(td, "out.mp3"), td, output_format="mp3", ffmpeg_path="ffmpeg")
            self.assertNotIn("adelay=", fc)
            self.assertIn("[atrk_0][atrk_1]amix=inputs=2:", fc)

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

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg binary not installed")
    def test_real_ffmpeg_renders_multitrack_mp4_and_mp3(self) -> None:
        def _write_tone_wav(path: str, freq_hz: float, dur_s: float, sr: int = 22050) -> None:
            n = int(sr * dur_s)
            with wave.open(path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                samples = [
                    int(12000 * math.sin(2.0 * math.pi * freq_hz * (i / sr)))
                    for i in range(n)
                ]
                wf.writeframes(struct.pack(f"<{n}h", *samples))

        with tempfile.TemporaryDirectory() as td:
            w1 = os.path.join(td, "a1.wav")
            w2 = os.path.join(td, "a2.wav")
            w_ov = os.path.join(td, "aov.wav")
            _write_tone_wav(w1, 440.0, 0.8)
            _write_tone_wav(w2, 660.0, 0.8)
            _write_tone_wav(w_ov, 550.0, 0.5)

            s_img = os.path.join(td, "slide0.png")
            Image.new("RGB", (320, 180), (30, 80, 160)).save(s_img)
            segs = [SlideSegment(start_ms=0, end_ms=2500, ct_id="1", page_index=0, image_path=s_img)]
            concat_txt = write_ffmpeg_concat_file(segs, os.path.join(td, "slides_concat.txt"))

            tl = SessionTimeline(
                total_duration_ms=2500,
                audio_clips=[
                    TimelineClip("c1", w1, "cameraVoip", 200, 1000, 0.8),
                    TimelineClip("c2", w2, "cameraVoip", 1400, 2200, 0.8),
                    TimelineClip("cov", w_ov, "cameraVoip", 1500, 2000, 0.5),
                ],
                slide_segments=segs,
            )

            out_mp4 = os.path.join(td, "real_out.mp4")
            self.assertTrue(
                render_session(
                    tl,
                    out_mp4,
                    td,
                    output_format="mp4",
                    width=320,
                    height=180,
                    fps=6,
                    slides_concat_path=concat_txt,
                    log_fn=lambda _m: None,
                )
            )
            has_a, has_v, dur_mp4 = probe_media(out_mp4)
            self.assertTrue(has_a)
            self.assertTrue(has_v)
            self.assertAlmostEqual(dur_mp4, 2.5, delta=0.35)

            out_mp3 = os.path.join(td, "real_out.mp3")
            self.assertTrue(
                render_session(
                    tl,
                    out_mp3,
                    td,
                    output_format="mp3",
                    log_fn=lambda _m: None,
                )
            )
            has_a3, has_v3, dur_mp3 = probe_media(out_mp3)
            self.assertTrue(has_a3)
            self.assertFalse(has_v3)
            self.assertAlmostEqual(dur_mp3, 2.5, delta=0.35)


if __name__ == "__main__":
    unittest.main()
