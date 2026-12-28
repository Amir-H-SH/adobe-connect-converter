"""Headless unit tests for GUI helper functions, main.py routing, and PyInstaller build command."""

import os
import tempfile
import unittest
from unittest.mock import patch

import main as app_main
from ac_converter.ui.app import (
    FALLBACK_UI_THEMES,
    MODE_MAP,
    classify_log_tag,
    classify_target,
    load_batch_file,
    parse_dropped_paths,
    resolve_unique_queue_name,
)
from scripts.build_exe import build_pyinstaller_command, find_default_icon


class TestUIAndPackaging(unittest.TestCase):
    def test_parse_dropped_paths_handles_braces_and_spaces(self) -> None:
        raw = r"{/home/user/My Classes/lecture 01.zip} /home/user/simple.zip {C:\Users\Me\class 2.zip}"
        self.assertEqual(
            parse_dropped_paths(raw),
            [
                "/home/user/My Classes/lecture 01.zip",
                "/home/user/simple.zip",
                r"C:\Users\Me\class 2.zip",
            ],
        )
        self.assertEqual(parse_dropped_paths(""), [])

    def test_classify_target_url_zip_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kind_d, name_d = classify_target(td)
            self.assertEqual(kind_d, "dir")
            self.assertTrue(len(name_d) > 0)

            zip_p = os.path.join(td, "Session 03.zip")
            with open(zip_p, "wb") as f:
                f.write(b"PK\x03\x04")
            kind_z, name_z = classify_target(zip_p)
            self.assertEqual(kind_z, "zip")
            self.assertEqual(name_z, "Session 03")

        kind_u, name_u = classify_target("https://online3.tabrizu.ac.ir/pa1a2ieus15k/?page=m&session=abc")
        self.assertEqual(kind_u, "url")
        self.assertEqual(name_u, "pa1a2ieus15k")

    def test_load_batch_file_ignores_comments_and_blanks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bf = os.path.join(td, "urls.txt")
            with open(bf, "w", encoding="utf-8") as f:
                f.write("# comment\n\nhttps://a.edu/p1/?session=1\n  \n./local.zip\n")
            self.assertEqual(load_batch_file(bf), ["https://a.edu/p1/?session=1", "./local.zip"])

    def test_main_entry_routing(self) -> None:
        with patch("ac_converter.ui.app.launch_gui") as mock_gui, patch(
            "ac_converter.cli.run_cli", return_value=0
        ) as mock_cli:
            self.assertEqual(app_main.main([]), 0)
            mock_gui.assert_called_once()
            mock_cli.assert_not_called()

            self.assertEqual(app_main.main(["--cli", "--version"]), 0)
            mock_cli.assert_called_once_with(["--version"])

            mock_cli.reset_mock()
            self.assertEqual(app_main.main(["https://example.com/p1/"]), 0)
            mock_cli.assert_called_once_with(["https://example.com/p1/"])

    def test_build_pyinstaller_command(self) -> None:
        cmd = build_pyinstaller_command(name="MyApp", onefile=True, console=False, ffmpeg_path="/usr/bin/ffmpeg")
        self.assertIn("--onefile", cmd)
        self.assertIn("--windowed", cmd)
        self.assertIn("pypdfium2", cmd)
        self.assertIn("sv_ttk", cmd)
        self.assertIn("--add-binary", cmd)
        self.assertEqual(cmd[-1], "main.py")



    def test_classify_log_tag(self) -> None:
        self.assertEqual(classify_log_tag("[+] Done!"), "ok")
        self.assertEqual(classify_log_tag("[!] Error happened"), "err")
        self.assertEqual(classify_log_tag("[-] Skipped silent file"), "warn")
        self.assertEqual(classify_log_tag("[*] Downloading..."), "info")
        self.assertEqual(classify_log_tag("=" * 40), "sep")
        self.assertEqual(classify_log_tag("plain text"), "normal")



    def test_persian_shaping_and_bidi_visual_order(self) -> None:
        from ac_converter.bidi_ui import format_ui_text, reshape_persian_arabic

        # Lam + Alef after Keheh in "کلاس" must produce Keheh-initial + Lam-Alef-final + Seen-isolated
        shaped = reshape_persian_arabic("کلاس")
        self.assertEqual(shaped, "\uFB90\uFEFC\uFEB1")

        # RTL class name with "_12": "12_" moves to left, digits stay "12" (not "21")
        vis = format_ui_text("کلاس اصول تصویرنگاری پزشکی_12", force=True)
        self.assertTrue(vis.startswith("12_"))
        self.assertIn("\uFEB1\uFEFC\uFB90", vis)  # reversed shaped "کلاس"

        # Mixed LTR log line keeps English LTR order while shaping/reversing only the embedded Persian span
        log_vis = format_ui_text("[+] Done! 'کلاس' created", force=True)
        self.assertTrue(log_vis.startswith("[+] Done! '"))
        self.assertTrue(log_vis.endswith("' created"))
        self.assertIn("\uFEB1\uFEFC\uFB90", log_vis)

        # Pure English text stays completely untouched
        self.assertEqual(format_ui_text("Hello World 123", force=True), "Hello World 123")



    def test_find_default_icon_and_pyinstaller_bundles_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            assets_d = os.path.join(td, "assets")
            os.makedirs(assets_d)
            ico_p = os.path.join(assets_d, "my_logo.ico")
            with open(ico_p, "wb") as f:
                f.write(b"\x00\x00\x01\x00")

            found = find_default_icon(td)
            self.assertEqual(found, ico_p)

            cmd = build_pyinstaller_command(icon_path=found, assets_dir=assets_d)
            self.assertIn("--icon", cmd)
            self.assertIn(os.path.abspath(ico_p), cmd)
            self.assertIn("--add-data", cmd)



    def test_main_handles_none_std_streams_in_windowed_exe(self) -> None:
        import sys as _sys

        orig_out, orig_err = _sys.stdout, _sys.stderr
        try:
            _sys.stdout = None  # type: ignore[assignment]
            _sys.stderr = None  # type: ignore[assignment]
            with self.assertRaises(SystemExit) as ctx:
                app_main.main(["--cli", "--version"])
            self.assertEqual(ctx.exception.code, 0)
        finally:
            if _sys.stdout is not None and _sys.stdout is not orig_out:
                _sys.stdout.close()
            if _sys.stderr is not None and _sys.stderr is not orig_err:
                _sys.stderr.close()
            _sys.stdout, _sys.stderr = orig_out, orig_err



    def test_compute_window_geometry_scales_and_clamps_for_hidpi(self) -> None:
        from ac_converter.ui.app import compute_window_geometry

        # Standard 100% DPI on 1920x1080
        self.assertEqual(compute_window_geometry(920, 720, 1920, 1080, 1.0), (920, 720))

        # 150% DPI on 1920x1080 laptop: width scales to 1380, height clamps cleanly inside 1080 - 135 = 945
        w150, h150 = compute_window_geometry(920, 720, 1920, 1080, 1.5)
        self.assertEqual(w150, 1380)
        self.assertEqual(h150, 945)

        # 200% DPI on 4K display (3840x2160): full 2x scale fits comfortably
        self.assertEqual(compute_window_geometry(920, 720, 3840, 2160, 2.0), (1840, 1440))

    def test_resolve_unique_queue_name_and_auto_mode_map(self) -> None:
        self.assertEqual(MODE_MAP["Auto (RTMPS -> ZIP)"], "auto")
        existing = ["فیزیک ۱", "Lecture_A"]
        self.assertEqual(resolve_unique_queue_name(existing, "فیزیک ۱"), "فیزیک ۱_2")
        existing.append("فیزیک ۱_2")
        self.assertEqual(resolve_unique_queue_name(existing, "فیزیک ۱"), "فیزیک ۱_3")
        self.assertEqual(resolve_unique_queue_name(existing, "lecture_a"), "lecture_a_2")

    def test_persian_bidi_mixed_ltr_log_with_numbers_and_brackets(self) -> None:
        from ac_converter.bidi_ui import format_ui_text, reshape_persian_arabic

        # 1) Embedded numbered Persian title inside English log line:
        # Reading right-to-left must be "جلسه" (right) -> "۲" -> "فیزیک" -> "۱" (left)
        line = format_ui_text("[*] Detected session title: جلسه ۲ فیزیک ۱", force=True)
        self.assertTrue(line.startswith("[*] Detected session title: "))
        shaped_jalseh_rev = "".join(reversed(reshape_persian_arabic("جلسه")))
        shaped_fizik_rev = "".join(reversed(reshape_persian_arabic("فیزیک")))
        self.assertIn(shaped_jalseh_rev, line)
        self.assertIn(shaped_fizik_rev, line)
        self.assertLess(line.index(shaped_fizik_rev), line.index(shaped_jalseh_rev))
        self.assertLess(line.index("۱"), line.index(shaped_fizik_rev))

        # 2) Embedded Persian title with parentheses & digit inside English log line:
        # Parentheses must stay balanced '(' before ')', never '...) ...)'
        br_line = format_ui_text("[+] Done! 'کلاس (گروه ۱)' created", force=True)
        self.assertTrue(br_line.startswith("[+] Done! '"))
        self.assertTrue(br_line.endswith("' created"))
        self.assertEqual(br_line.count("("), 1)
        self.assertEqual(br_line.count(")"), 1)
        self.assertLess(br_line.index("("), br_line.index(")"))

        # 3) RTL line ending with parenthesized English acronym "(AI)"
        rtl_en = format_ui_text("کلاس هوش مصنوعی (AI)", force=True)
        self.assertTrue(rtl_en.startswith("(AI)"))

    def test_fallback_dark_and_light_palettes_complete(self) -> None:
        required_keys = {
            "bg",
            "surface",
            "input_bg",
            "fg",
            "muted_fg",
            "border",
            "btn_bg",
            "btn_active",
            "accent",
            "accent_active",
            "select_bg",
        }
        self.assertTrue(required_keys.issubset(FALLBACK_UI_THEMES["dark"].keys()))
        self.assertTrue(required_keys.issubset(FALLBACK_UI_THEMES["light"].keys()))
        self.assertNotEqual(FALLBACK_UI_THEMES["dark"]["bg"], FALLBACK_UI_THEMES["light"]["bg"])


if __name__ == "__main__":
    unittest.main()
