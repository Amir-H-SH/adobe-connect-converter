"""Unit tests for URL parsing, filename sanitization, and launch-page metadata extraction."""

import unittest

from ac_converter.downloader_zip import classify_non_zip_response
from ac_converter.url_parser import (
    extract_launch_params,
    extract_page_title,
    parse_con_string,
    prepare_zip_download_request,
    sanitize_filename,
)


class TestURLParser(unittest.TestCase):
    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename("my:class/1?.mp4"), "my_class_1_")
        self.assertEqual(sanitize_filename("   "), "output_video")
        self.assertEqual(sanitize_filename("...lecture..."), "lecture")
        self.assertEqual(sanitize_filename("part1\\part2"), "part1_part2")

    def test_prepare_zip_download_request_preserves_session(self) -> None:
        url, sess = prepare_zip_download_request(
            "https://online4.tabrizu.ac.ir/pqlz7mmoj417/?page=m&session=breezDEMO123"
        )
        self.assertEqual(
            url,
            "https://online4.tabrizu.ac.ir/pqlz7mmoj417/output/meeting.zip?download=zip&session=breezDEMO123",
        )
        self.assertEqual(sess, "breezDEMO123")

    def test_prepare_zip_download_request_adds_https(self) -> None:
        url, sess = prepare_zip_download_request("online4.tabrizu.ac.ir/p1234/")
        self.assertEqual(url, "https://online4.tabrizu.ac.ir/p1234/output/meeting.zip?download=zip")
        self.assertIsNone(sess)

    def test_extract_launch_params_ac11(self) -> None:
        sample_html = (
            '<script>var x = "http://localhost:10042/launchApp?https://online4.tabrizu.ac.ir/common/meetinghtml/index.html?'
            "swfUrl=https%3A%2F%2Fonline4.tabrizu.ac.ir%2Fcommon%2FmeetingAS3%2Fshell%2Fshell.swf"
            "%3Fhost%3Donline4.tabrizu.ac.ir"
            "%26sco-id%3D4248416"
            "%26session%3DbreezDEMO12345"
            "%26ticket%3DdemoTicket999"
            "%26appInstance%3D7%2F4248416-1%2Foutput%2F"
            "%26ott%3DdemoOtt01"
            "%26conStrings%3Drtmps%253A%252F%252Fonline4.tabrizu.ac.ir%253A2443%252F%253Frtmp%253A%252F%252Flocalhost%253A8506%252F"
            "%26streamName%3D%2Fcontent%2F7%2F4248416-1%2Foutput%2F"
            '&mode=auto";</script>'
        )
        params = extract_launch_params(sample_html)
        self.assertEqual(params["host"], "online4.tabrizu.ac.ir")
        self.assertEqual(params["session"], "breezDEMO12345")
        self.assertEqual(params["ticket"], "demoTicket999")
        self.assertEqual(params["appInstance"], "7/4248416-1/output/")
        self.assertEqual(params["swfUrl"], "https://online4.tabrizu.ac.ir/common/meetingAS3/shell/shell.swf")

        ep = parse_con_string(params["conStrings"], params["host"])
        self.assertEqual(ep.scheme, "rtmps")
        self.assertEqual(ep.host, "online4.tabrizu.ac.ir")
        self.assertEqual(ep.port, 2443)
        self.assertTrue(ep.use_tls)
        self.assertEqual(ep.origin_prefix, "rtmp://localhost:8506/")

    def test_classify_non_zip_response(self) -> None:
        self.assertIn(
            "Permission denied",
            classify_non_zip_response(b"<html>You do not have permission</html>", "text/html"),
        )
        self.assertIn(
            "Login required",
            classify_non_zip_response(b'<html><input type="password"/>login</html>', "text/html"),
        )



    def test_extract_page_title_persian_and_ignores_generic(self) -> None:
        html_fa = "<html><head><title>کلاس اصول تصویرنگاری پزشکی_2</title></head></html>"
        self.assertEqual(extract_page_title(html_fa), "کلاس اصول تصویرنگاری پزشکی_2")

        html_brand = "<html><head><title>Signal Processing Lec 4 - Adobe Connect</title></head></html>"
        self.assertEqual(extract_page_title(html_brand), "Signal Processing Lec 4")

        html_login = "<html><head><title>Adobe Connect Central Login</title></head></html>"
        self.assertEqual(extract_page_title(html_login), "")


if __name__ == "__main__":
    unittest.main()
