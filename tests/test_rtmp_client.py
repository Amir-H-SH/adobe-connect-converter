"""Unit and local-socket integration tests for AMF0 codec, entity extraction, and RTMPClient."""

import json
import os
import socket
import struct
import tempfile
import threading
import unittest

from ac_converter import downloader_rtmp as rd
from ac_converter.models import RTMPEndpoint, SessionMeta


def _srv_recv_exact(conn: socket.socket, n: int, buf: bytearray) -> bytes:
    while len(buf) < n:
        c = conn.recv(4096)
        if not c:
            raise EOFError()
        buf.extend(c)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _srv_send_chunked(
    conn: socket.socket,
    csid: int,
    msg_type: int,
    msid: int,
    payload: bytes,
    ts: int = 0,
    chunk_size: int = 128,
) -> None:
    total = len(payload)
    off = 0
    first = True
    while off < total or (first and total == 0):
        part = payload[off : off + chunk_size]
        if first:
            hdr = bytes([
                csid & 0x3F,
                (ts >> 16) & 0xFF,
                (ts >> 8) & 0xFF,
                ts & 0xFF,
                (total >> 16) & 0xFF,
                (total >> 8) & 0xFF,
                total & 0xFF,
                msg_type,
            ]) + struct.pack("<I", msid)
            first = False
        else:
            hdr = bytes([(3 << 6) | (csid & 0x3F)])
        conn.sendall(hdr + part)
        off += len(part)
        if total == 0:
            break


