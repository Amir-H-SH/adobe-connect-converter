"""Unit tests for URL parsing, filename sanitization, and launch-page metadata extraction."""

import http.server
import ssl
import threading
import unittest
import urllib.error
from unittest.mock import patch

from ac_converter.downloader_zip import classify_non_zip_response, download_zip_archive
from ac_converter.url_parser import (
    extract_launch_params,
    extract_page_title,
    fetch_session_metadata,
    parse_con_string,
    parse_con_strings,
    prepare_zip_download_request,
    sanitize_filename,
)


class TestURLParser(unittest.TestCase):
    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename("my:class/1?.mp4"), "my_class_1_")
        self.assertEqual(sanitize_filename("   "), "output_video")
        self.assertEqual(sanitize_filename("...lecture..."), "lecture")
        self.assertEqual(sanitize_filename("part1\\part2"), "part1_part2")
        self.assertEqual(sanitize_filename("CON"), "_CON")
        self.assertEqual(sanitize_filename("aux.pdf"), "_aux.pdf")
        self.assertEqual(sanitize_filename("lec\n01\tfinal.mp3"), "lec 01 final")

        long_fa = ("کلاس اصول تصویرنگاری پزشکی دانشگاه تبریز " * 8) + ".pdf"
        sanitized_fa = sanitize_filename(long_fa)
        self.assertTrue(sanitized_fa.endswith(".pdf"))
        self.assertLessEqual(len(sanitized_fa.encode("utf-8")), 180)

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

    def test_prepare_zip_url_unwraps_html5_player_and_output_index(self) -> None:
        url1, sess1 = prepare_zip_download_request(
            "https://online4.tabrizu.ac.ir/system/get-player?urlPath=/pqlz7mmoj417/&session=breez123"
        )
        self.assertEqual(
            url1,
            "https://online4.tabrizu.ac.ir/pqlz7mmoj417/output/meeting.zip?download=zip&session=breez123",
        )
        self.assertEqual(sess1, "breez123")

        url2, sess2 = prepare_zip_download_request(
            "https://online4.tabrizu.ac.ir/pqlz7mmoj417/output/index.htm?session=breez456"
        )
        self.assertEqual(
            url2,
            "https://online4.tabrizu.ac.ir/pqlz7mmoj417/output/meeting.zip?download=zip&session=breez456",
        )
        self.assertEqual(sess2, "breez456")

    def test_parse_con_strings_preserves_multiple_endpoints_and_prioritizes_direct(self) -> None:
        eps = parse_con_strings(
            "rtmpt://edge0.uni.ac.ir:443/,rtmps://edge1.uni.ac.ir:2443/?rtmp://localhost:8506/,rtmp://edge2.uni.ac.ir:1935/",
            "fallback.uni.ac.ir",
        )
        self.assertEqual(
            [(e.scheme, e.host, e.port) for e in eps],
            [
                ("rtmps", "edge1.uni.ac.ir", 2443),
                ("rtmp", "edge2.uni.ac.ir", 1935),
                ("rtmpt", "edge0.uni.ac.ir", 443),
            ],
        )

    def test_cookie_jar_updates_breezesession_across_fallback_request(self) -> None:
        seen_cookies: list[str] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen_cookies.append(self.headers.get("Cookie", ""))
                if "html-view=false" not in self.path:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Set-Cookie", "BREEZESESSION=refreshedTOKEN; Path=/")
                    self.end_headers()
                    self.wfile.write(b"<html><head><title>Physics 1</title></head><body>wrapper</body></html>")
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(
                        b"<script>var u='swfUrl=https://127.0.0.1/shell.swf?appInstance=7/1/output/&conStrings=rtmp://127.0.0.1:1935/';</script>"
                    )

            def log_message(self, format, *args):
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            meta = fetch_session_metadata(f"http://127.0.0.1:{port}/p1/?session=initialTOKEN")
            self.assertEqual(meta.session_token, "refreshedTOKEN")
            self.assertEqual(meta.title, "Physics 1")
            self.assertIn("BREEZESESSION=initialTOKEN", seen_cookies[0])
            self.assertIn("BREEZESESSION=refreshedTOKEN", seen_cookies[1])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_ssl_cert_error_falls_back_in_metadata_and_zip_downloader(self) -> None:
        import io
        import tempfile

        class _FakeResp:
            def __init__(self, payload: bytes, url: str = "https://uni.ac.ir/p1/"):
                self._buf = io.BytesIO(payload)
                self._url = url
                self.headers = {"Content-Type": "application/zip", "Content-Length": str(len(payload))}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def geturl(self) -> str:
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = {"count": 0}

        def _fake_build_opener(*handlers):
            class _Opener:
                def open(self, req, timeout=30):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise urllib.error.URLError(ssl.SSLCertVerificationError("self-signed cert"))
                    if req.full_url.endswith(".zip?download=zip"):
                        return _FakeResp(b"PK\x03\x04" + b"\x00" * 32, req.full_url)
                    return _FakeResp(
                        b"<script>swfUrl=https://uni.ac.ir/shell.swf?appInstance=7/9/output/&conStrings=rtmps://uni.ac.ir:2443/</script>",
                        req.full_url,
                    )

            return _Opener()

        with patch("ac_converter.url_parser.urllib.request.build_opener", side_effect=_fake_build_opener):
            meta = fetch_session_metadata("https://uni.ac.ir/p1/")
            self.assertEqual(meta.app_instance, "7/9/output/")
            self.assertEqual(calls["count"], 2)

            calls["count"] = 0
            with tempfile.TemporaryDirectory() as td:
                zp = f"{td}/out.zip"
                download_zip_archive("https://uni.ac.ir/p1/output/meeting.zip?download=zip", zp)
                self.assertEqual(calls["count"], 2)


if __name__ == "__main__":
    unittest.main()