class TestRTMPClient(unittest.TestCase):
    def test_amf0_roundtrip(self) -> None:
        sample = [
            "connect",
            1.0,
            {
                "app": "?rtmp://localhost:8506/flvplayeras3app/7/4248416-1/output",
                "fpad": False,
                "flag": True,
                "nothing": None,
                "arr": [1.0, "two", {"nested": "ok"}],
                "longstr": "X" * 70000,
            },
        ]
        decoded = rd.amf0_decode_all(rd.amf0_encode_many(*sample))
        self.assertEqual(decoded, sample)

    def test_connect_candidates_prioritize_ticket_and_ott(self) -> None:
        meta = SessionMeta(
            raw_url="https://online4.tabrizu.ac.ir/p1/",
            page_url="https://online4.tabrizu.ac.ir/p1/",
            host="online4.tabrizu.ac.ir",
            rtmp=RTMPEndpoint(
                scheme="rtmps",
                host="online4.tabrizu.ac.ir",
                port=2443,
                use_tls=True,
                origin_prefix="rtmp://localhost:8506/",
            ),
            app_instance="7/4248416-1/output/",
            stream_name="/content/7/4248416-1/output/",
            session_token="breezDEMO",
            ticket="demoTicket",
            ott="demoOtt",
        )
        cands = rd.build_connect_candidates(meta)
        # Candidate #1 must be edge-origin app with ticket extra_arg
        self.assertEqual(cands[0][0], "?rtmp://localhost:8506/flvplayeras3app/7/4248416-1/output")
        self.assertEqual(cands[0][3], ("demoTicket",))

    def test_extract_session_entities(self) -> None:
        events = [
            {
                "time_ms": 0,
                "values": [
                    "playEvent",
                    {
                        "name": "layoutManagerSerialized",
                        "layouts": {
                            "L1": {
                                "modules": {
                                    "20": {"indexInfo": {"fileName": "FtContent1", "type": "FtContent"}},
                                    "2": {"indexInfo": {"fileName": "FtChat0", "type": "FtChat"}},
                                }
                            }
                        },
                    },
                ],
            },
            {
                "time_ms": 15376,
                "values": [
                    "playEvent",
                    {
                        "name": "StreamManagerId_Mainstream",
                        "streamAdded": {
                            "streamId": "cameraVoip_0",
                            "streamName": "/cameraVoip_0_3",
                            "streamType": "cameraVoip",
                        },
                    },
                ],
            },
            {
                "time_ms": 48901,
                "values": [
                    "playEvent",
                    {
                        "name": "StreamManagerId_Mainstream",
                        "streamRemoved": {
                            "streamId": "cameraVoip_0",
                            "streamName": "/cameraVoip_0_3",
                            "streamType": "cameraVoip",
                        },
                    },
                ],
            },
            {
                "time_ms": 296722,
                "values": [
                    "playEvent",
                    {
                        "name": "ContentManagerId_Mainstream",
                        "setContentSo": {
                            "newValue": {
                                "ctID": 8.0,
                                "documentDescriptor": {
                                    "theName": "slides.pptx",
                                    "theType": "producer-hybrid",
                                    "playbackFileNameHTMLClient": "/_a7/pxg24akgz2cg/default/viewer.swf",
                                    "totalSlides": 13,
                                    "contentW": 960,
                                    "contentH": 550,
                                },
                            },
                            "oldValue": {
                                "ctID": 8.0,
                                "documentDescriptor": {
                                    "theName": "stale_old.pptx",
                                    "theType": "producer-hybrid",
                                    "playbackFileNameHTMLClient": "/_a7/stale_old/default/viewer.swf",
                                },
                            }
                        },
                    },
                ],
            },
        ]
        media, pods, contents = rd.extract_session_entities(events)
        # Only the exact streamName cameraVoip_0_3 must be extracted (NOT cameraVoip_0 or cameraVoip)
        self.assertEqual([m.stem for m in media], ["cameraVoip_0_3"])
        self.assertEqual(media[0].start_ms, 15376)
        self.assertEqual(media[0].end_ms, 48901)
        self.assertEqual([p.file_name for p in pods], ["FtContent1"])
        self.assertIn("8", contents)
        self.assertEqual(contents["8"].content_type, "producer-hybrid")
        self.assertEqual(contents["8"].total_slides, 13)
        self.assertEqual(contents["8"].name, "slides.pptx")

    def test_extract_session_entities_isolates_stream_removed_and_updates_deferred_start(self) -> None:
        events = [
            # Initial state table at t=15ms lists screenshare_1_2 and a placeholder for cameraVoip_0_7
            {
                "time_ms": 15,
                "values": [
                    "playEvent",
                    {
                        "name": "StreamManagerId_Mainstream",
                        "activeStreams": {
                            "s1": {"streamName": "/screenshare_1_2", "streamType": "screenshare"},
                            "a7": {"streamName": "/cameraVoip_0_7", "streamType": "cameraVoip"},
                        },
                        "streamAdded": {
                            "streamName": "/cameraVoip_0_1",
                            "streamType": "cameraVoip",
                        },
                    },
                ],
            },
            # At t=50000ms cameraVoip_0_1 is removed while screenshare_1_2 is still in activeStreams
            {
                "time_ms": 50000,
                "values": [
                    "playEvent",
                    {
                        "name": "StreamManagerId_Mainstream",
                        "activeStreams": {
                            "s1": {"streamName": "/screenshare_1_2", "streamType": "screenshare"},
                        },
                        "streamRemoved": {
                            "streamName": "/cameraVoip_0_1",
                            "streamType": "cameraVoip",
                        },
                    },
                ],
            },
            # At t=70000ms cameraVoip_0_7 actually starts via explicit streamAdded
            {
                "time_ms": 70000,
                "values": [
                    "playEvent",
                    {
                        "name": "StreamManagerId_Mainstream",
                        "streamAdded": {
                            "streamName": "/cameraVoip_0_7",
                            "streamType": "cameraVoip",
                        },
                    },
                ],
            },
        ]
        media, _pods, _contents = rd.extract_session_entities(events)
        by_stem = {m.stem: m for m in media}

        self.assertEqual(by_stem["cameraVoip_0_1"].start_ms, 15)
        self.assertEqual(by_stem["cameraVoip_0_1"].end_ms, 50000)
        # screenshare_1_2 must NOT inherit streamRemoved from cameraVoip_0_1!
        self.assertEqual(by_stem["screenshare_1_2"].start_ms, 15)
        self.assertIsNone(by_stem["screenshare_1_2"].end_ms)
        # cameraVoip_0_7 start_ms must update to its explicit streamAdded timestamp (70000)
        self.assertEqual(by_stem["cameraVoip_0_7"].start_ms, 70000)
        self.assertIsNone(by_stem["cameraVoip_0_7"].end_ms)

    def test_rtmp_multi_endpoint_failover(self) -> None:
        # Allocate and immediately close a socket to obtain a guaranteed closed local port
        dead_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        dead_sock.bind(("127.0.0.1", 0))
        dead_port = dead_sock.getsockname()[1]
        dead_sock.close()

        ready = threading.Event()
        port_holder: list[int] = []

        def run_server() -> None:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(2)
            port_holder.append(srv.getsockname()[1])
            ready.set()
            conn, _ = srv.accept()
            buf = bytearray()
            try:
                assert _srv_recv_exact(conn, 1, buf) == b"\x03"
                c1 = _srv_recv_exact(conn, 1536, buf)
                s1 = b"\x00" * 8 + b"\x55" * 1528
                conn.sendall(b"\x03" + s1 + c1)
                assert _srv_recv_exact(conn, 1536, buf) == s1

                in_cs = 128
                states: dict[int, list] = {}
                next_sid = 1

                def read_msg():
                    nonlocal in_cs
                    while True:
                        b0 = _srv_recv_exact(conn, 1, buf)[0]
                        fmt = (b0 >> 6) & 3
                        csid = b0 & 0x3F
                        st = states.setdefault(csid, [0, 0, 0, 0, bytearray()])
                        if fmt == 0:
                            h = _srv_recv_exact(conn, 11, buf)
                            st[0] = (h[0] << 16) | (h[1] << 8) | h[2]
                            st[1] = (h[3] << 16) | (h[4] << 8) | h[5]
                            st[2] = h[6]
                            st[3] = struct.unpack("<I", h[7:11])[0]
                            st[4].clear()
                        rem = st[1] - len(st[4])
                        st[4].extend(_srv_recv_exact(conn, min(rem, in_cs), buf))
                        if len(st[4]) == st[1]:
                            data = bytes(st[4])
                            st[4].clear()
                            if st[2] == 1:
                                in_cs = struct.unpack(">I", data[:4])[0]
                                continue
                            return st[2], st[0], st[3], data

                while True:
                    try:
                        mtype, _ts, msid, data = read_msg()
                    except EOFError:
                        break
                    if mtype != 20:
                        continue
                    vals = rd.amf0_decode_all(data)
                    cmd, tx = vals[0], vals[1]
                    if cmd == "connect":
                        res = rd.amf0_encode_many("_result", tx, {}, {"code": "NetConnection.Connect.Success"})
                        _srv_send_chunked(conn, 3, 20, 0, res)
                    elif cmd == "createStream":
                        sid = next_sid
                        next_sid += 1
                        res = rd.amf0_encode_many("_result", tx, None, float(sid))
                        _srv_send_chunked(conn, 3, 20, 0, res)
                    elif cmd == "play":
                        sname = vals[3]
                        if sname == "mainstream":
                            e1 = rd.amf0_encode_many(
                                "playEvent",
                                {"streamAdded": {"streamName": "/cameraVoip_0_1", "streamType": "cameraVoip"}},
                            )
                            _srv_send_chunked(conn, 5, 18, msid, e1, ts=0)
                        elif sname == "cameraVoip_0_1":
                            _srv_send_chunked(conn, 5, 8, msid, b"\xaf\x00\x11\x90", ts=0)
                            _srv_send_chunked(conn, 5, 8, msid, b"\xaf\x01" + b"\xbb" * 256, ts=20)
                        _srv_send_chunked(conn, 2, 4, 0, struct.pack(">HI", 1, msid))
                        stop = rd.amf0_encode_many("onStatus", 0.0, None, {"code": "NetStream.Play.Stop"})
                        _srv_send_chunked(conn, 5, 20, msid, stop)
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=run_server, daemon=True)
        t.start()
        ready.wait(5)
        live_port = port_holder[0]

        ep_dead = RTMPEndpoint(scheme="rtmp", host="127.0.0.1", port=dead_port, use_tls=False)
        ep_live = RTMPEndpoint(scheme="rtmp", host="127.0.0.1", port=live_port, use_tls=False)
        orig_fetch = rd.fetch_session_metadata
        rd.fetch_session_metadata = lambda *a, **kw: SessionMeta(
            raw_url="http://127.0.0.1/demo",
            page_url="http://127.0.0.1/demo",
            host="127.0.0.1",
            rtmp=ep_dead,
            rtmp_endpoints=[ep_dead, ep_live],
            app_instance="7/1/output/",
            ticket="demoTicket",
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                result = rd.download_recording_via_rtmps("http://127.0.0.1/demo", td, log_fn=lambda _m: None)
                self.assertEqual(result.meta.rtmp.port, live_port)
                self.assertEqual(len(result.media_streams), 1)
                self.assertTrue(os.path.exists(result.media_streams[0].filepath))
        finally:
            rd.fetch_session_metadata = orig_fetch
            t.join(timeout=3)

    def test_end_to_end_mock_rtmp_download_with_pod_stream(self) -> None:
        ready = threading.Event()
        port_holder: list[int] = []

        def run_server() -> None:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            port_holder.append(srv.getsockname()[1])
            ready.set()
            conn, _ = srv.accept()
            buf = bytearray()
            try:
                assert _srv_recv_exact(conn, 1, buf) == b"\x03"
                c1 = _srv_recv_exact(conn, 1536, buf)
                s1 = b"\x00" * 8 + b"\x33" * 1528
                conn.sendall(b"\x03" + s1 + c1)
                assert _srv_recv_exact(conn, 1536, buf) == s1

                in_cs = 128
                states: dict[int, list] = {}
                next_sid = 1

                def read_msg():
                    nonlocal in_cs
                    while True:
                        b0 = _srv_recv_exact(conn, 1, buf)[0]
                        fmt = (b0 >> 6) & 3
                        csid = b0 & 0x3F
                        st = states.setdefault(csid, [0, 0, 0, 0, bytearray()])
                        if fmt == 0:
                            h = _srv_recv_exact(conn, 11, buf)
                            st[0] = (h[0] << 16) | (h[1] << 8) | h[2]
                            st[1] = (h[3] << 16) | (h[4] << 8) | h[5]
                            st[2] = h[6]
                            st[3] = struct.unpack("<I", h[7:11])[0]
                            st[4].clear()
                        rem = st[1] - len(st[4])
                        st[4].extend(_srv_recv_exact(conn, min(rem, in_cs), buf))
                        if len(st[4]) == st[1]:
                            data = bytes(st[4])
                            st[4].clear()
                            if st[2] == 1:
                                in_cs = struct.unpack(">I", data[:4])[0]
                                continue
                            return st[2], st[0], st[3], data

                while True:
                    try:
                        mtype, ts, msid, data = read_msg()
                    except EOFError:
                        break
                    if mtype != 20:
                        continue
                    vals = rd.amf0_decode_all(data)
                    cmd, tx = vals[0], vals[1]
                    if cmd == "connect":
                        res = rd.amf0_encode_many("_result", tx, {}, {"code": "NetConnection.Connect.Success"})
                        _srv_send_chunked(conn, 3, 20, 0, res)
                    elif cmd == "createStream":
                        sid = next_sid
                        next_sid += 1
                        res = rd.amf0_encode_many("_result", tx, None, float(sid))
                        _srv_send_chunked(conn, 3, 20, 0, res)
                    elif cmd == "play":
                        sname = vals[3]
                        if sname == "mainstream":
                            e1 = rd.amf0_encode_many(
                                "playEvent",
                                {"modules": {"20": {"indexInfo": {"fileName": "FtContent1", "type": "FtContent"}}}},
                            )
                            e2 = rd.amf0_encode_many(
                                "playEvent",
                                {"streamAdded": {"streamName": "/cameraVoip_0_3", "streamType": "cameraVoip"}},
                            )
                            _srv_send_chunked(conn, 5, 18, msid, e1, ts=0)
                            _srv_send_chunked(conn, 5, 18, msid, e2, ts=1000)
                        elif sname == "ftcontent1":
                            p1 = rd.amf0_encode_many(
                                "playEvent", {"setPdfContentSo": {"pageNumber": 1.0, "ctID": 9.0}}
                            )
                            p2 = rd.amf0_encode_many(
                                "playEvent", {"setPdfContentSo": {"pageNumber": 2.0, "ctID": 9.0}}
                            )
                            _srv_send_chunked(conn, 5, 18, msid, p1, ts=5000)
                            _srv_send_chunked(conn, 5, 18, msid, p2, ts=15000)
                        elif sname == "cameraVoip_0_3":
                            _srv_send_chunked(conn, 5, 8, msid, b"\xaf\x00\x11\x90", ts=0)
                            _srv_send_chunked(conn, 5, 8, msid, b"\xaf\x01" + b"\xaa" * 1200, ts=40)
                        _srv_send_chunked(conn, 2, 4, 0, struct.pack(">HI", 1, msid))
                        stop = rd.amf0_encode_many("onStatus", 0.0, None, {"code": "NetStream.Play.Stop"})
                        _srv_send_chunked(conn, 5, 20, msid, stop)
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=run_server, daemon=True)
        t.start()
        ready.wait(5)
        port = port_holder[0]

        orig_fetch = rd.fetch_session_metadata
        rd.fetch_session_metadata = lambda *a, **kw: SessionMeta(
            raw_url="http://127.0.0.1/demo",
            page_url="http://127.0.0.1/demo",
            host="127.0.0.1",
            rtmp=RTMPEndpoint(scheme="rtmp", host="127.0.0.1", port=port, use_tls=False),
            app_instance="7/4248416-1/output/",
            ticket="demoTicket",
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                result = rd.download_recording_via_rtmps("http://127.0.0.1/demo", td, log_fn=lambda _m: None)
                self.assertTrue(os.path.exists(result.mainstream_json))
                self.assertTrue(os.path.exists(result.manifest_json))
                self.assertEqual(len(result.pod_streams), 1)
                self.assertEqual(result.pod_streams[0].event_count, 2)
                with open(result.pod_streams[0].events_path, encoding="utf-8") as pf:
                    pod_data = json.load(pf)
                self.assertEqual(pod_data[1]["time_ms"], 15000)
                self.assertEqual(len(result.media_streams), 1)
                self.assertTrue(os.path.exists(result.media_streams[0].filepath))
        finally:
            rd.fetch_session_metadata = orig_fetch
            t.join(timeout=3)



    def test_long_data_stream_resumes_via_seek_past_one_hour(self) -> None:
        """Simulates AMS 5 pausing a >1h mainstream at 3650s and resuming to __stop__ on seek."""
        ready = threading.Event()
        port_holder: list[int] = []

        def run_server() -> None:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            port_holder.append(srv.getsockname()[1])
            ready.set()
            conn, _ = srv.accept()
            buf = bytearray()
            try:
                assert _srv_recv_exact(conn, 1, buf) == b"\x03"
                c1 = _srv_recv_exact(conn, 1536, buf)
                s1 = b"\x00" * 8 + b"\x44" * 1528
                conn.sendall(b"\x03" + s1 + c1)
                assert _srv_recv_exact(conn, 1536, buf) == s1

                in_cs = 128
                states: dict[int, list] = {}
                next_sid = 1

                def read_msg():
                    nonlocal in_cs
                    while True:
                        b0 = _srv_recv_exact(conn, 1, buf)[0]
                        fmt = (b0 >> 6) & 3
                        csid = b0 & 0x3F
                        st = states.setdefault(csid, [0, 0, 0, 0, bytearray()])
                        if fmt == 0:
                            h = _srv_recv_exact(conn, 11, buf)
                            st[0] = (h[0] << 16) | (h[1] << 8) | h[2]
                            st[1] = (h[3] << 16) | (h[4] << 8) | h[5]
                            st[2] = h[6]
                            st[3] = struct.unpack("<I", h[7:11])[0]
                            st[4].clear()
                        rem = st[1] - len(st[4])
                        st[4].extend(_srv_recv_exact(conn, min(rem, in_cs), buf))
                        if len(st[4]) == st[1]:
                            data = bytes(st[4])
                            st[4].clear()
                            if st[2] == 1:
                                in_cs = struct.unpack(">I", data[:4])[0]
                                continue
                            return st[2], st[0], st[3], data

                while True:
                    try:
                        mtype, ts, msid, data = read_msg()
                    except EOFError:
                        break
                    if mtype != 20:
                        continue
                    vals = rd.amf0_decode_all(data)
                    cmd, tx = vals[0], vals[1]
                    if cmd == "connect":
                        res = rd.amf0_encode_many("_result", tx, {}, {"code": "NetConnection.Connect.Success"})
                        _srv_send_chunked(conn, 3, 20, 0, res)
                    elif cmd == "createStream":
                        sid = next_sid
                        next_sid += 1
                        res = rd.amf0_encode_many("_result", tx, None, float(sid))
                        _srv_send_chunked(conn, 3, 20, 0, res)
                    elif cmd == "play":
                        sname = vals[3]
                        start_arg = float(vals[4]) if len(vals) > 4 else 0.0
                        if sname == "mainstream" and start_arg == 0.0:
                            meta_pkt = rd.amf0_encode_many("onMetaData", {"duration": 5500.0})
                            e1 = rd.amf0_encode_many("playEvent", {"id": 10.0, "time": 1000.0}, "streamAdded", [{"streamName": "/cameraVoip_0_3"}])
                            e2 = rd.amf0_encode_many("playEvent", {"id": 20.0, "time": 3650000.0}, "tick")
                            _srv_send_chunked(conn, 5, 18, msid, meta_pkt, ts=0)
                            _srv_send_chunked(conn, 5, 18, msid, e1, ts=1000)
                            _srv_send_chunked(conn, 5, 18, msid, e2, ts=3650000)
                            # Deliberately pause here (no Stop/EOF) to trigger client seek!
                        elif sname == "mainstream" and start_arg > 0.0:
                            # Replicate REAL AMS 5 behavior: timestamps reset to 0 relative to start_arg!
                            rel_ts_e3 = max(0, int(4200000 - start_arg))
                            rel_ts_stop = max(0, int(5500000 - start_arg))
                            e3 = rd.amf0_encode_many("playEvent", {"id": 30.0, "time": 4200000.0}, "streamAdded", [{"streamName": "/cameraVoip_0_23"}])
                            stop_ev = rd.amf0_encode_many("playEvent", "__stop__")
                            _srv_send_chunked(conn, 5, 18, msid, e3, ts=rel_ts_e3)
                            _srv_send_chunked(conn, 5, 18, msid, stop_ev, ts=rel_ts_stop)
                    elif cmd == "seek":
                        # Respond to seek by sending the post-1h event + __stop__!
                        e3 = rd.amf0_encode_many("playEvent", {"id": 30.0, "time": 4200000.0}, "streamAdded", [{"streamName": "/cameraVoip_0_23"}])
                        stop_ev = rd.amf0_encode_many("playEvent", "__stop__")
                        _srv_send_chunked(conn, 5, 18, msid, e3, ts=4200000)
                        _srv_send_chunked(conn, 5, 18, msid, stop_ev, ts=5500000)
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=run_server, daemon=True)
        t.start()
        ready.wait(5)
        port = port_holder[0]

        # Shorten read idle timeout for fast test execution
        cli = rd.RTMPClient("127.0.0.1", port, use_tls=False, timeout=2.0)
        orig_read = cli.read_message

        def fast_read(idle_timeout=None):
            return orig_read(idle_timeout=0.3)

        cli.read_message = fast_read  # type: ignore[method-assign]
        try:
            cli.connect_socket()
            cli.handshake()
            cli.connect_app("flvplayeras3app/test", "rtmp://127.0.0.1/flvplayeras3app/test")
            events, _pref, cli = rd._download_data_stream_events(
                cli, [("mainstream", "")], log_fn=lambda _m: None
            )
            media, _pods, _contents = rd.extract_session_entities(events)
            stems = [m.stem for m in media]
            self.assertIn("cameraVoip_0_3", stems)
            self.assertIn("cameraVoip_0_23", stems)
            m23 = next(m for m in media if m.stem == "cameraVoip_0_23")
            self.assertGreaterEqual(m23.start_ms, 4190000)
            self.assertLessEqual(m23.start_ms, 4210000)
        finally:
            cli.close()
            t.join(timeout=3)

    def test_video_flv_resume_preserves_pre_cut_keyframe_and_reconnects_in_place(self) -> None:
        """Simulates mid-stream TCP drop on screenshare FLV, reconnect, and pre-cut keyframe resync."""
        ready = threading.Event()
        port_holder: list[int] = []
        conn_counter = {"n": 0}

        def run_server() -> None:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            port_holder.append(srv.getsockname()[1])
            ready.set()
            try:
                for _attempt in range(2):
                    conn, _ = srv.accept()
                    conn_counter["n"] += 1
                    cur_attempt = conn_counter["n"]
                    buf = bytearray()
                    try:
                        assert _srv_recv_exact(conn, 1, buf) == b"\x03"
                        c1 = _srv_recv_exact(conn, 1536, buf)
                        s1 = b"\x00" * 8 + b"\x66" * 1528
                        conn.sendall(b"\x03" + s1 + c1)
                        assert _srv_recv_exact(conn, 1536, buf) == s1

                        in_cs = 128
                        states: dict[int, list] = {}
                        next_sid = 1

                        def read_msg():
                            nonlocal in_cs
                            while True:
                                b0 = _srv_recv_exact(conn, 1, buf)[0]
                                fmt = (b0 >> 6) & 3
                                csid = b0 & 0x3F
                                st = states.setdefault(csid, [0, 0, 0, 0, bytearray()])
                                if fmt == 0:
                                    h = _srv_recv_exact(conn, 11, buf)
                                    st[0] = (h[0] << 16) | (h[1] << 8) | h[2]
                                    st[1] = (h[3] << 16) | (h[4] << 8) | h[5]
                                    st[2] = h[6]
                                    st[3] = struct.unpack("<I", h[7:11])[0]
                                    st[4].clear()
                                rem = st[1] - len(st[4])
                                st[4].extend(_srv_recv_exact(conn, min(rem, in_cs), buf))
                                if len(st[4]) == st[1]:
                                    data = bytes(st[4])
                                    st[4].clear()
                                    if st[2] == 1:
                                        in_cs = struct.unpack(">I", data[:4])[0]
                                        continue
                                    return st[2], st[0], st[3], data

                        while True:
                            try:
                                mtype, _ts, msid, data = read_msg()
                            except EOFError:
                                break
                            if mtype != 20:
                                continue
                            vals = rd.amf0_decode_all(data)
                            cmd, tx = vals[0], vals[1]
                            if cmd == "connect":
                                res = rd.amf0_encode_many("_result", tx, {}, {"code": "NetConnection.Connect.Success"})
                                _srv_send_chunked(conn, 3, 20, 0, res)
                            elif cmd == "createStream":
                                sid = next_sid
                                next_sid += 1
                                res = rd.amf0_encode_many("_result", tx, None, float(sid))
                                _srv_send_chunked(conn, 3, 20, 0, res)
                            elif cmd == "play":
                                if cur_attempt == 1:
                                    # Drain client's SetBufferLength user-control msg so close sends FIN (not RST)
                                    read_msg()
                                    meta_pkt = rd.amf0_encode_many("onMetaData", {"duration": 5000.0})
                                    _srv_send_chunked(conn, 5, 18, msid, meta_pkt, ts=0)
                                    _srv_send_chunked(conn, 5, 9, msid, b"\x13KF_INIT", ts=0)
                                    _srv_send_chunked(conn, 5, 9, msid, b"\x23DELTA_3600", ts=3600000)
                                    conn.shutdown(socket.SHUT_WR)
                                    break
                                else:
                                    # Connection #2 (resumed at 3599500ms, relative timestamps from 0):
                                    # Send pre-cut Keyframe at rel_ts=0 (eff=3599500 <= 3600000),
                                    # then post-cut Interframe at rel_ts=1500 (eff=3601000 > 3600000), then Stop!
                                    _srv_send_chunked(conn, 5, 9, msid, b"\x13KF_RESYNC", ts=0)
                                    _srv_send_chunked(conn, 5, 9, msid, b"\x23DELTA_5000", ts=1400500)
                                    _srv_send_chunked(conn, 2, 4, 0, struct.pack(">HI", 1, msid))
                                    stop = rd.amf0_encode_many("onStatus", 0.0, None, {"code": "NetStream.Play.Stop"})
                                    _srv_send_chunked(conn, 5, 20, msid, stop)
                    finally:
                        try:
                            conn.close()
                        except Exception:
                            pass
            finally:
                srv.close()

        t = threading.Thread(target=run_server, daemon=True)
        t.start()
        ready.wait(5)
        port = port_holder[0]

        def _make_conn() -> rd.RTMPClient:
            c = rd.RTMPClient("127.0.0.1", port, use_tls=False, timeout=2.0)
            c.connect_socket()
            c.handshake()
            c.connect_app("flvplayeras3app/test", "rtmp://127.0.0.1/flvplayeras3app/test")
            return c

        cli = _make_conn()
        try:
            with tempfile.TemporaryDirectory() as td:
                flv_path = os.path.join(td, "screenshare_1_1.flv")
                # Force an initial timeout/drop on connection #1 right after 3600s packet so reconnect_fn fires:
                # Note: connection #1 closed after sending 2 packets (>0 bytes), so _play_stream_to_handler
                # exits cleanly with incomplete stream (3600s < 5000s), triggering chunk #2 on closed socket -> reconnect_fn!
                ok, cli = rd._download_single_flv(
                    cli,
                    "",
                    "screenshare_1_1",
                    flv_path,
                    log_fn=lambda _m: None,
                    reconnect_fn=_make_conn,
                )
                self.assertTrue(ok)
                self.assertEqual(conn_counter["n"], 2)

                # Parse written FLV video tags (type 9) in order
                with open(flv_path, "rb") as f:
                    raw = f.read()
                pos = 13  # skip FLV header + PrevTagSize0
                video_tags: list[tuple[int, bytes]] = []
                while pos + 11 <= len(raw):
                    ttype = raw[pos]
                    dsize = (raw[pos + 1] << 16) | (raw[pos + 2] << 8) | raw[pos + 3]
                    ts = (raw[pos + 4] << 16) | (raw[pos + 5] << 8) | raw[pos + 6] | (raw[pos + 7] << 24)
                    body = raw[pos + 11 : pos + 11 + dsize]
                    if ttype == 9:
                        video_tags.append((ts, body))
                    pos += 11 + dsize + 4

                # Must contain: KF_INIT (0), DELTA_3600 (3600000), KF_RESYNC (clamped to 3600000), DELTA_5000 (5000000)
                self.assertEqual(
                    video_tags,
                    [
                        (0, b"\x13KF_INIT"),
                        (3600000, b"\x23DELTA_3600"),
                        (3600000, b"\x13KF_RESYNC"),
                        (5000000, b"\x23DELTA_5000"),
                    ],
                )
        finally:
            cli.close()
            t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
