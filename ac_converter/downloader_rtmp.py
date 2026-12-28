"""Pure-Python RTMPS/AMF0 downloader for Adobe Connect (versions 9 through 11.2+)."""

from __future__ import annotations

import json
import os
import re
import select
import socket
import ssl
import struct
import threading
import time
from typing import Any, Callable
from xml.sax.saxutils import escape as xml_escape

from .models import (
    ContentAsset,
    MediaStreamInfo,
    PodStreamInfo,
    RTMPEndpoint,
    RTMPSDownloadResult,
    SessionMeta,
)
from .url_parser import MetadataAuthError, fetch_session_metadata


# ==========================================
# Exceptions
# ==========================================

class RTMPError(Exception):
    """Base error for RTMPS download failures."""


class RTMPAuthError(RTMPError):
    """Raised when RTMP authentication fails or session has expired."""


class RTMPStreamNotFoundError(RTMPError):
    """Raised when a requested stream does not exist on the server."""


class RTMPCancelledError(RTMPError):
    """Raised when the user cancels an active RTMPS operation."""


# ==========================================
# AMF0 Codec (Pure Python)
# ==========================================

AMF0_NUMBER = 0x00
AMF0_BOOLEAN = 0x01
AMF0_STRING = 0x02
AMF0_OBJECT = 0x03
AMF0_NULL = 0x05
AMF0_UNDEFINED = 0x06
AMF0_REFERENCE = 0x07
AMF0_ECMA_ARRAY = 0x08
AMF0_OBJECT_END = 0x09
AMF0_STRICT_ARRAY = 0x0A
AMF0_DATE = 0x0B
AMF0_LONG_STRING = 0x0C
AMF0_UNSUPPORTED = 0x0D
AMF0_XML_DOCUMENT = 0x0F
AMF0_TYPED_OBJECT = 0x10
AMF0_AVMPLUS = 0x11


def amf0_encode(value: Any) -> bytes:
    """Encode a Python value into AMF0 bytes."""
    if value is None:
        return bytes([AMF0_NULL])
    if isinstance(value, bool):
        return bytes([AMF0_BOOLEAN, 1 if value else 0])
    if isinstance(value, (int, float)):
        return bytes([AMF0_NUMBER]) + struct.pack(">d", float(value))
    if isinstance(value, str):
        raw = value.encode("utf-8")
        if len(raw) <= 0xFFFF:
            return bytes([AMF0_STRING]) + struct.pack(">H", len(raw)) + raw
        return bytes([AMF0_LONG_STRING]) + struct.pack(">I", len(raw)) + raw
    if isinstance(value, dict):
        out = bytearray([AMF0_OBJECT])
        for k, v in value.items():
            k_raw = str(k).encode("utf-8")
            out.extend(struct.pack(">H", len(k_raw)))
            out.extend(k_raw)
            out.extend(amf0_encode(v))
        out.extend(b"\x00\x00\x09")
        return bytes(out)
    if isinstance(value, (list, tuple)):
        out = bytearray([AMF0_STRICT_ARRAY])
        out.extend(struct.pack(">I", len(value)))
        for item in value:
            out.extend(amf0_encode(item))
        return bytes(out)
    raise TypeError(f"Unsupported AMF0 type: {type(value).__name__}")


def amf0_encode_many(*values: Any) -> bytes:
    """Encode multiple sequential AMF0 values."""
    return b"".join(amf0_encode(v) for v in values)


class _AMF0Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0
        self.length = len(data)
        self.refs: list[Any] = []

    def _read(self, n: int) -> bytes:
        if self.pos + n > self.length:
            raise ValueError("Unexpected EOF in AMF0 stream")
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def _read_u8(self) -> int:
        return self._read(1)[0]

    def _read_u16(self) -> int:
        return struct.unpack(">H", self._read(2))[0]

    def _read_u32(self) -> int:
        return struct.unpack(">I", self._read(4))[0]

    def _read_key(self) -> str:
        klen = self._read_u16()
        return self._read(klen).decode("utf-8", errors="replace")

    def _read_object_props(self, target: dict[str, Any]) -> dict[str, Any]:
        while self.pos < self.length:
            if (
                self.pos + 3 <= self.length
                and self.data[self.pos : self.pos + 3] == b"\x00\x00\x09"
            ):
                self.pos += 3
                break
            key = self._read_key()
            val = self.read_value()
            target[key] = val
        return target

    def read_value(self) -> Any:
        marker = self._read_u8()

        if marker == AMF0_NUMBER:
            return struct.unpack(">d", self._read(8))[0]
        if marker == AMF0_BOOLEAN:
            return self._read_u8() != 0
        if marker == AMF0_STRING:
            slen = self._read_u16()
            return self._read(slen).decode("utf-8", errors="replace")
        if marker == AMF0_OBJECT:
            obj: dict[str, Any] = {}
            self.refs.append(obj)
            return self._read_object_props(obj)
        if marker in (AMF0_NULL, AMF0_UNDEFINED, AMF0_UNSUPPORTED):
            return None
        if marker == AMF0_REFERENCE:
            idx = self._read_u16()
            return self.refs[idx] if 0 <= idx < len(self.refs) else None
        if marker == AMF0_ECMA_ARRAY:
            _count = self._read_u32()
            obj = {}
            self.refs.append(obj)
            return self._read_object_props(obj)
        if marker == AMF0_STRICT_ARRAY:
            count = self._read_u32()
            arr: list[Any] = []
            self.refs.append(arr)
            for _ in range(count):
                arr.append(self.read_value())
            return arr
        if marker == AMF0_DATE:
            ms = struct.unpack(">d", self._read(8))[0]
            _tz = struct.unpack(">h", self._read(2))[0]
            return ms
        if marker in (AMF0_LONG_STRING, AMF0_XML_DOCUMENT):
            slen = self._read_u32()
            return self._read(slen).decode("utf-8", errors="replace")
        if marker == AMF0_TYPED_OBJECT:
            cls_name = self._read_key()
            obj = {"__class__": cls_name}
            self.refs.append(obj)
            return self._read_object_props(obj)
        if marker == AMF0_AVMPLUS:
            self.pos = self.length
            return None
        raise ValueError(f"Unknown AMF0 marker: 0x{marker:02x}")


def amf0_decode_all(data: bytes) -> list[Any]:
    """Decode all sequential AMF0 values from a byte buffer."""
    reader = _AMF0Reader(data)
    values: list[Any] = []
    while reader.pos < reader.length:
        try:
            values.append(reader.read_value())
        except Exception:
            break
    return values


def _to_json_safe(obj: Any, _seen: set[int] | None = None) -> Any:
    """Convert decoded AMF0 values (possibly containing cyclic references) into JSON-safe types."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if _seen is None:
        _seen = set()
    oid = id(obj)
    if oid in _seen:
        return "<cyclic-ref>"
    if isinstance(obj, dict):
        _seen.add(oid)
        try:
            return {str(k): _to_json_safe(v, _seen) for k, v in obj.items()}
        finally:
            _seen.discard(oid)
    if isinstance(obj, (list, tuple)):
        _seen.add(oid)
        try:
            return [_to_json_safe(item, _seen) for item in obj]
        finally:
            _seen.discard(oid)
    return str(obj)


# ==========================================
# FLV Muxer
# ==========================================

class FLVWriter:
    """Writes RTMP audio (8), video (9), and script data (18) packets to a standard FLV file."""

    def __init__(self, filepath: str):
        self.filepath = filepath
        self._fp = open(filepath, "wb")
        self.has_audio = False
        self.has_video = False
        self.tag_count = 0
        self.last_timestamp = 0
        self._fp.write(b"FLV\x01\x00\x00\x00\x00\x09\x00\x00\x00\x00")

    def write_tag(self, tag_type: int, timestamp_ms: int, payload: bytes) -> None:
        if not payload:
            return
        ts = max(0, int(timestamp_ms))
        if tag_type == 8:
            self.has_audio = True
        elif tag_type == 9:
            self.has_video = True
        elif tag_type != 18:
            return

        if ts > self.last_timestamp:
            self.last_timestamp = ts

        size = len(payload)
        header = bytes([
            tag_type,
            (size >> 16) & 0xFF,
            (size >> 8) & 0xFF,
            size & 0xFF,
            (ts >> 16) & 0xFF,
            (ts >> 8) & 0xFF,
            ts & 0xFF,
            (ts >> 24) & 0xFF,
            0, 0, 0,
        ])
        self._fp.write(header)
        self._fp.write(payload)
        self._fp.write(struct.pack(">I", 11 + size))
        self.tag_count += 1

    def close(self) -> None:
        if self._fp and not self._fp.closed:
            flags = (0x04 if self.has_audio else 0) | (0x01 if self.has_video else 0)
            self._fp.seek(4)
            self._fp.write(bytes([flags]))
            self._fp.flush()
            self._fp.close()

    def __enter__(self) -> FLVWriter:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


# ==========================================
# Pure-Python RTMP / RTMPS Client
# ==========================================

class _ChunkStreamState:
    __slots__ = (
        "timestamp",
        "timestamp_delta",
        "msg_len",
        "msg_type",
        "msg_stream_id",
        "has_ext_ts",
        "buf",
    )

    def __init__(self) -> None:
        self.timestamp = 0
        self.timestamp_delta = 0
        self.msg_len = 0
        self.msg_type = 0
        self.msg_stream_id = 0
        self.has_ext_ts = False
        self.buf = bytearray()


class RTMPClient:
    """Self-contained RTMP/RTMPS chunk stream client for Flash Media Server playback."""

    def __init__(
        self,
        host: str,
        port: int,
        use_tls: bool = True,
        timeout: float = 25.0,
        cancel_event: threading.Event | None = None,
        verify_ssl: bool = True,
    ):
        self.host = host
        self.port = port
        self.use_tls = use_tls
        self.timeout = timeout
        self.cancel_event = cancel_event
        self.verify_ssl = verify_ssl

        self.sock: socket.socket | None = None
        self._recv_buf = bytearray()
        self.in_chunk_size = 128
        self.out_chunk_size = 4096
        self.window_ack_size = 2500000
        self.bytes_received = 0
        self.last_ack_sent = 0
        self._next_tx_id = 1
        self._cs_states: dict[int, _ChunkStreamState] = {}

    def connect_socket(self) -> None:
        raw_sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        raw_sock.settimeout(self.timeout)
        if self.use_tls:
            ctx = ssl.create_default_context()
            if not self.verify_ssl:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            try:
                ctx.set_alpn_protocols(["http/1.1"])
            except Exception:
                pass
            try:
                self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
            except ssl.SSLCertVerificationError:
                raw_sock.close()
                raw_sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                raw_sock.settimeout(self.timeout)
                ctx2 = ssl._create_unverified_context()
                self.sock = ctx2.wrap_socket(raw_sock, server_hostname=self.host)
        else:
            self.sock = raw_sock

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def _check_cancel(self) -> None:
        if self.cancel_event and self.cancel_event.is_set():
            raise RTMPCancelledError("Cancelled by user.")

    def _send_all(self, data: bytes | bytearray) -> None:
        self._check_cancel()
        assert self.sock is not None
        raw = bytes(data)
        if not raw:
            return
        deadline = time.monotonic() + self.timeout
        while True:
            self._check_cancel()
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise RTMPError("Timed out waiting to send data to RTMP server.")
            try:
                _, writable, _ = select.select([], [self.sock], [], min(1.0, rem))
            except (OSError, ValueError) as e:
                raise RTMPError(f"RTMP socket error while waiting to send: {e}") from e
            if writable:
                break

        # Perform SSL/TCP sendall with full timeout so a 1s poll timeout never
        # aborts mid-SSL_write and triggers OpenSSL [SSL: BAD_LENGTH].
        self.sock.settimeout(max(5.0, deadline - time.monotonic()))
        try:
            self.sock.sendall(raw)
        except socket.timeout as e:
            raise RTMPError("Timed out sending data to RTMP server.") from e
        except (ConnectionResetError, BrokenPipeError, ssl.SSLError, OSError) as e:
            raise RTMPError(f"RTMP send failed: {e}") from e

    def _read_exact(self, n: int, idle_timeout: float | None = None) -> bytes:
        assert self.sock is not None
        wait = self.timeout if idle_timeout is None else idle_timeout
        deadline = time.monotonic() + wait

        while len(self._recv_buf) < n:
            self._check_cancel()
            has_pending = isinstance(self.sock, ssl.SSLSocket) and self.sock.pending() > 0
            if not has_pending:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Timed out reading from RTMP server.")
                try:
                    readable, _, _ = select.select([self.sock], [], [], min(1.0, rem))
                except (OSError, ValueError) as e:
                    raise EOFError(f"RTMP socket error while reading ({e}).") from e
                if not readable:
                    continue

            rem = max(1.0, deadline - time.monotonic())
            self.sock.settimeout(rem)
            try:
                chunk = self.sock.recv(max(4096, n - len(self._recv_buf)))
                if not chunk:
                    raise EOFError("RTMP connection closed by peer.")
                self._recv_buf.extend(chunk)
                self.bytes_received += len(chunk)
                deadline = time.monotonic() + wait
            except socket.timeout:
                if time.monotonic() > deadline:
                    raise TimeoutError("Timed out reading from RTMP server.")
            except (ConnectionResetError, BrokenPipeError, ssl.SSLEOFError) as e:
                raise EOFError(f"RTMP connection closed by peer ({e}).") from e
            except ssl.SSLError as e:
                raise RTMPError(f"TLS read error: {e}") from e

        out = bytes(self._recv_buf[:n])
        del self._recv_buf[:n]
        return out

    def handshake(self) -> None:
        """Perform standard RTMP 3.0 handshake (C0/C1/C2 <-> S0/S1/S2)."""
        c0 = b"\x03"
        c1 = b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00" + os.urandom(1528)
        self._send_all(c0 + c1)

        s0 = self._read_exact(1)
        if s0[0] != 3:
            raise RTMPError(f"Unsupported RTMP protocol version from server: {s0[0]}")
        s1 = self._read_exact(1536)
        _s2 = self._read_exact(1536)
        self._send_all(s1)
        self._send_set_chunk_size(self.out_chunk_size)

    def _maybe_send_ack(self) -> None:
        if self.window_ack_size > 0 and (self.bytes_received - self.last_ack_sent) >= (
            self.window_ack_size // 2
        ):
            self.last_ack_sent = self.bytes_received
            payload = struct.pack(">I", self.bytes_received & 0xFFFFFFFF)
            self.send_message(csid=2, msg_type=3, msg_stream_id=0, payload=payload)

    def _send_set_chunk_size(self, size: int) -> None:
        self.out_chunk_size = size
        payload = struct.pack(">I", size & 0x7FFFFFFF)
        self.send_message(csid=2, msg_type=1, msg_stream_id=0, payload=payload)

    def send_user_control(self, event_type: int, data_bytes: bytes) -> None:
        payload = struct.pack(">H", event_type) + data_bytes
        self.send_message(csid=2, msg_type=4, msg_stream_id=0, payload=payload)

    def send_set_buffer_length(self, stream_id: int, buffer_ms: int = 36000000) -> None:
        data = struct.pack(">II", int(stream_id), int(buffer_ms))
        self.send_user_control(3, data)

    def send_message(
        self, csid: int, msg_type: int, msg_stream_id: int, payload: bytes, timestamp: int = 0
    ) -> None:
        """Send an RTMP message split into chunks of out_chunk_size."""
        total = len(payload)
        ts = int(timestamp) & 0xFFFFFFFF
        ext_ts = ts >= 0xFFFFFF
        ts_field = 0xFFFFFF if ext_ts else ts

        def _basic_header(fmt: int) -> bytes:
            if csid < 64:
                return bytes([(fmt << 6) | csid])
            if csid < 320:
                return bytes([(fmt << 6) | 0, csid - 64])
            c = csid - 64
            return bytes([(fmt << 6) | 1, c & 0xFF, (c >> 8) & 0xFF])

        out = bytearray()
        offset = 0
        first = True
        while offset < total or (first and total == 0):
            chunk = payload[offset : offset + self.out_chunk_size]
            if first:
                out.extend(_basic_header(0))
                out.extend(bytes([
                    (ts_field >> 16) & 0xFF,
                    (ts_field >> 8) & 0xFF,
                    ts_field & 0xFF,
                    (total >> 16) & 0xFF,
                    (total >> 8) & 0xFF,
                    total & 0xFF,
                    msg_type & 0xFF,
                ]))
                out.extend(struct.pack("<I", int(msg_stream_id)))
                if ext_ts:
                    out.extend(struct.pack(">I", ts))
                first = False
            else:
                out.extend(_basic_header(3))
                if ext_ts:
                    out.extend(struct.pack(">I", ts))
            out.extend(chunk)
            offset += len(chunk)
            if total == 0:
                break

        self._send_all(out)

    def send_command(
        self,
        name: str,
        *args: Any,
        csid: int = 3,
        msg_stream_id: int = 0,
        track_tx: bool = True,
    ) -> float:
        tx_id = float(self._next_tx_id) if track_tx else 0.0
        if track_tx:
            self._next_tx_id += 1
        payload = amf0_encode_many(name, tx_id, *args)
        self.send_message(csid=csid, msg_type=20, msg_stream_id=msg_stream_id, payload=payload)
        return tx_id

    def read_message(self, idle_timeout: float | None = None) -> tuple[int, int, int, bytes]:
        """Read next complete RTMP message, handling low-level protocol control messages automatically."""
        while True:
            self._maybe_send_ack()

            b0 = self._read_exact(1, idle_timeout=idle_timeout)[0]
            fmt = (b0 >> 6) & 0x03
            csid = b0 & 0x3F
            if csid == 0:
                csid = 64 + self._read_exact(1, idle_timeout=idle_timeout)[0]
            elif csid == 1:
                b1, b2 = self._read_exact(2, idle_timeout=idle_timeout)
                csid = 64 + b1 + (b2 << 8)

            state = self._cs_states.get(csid)
            if state is None:
                state = _ChunkStreamState()
                self._cs_states[csid] = state

            if fmt == 0:
                hdr = self._read_exact(11, idle_timeout=idle_timeout)
                ts = (hdr[0] << 16) | (hdr[1] << 8) | hdr[2]
                state.msg_len = (hdr[3] << 16) | (hdr[4] << 8) | hdr[5]
                state.msg_type = hdr[6]
                state.msg_stream_id = struct.unpack("<I", hdr[7:11])[0]
                state.has_ext_ts = ts == 0xFFFFFF
                if state.has_ext_ts:
                    ts = struct.unpack(">I", self._read_exact(4, idle_timeout=idle_timeout))[0]
                state.timestamp = ts
                state.timestamp_delta = 0
                state.buf.clear()
            elif fmt == 1:
                hdr = self._read_exact(7, idle_timeout=idle_timeout)
                delta = (hdr[0] << 16) | (hdr[1] << 8) | hdr[2]
                state.msg_len = (hdr[3] << 16) | (hdr[4] << 8) | hdr[5]
                state.msg_type = hdr[6]
                state.has_ext_ts = delta == 0xFFFFFF
                if state.has_ext_ts:
                    delta = struct.unpack(">I", self._read_exact(4, idle_timeout=idle_timeout))[0]
                state.timestamp_delta = delta
                state.timestamp = (state.timestamp + delta) & 0xFFFFFFFF
                state.buf.clear()
            elif fmt == 2:
                hdr = self._read_exact(3, idle_timeout=idle_timeout)
                delta = (hdr[0] << 16) | (hdr[1] << 8) | hdr[2]
                state.has_ext_ts = delta == 0xFFFFFF
                if state.has_ext_ts:
                    delta = struct.unpack(">I", self._read_exact(4, idle_timeout=idle_timeout))[0]
                state.timestamp_delta = delta
                state.timestamp = (state.timestamp + delta) & 0xFFFFFFFF
                state.buf.clear()
            else:  # fmt == 3
                if len(state.buf) == 0:
                    if state.has_ext_ts:
                        ext = struct.unpack(">I", self._read_exact(4, idle_timeout=idle_timeout))[0]
                        if state.timestamp_delta == 0:
                            state.timestamp = ext
                        else:
                            state.timestamp_delta = ext
                            state.timestamp = (state.timestamp + ext) & 0xFFFFFFFF
                    else:
                        state.timestamp = (state.timestamp + state.timestamp_delta) & 0xFFFFFFFF
                elif state.has_ext_ts:
                    _ext = self._read_exact(4, idle_timeout=idle_timeout)

            remaining = state.msg_len - len(state.buf)
            if remaining > 0:
                to_read = min(remaining, self.in_chunk_size)
                state.buf.extend(self._read_exact(to_read, idle_timeout=idle_timeout))

            if len(state.buf) < state.msg_len:
                continue

            payload = bytes(state.buf)
            state.buf.clear()
            msg_type = state.msg_type
            timestamp = state.timestamp
            msg_stream_id = state.msg_stream_id

            if msg_type == 1 and len(payload) >= 4:
                self.in_chunk_size = struct.unpack(">I", payload[:4])[0] & 0x7FFFFFFF
                continue
            if msg_type == 2 and len(payload) >= 4:
                abort_csid = struct.unpack(">I", payload[:4])[0]
                if abort_csid in self._cs_states:
                    self._cs_states[abort_csid].buf.clear()
                continue
            if msg_type == 3:
                continue
            if msg_type == 5 and len(payload) >= 4:
                self.window_ack_size = struct.unpack(">I", payload[:4])[0]
                continue
            if msg_type == 6 and len(payload) >= 4:
                peer_bw = struct.unpack(">I", payload[:4])[0]
                if peer_bw > 0:
                    self.window_ack_size = peer_bw
                    ack_win = struct.pack(">I", peer_bw)
                    self.send_message(csid=2, msg_type=5, msg_stream_id=0, payload=ack_win)
                continue
            if msg_type == 4 and len(payload) >= 2:
                ev = struct.unpack(">H", payload[:2])[0]
                if ev == 6:  # PingRequest -> PingResponse
                    self.send_user_control(7, payload[2:])
                    continue

            if msg_type == 17 and payload.startswith(b"\x00"):
                msg_type = 20
                payload = payload[1:]
            elif msg_type == 15 and payload.startswith(b"\x00"):
                msg_type = 18
                payload = payload[1:]

            return msg_type, timestamp, msg_stream_id, payload

    def connect_app(
        self,
        app: str,
        tc_url: str,
        swf_url: str = "",
        page_url: str = "",
        extra_args: tuple[Any, ...] = (),
    ) -> dict[str, Any]:
        """Send RTMP connect command and wait for _result / _error."""
        cmd_obj = {
            "app": app,
            "flashVer": "WIN 32,0,0,465",
            "swfUrl": swf_url,
            "tcUrl": tc_url,
            "fpad": False,
            "capabilities": 239.0,
            "audioCodecs": 3575.0,
            "videoCodecs": 252.0,
            "videoFunction": 1.0,
            "pageUrl": page_url,
            "objectEncoding": 0.0,
        }
        tx_id = self.send_command("connect", cmd_obj, *extra_args, csid=3, msg_stream_id=0)

        while True:
            try:
                msg_type, _ts, _sid, payload = self.read_message()
            except EOFError as e:
                raise RTMPError("Connection closed by peer during RTMP connect.") from e
            if msg_type != 20:
                continue
            vals = amf0_decode_all(payload)
            if len(vals) < 2:
                continue
            cmd_name = vals[0]
            resp_tx = vals[1]
            info = vals[3] if len(vals) > 3 and isinstance(vals[3], dict) else {}
            code = str(info.get("code", ""))
            desc = str(info.get("description", ""))

            if cmd_name == "close":
                raise RTMPError(f"Server sent 'close' during connect ({code}: {desc}).")
            if cmd_name == "onStatus" and "closed" in code.lower():
                raise RTMPError(f"Server closed connection during connect ({code}: {desc}).")

            if resp_tx != tx_id:
                continue
            if cmd_name == "_result":
                if "rejected" in code.lower() or "failed" in code.lower():
                    raise RTMPAuthError(f"RTMP connect rejected ({code}): {desc}")
                return info
            if cmd_name == "_error":
                if "rejected" in code.lower() or "auth" in desc.lower():
                    raise RTMPAuthError(f"RTMP connect rejected ({code}): {desc}")
                raise RTMPError(f"RTMP connect error ({code}): {desc}")

    def create_stream(self, log_fn: Callable[[str], None] | None = None) -> int:
        """Allocate a NetStream ID on the server."""
        tx_id = self.send_command("createStream", None, csid=3, msg_stream_id=0)
        while True:
            try:
                msg_type, _ts, _sid, payload = self.read_message()
            except EOFError as e:
                raise RTMPError("Connection closed by peer during createStream.") from e
            if msg_type != 20:
                continue
            vals = amf0_decode_all(payload)
            if not vals:
                continue
            cmd_name = vals[0]
            if cmd_name == "close":
                raise RTMPError("Server sent 'close' during createStream.")
            if cmd_name == "onStatus" and len(vals) >= 4 and isinstance(vals[3], dict):
                code = str(vals[3].get("code", ""))
                desc = str(vals[3].get("description", ""))
                # Quietly ignore trailing Play.Stop / Play.Reset from previously deleted streams
                if code in ("NetStream.Play.Stop", "NetStream.Play.Reset", "NetStream.Play.Complete"):
                    continue
                if log_fn:
                    log_fn(f"[-] RTMP status during createStream: {code} ({desc})")
                if any(k in code.lower() for k in ("closed", "rejected", "failed")):
                    raise RTMPError(f"createStream aborted ({code}): {desc}")
                continue
            if len(vals) >= 4 and cmd_name == "_result" and vals[1] == tx_id:
                return int(vals[3])
            if len(vals) >= 2 and cmd_name == "_error" and vals[1] == tx_id:
                info = vals[3] if len(vals) > 3 else {}
                raise RTMPError(f"createStream failed: {info}")

    def delete_stream(self, stream_id: int) -> None:
        try:
            self.send_command(
                "deleteStream",
                None,
                float(stream_id),
                csid=3,
                msg_stream_id=0,
                track_tx=False,
            )
        except Exception:
            pass


def unpack_aggregate_message(agg_timestamp: int, payload: bytes) -> list[tuple[int, int, bytes]]:
    """Unpack an RTMP Aggregate Message (type 22) into (sub_type, effective_ts, sub_payload) items."""
    items: list[tuple[int, int, bytes]] = []
    offset = 0
    total = len(payload)
    first_sub_ts: int | None = None

    while offset + 11 <= total:
        sub_type = payload[offset]
        sub_len = (
            (payload[offset + 1] << 16)
            | (payload[offset + 2] << 8)
            | payload[offset + 3]
        )
        sub_ts = (
            (payload[offset + 4] << 16)
            | (payload[offset + 5] << 8)
            | payload[offset + 6]
            | (payload[offset + 7] << 24)
        )
        data_start = offset + 11
        data_end = data_start + sub_len
        if data_end > total:
            break
        sub_payload = payload[data_start:data_end]

        if first_sub_ts is None:
            first_sub_ts = sub_ts
        effective_ts = agg_timestamp if (agg_timestamp >= 0xF0000000 or sub_ts >= 0xF0000000) else max(0, agg_timestamp + (sub_ts - first_sub_ts))
        items.append((sub_type, effective_ts, sub_payload))
        offset = data_end + 4

    return items


# ==========================================
# Structured Mainstream Inspection Helpers
# ==========================================

EXACT_MEDIA_STEM_RE = re.compile(r"^/?((?:cameraVoip|screenshare)_[A-Za-z0-9_.-]+)$")
FALLBACK_MEDIA_STEM_RE = re.compile(r"\b((?:cameraVoip|screenshare)_\d+_\d+[A-Za-z0-9_.-]*)\b")


def _walk_dicts(obj: Any):
    """Yield every dict nested inside a JSON/AMF structure."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_dicts(item)


def _flatten_to_text(obj: Any) -> str:
    parts: list[str] = []

    def _walk(val: Any) -> None:
        if val is None:
            return
        if isinstance(val, str):
            if val:
                parts.append(val)
        elif isinstance(val, bool):
            parts.append("true" if val else "false")
        elif isinstance(val, (int, float)):
            parts.append(str(val))
        elif isinstance(val, dict):
            for k, v in val.items():
                parts.append(str(k))
                _walk(v)
        elif isinstance(val, (list, tuple)):
            for item in val:
                _walk(item)

    _walk(obj)
    return " ".join(parts)


def _clean_stem(raw_name: str) -> str:
    s = raw_name.strip().strip("/")
    if s.lower().endswith(".flv"):
        s = s[:-4]
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    return s


def extract_session_entities(
    events: list[dict[str, Any]],
) -> tuple[list[MediaStreamInfo], list[PodStreamInfo], dict[str, ContentAsset]]:
    """
    Parse structured mainstream AMF0 events to extract:
      1. Exact media streams (cameraVoip_X_Y, screenshare_X_Y) with start/end timestamps.
      2. Pod-level content streams (e.g., FtContent1) referenced in layoutManagerSerialized.
      3. Uploaded presentation documents (PDF / PowerPoint) from ContentManagerId_Mainstream.
    """
    media_map: dict[str, MediaStreamInfo] = {}
    explicit_starts: set[str] = set()
    pod_map: dict[str, PodStreamInfo] = {}
    contents: dict[str, ContentAsset] = {}

    def _record_media_stream(d: dict[str, Any], ts_ms: int, action_ctx: str | None) -> None:
        raw_sname = d.get("streamName")
        if not isinstance(raw_sname, str):
            return
        m = EXACT_MEDIA_STEM_RE.match(raw_sname.strip())
        if not m:
            return
        stem = _clean_stem(m.group(1))
        stype = str(
            d.get("streamType")
            or ("screenshare" if stem.startswith("screenshare") else "cameraVoip")
        )
        if stem not in media_map:
            init_start = 0 if action_ctx == "removed" else ts_ms
            media_map[stem] = MediaStreamInfo(stem=stem, stream_type=stype, start_ms=init_start)
            if action_ctx == "added":
                explicit_starts.add(stem)
            elif action_ctx == "removed":
                media_map[stem].end_ms = ts_ms
            return

        info = media_map[stem]
        if action_ctx == "added":
            if stem not in explicit_starts:
                info.start_ms = ts_ms
                explicit_starts.add(stem)
        elif action_ctx == "removed":
            if ts_ms >= info.start_ms:
                info.end_ms = ts_ms

    def _record_content_descriptor(nv: dict[str, Any]) -> None:
        desc = nv.get("documentDescriptor")
        if not isinstance(desc, dict):
            return
        ct_raw = nv.get("ctID")
        ct_id = str(int(ct_raw)) if isinstance(ct_raw, (int, float)) else str(ct_raw or "")
        if not ct_id:
            return
        existing = contents.get(ct_id) or ContentAsset(ct_id=ct_id)
        if desc.get("theName"):
            existing.name = str(desc["theName"])
        if desc.get("theType"):
            existing.content_type = str(desc["theType"])
        if desc.get("contentOutputPath"):
            existing.content_output_path = str(desc["contentOutputPath"])
        if desc.get("playbackContentOutputPath"):
            existing.playback_output_path = str(desc["playbackContentOutputPath"])
        if desc.get("playbackFileNameHTMLClient"):
            existing.playback_file_html = str(desc["playbackFileNameHTMLClient"])
        elif desc.get("playbackFileName"):
            existing.playback_file_html = str(desc["playbackFileName"])
        elif desc.get("theUrl") and not existing.playback_file_html:
            existing.playback_file_html = str(desc["theUrl"])
        if desc.get("downloadUrl"):
            existing.download_url = str(desc["downloadUrl"])
        if desc.get("scoID"):
            existing.sco_id = str(desc["scoID"])
        if desc.get("totalSlides"):
            try:
                existing.total_slides = int(float(desc["totalSlides"]))
            except (TypeError, ValueError):
                pass
        if desc.get("contentW"):
            try:
                existing.width = int(float(desc["contentW"]))
            except (TypeError, ValueError):
                pass
        if desc.get("contentH"):
            try:
                existing.height = int(float(desc["contentH"]))
            except (TypeError, ValueError):
                pass
        contents[ct_id] = existing

    def _walk_node(node: Any, ts_ms: int, action_ctx: str | None = None, in_old_value: bool = False) -> None:
        if isinstance(node, dict):
            _record_media_stream(node, ts_ms, action_ctx)

            if not in_old_value:
                # 2. Discover pod streams (FtContent*, FtStage*) from layoutManagerSerialized
                fname = node.get("fileName")
                ptype = node.get("type")
                if isinstance(fname, str) and isinstance(ptype, str):
                    if ptype in ("FtContent", "FtStage") or fname.lower().startswith(("ftcontent", "ftstage")):
                        key = fname.strip()
                        if key and key not in pod_map:
                            pod_map[key] = PodStreamInfo(file_name=key, pod_type=ptype)

                # 3. Discover PDF/PPTX content assets from setContentSo (ONLY newValue, never oldValue)
                if "newValue" in node and isinstance(node["newValue"], dict):
                    _record_content_descriptor(node["newValue"])

            code_low = str(node.get("code", "")).lower()
            nv_obj = node.get("newValue")
            ov_obj = node.get("oldValue")
            new_stream_name = nv_obj.get("streamName") if isinstance(nv_obj, dict) else None
            old_stream_name = ov_obj.get("streamName") if isinstance(ov_obj, dict) else None

            for k, v in node.items():
                k_str = str(k)
                k_low = k_str.lower()
                if k_str == "oldValue":
                    # Only inspect oldValue when a stream slot was deleted or replaced by a new streamName
                    if code_low == "delete" or (
                        isinstance(old_stream_name, str)
                        and old_stream_name != new_stream_name
                    ):
                        _walk_node(v, ts_ms, action_ctx="removed", in_old_value=True)
                    continue

                child_ctx = action_ctx
                if k_low in ("streamadded", "streamsadded"):
                    child_ctx = "added"
                elif k_low in ("streamremoved", "streamsremoved"):
                    child_ctx = "removed"
                elif k_str == "newValue" and isinstance(new_stream_name, str) and child_ctx is None:
                    child_ctx = "added"
                _walk_node(v, ts_ms, action_ctx=child_ctx, in_old_value=in_old_value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk_node(item, ts_ms, action_ctx=action_ctx, in_old_value=in_old_value)

    for ev in events:
        raw_ts = int(ev.get("time_ms", 0))
        ts_ms = 0 if (raw_ts < 0 or raw_ts >= MAX_VALID_RTMP_TS) else raw_ts
        payload = ev.get("values", [])

        top_ctx: str | None = None
        if isinstance(payload, list) and len(payload) >= 3 and isinstance(payload[2], str):
            cmd_low = payload[2].lower()
            if "streamadded" in cmd_low:
                top_ctx = "added"
            elif "streamremoved" in cmd_low:
                top_ctx = "removed"

        _walk_node(payload, ts_ms, action_ctx=top_ctx)

    # Fallback regex only if the entire mainstream used an unrecognized StreamManager schema
    if not media_map:
        for ev in events:
            raw_ts = int(ev.get("time_ms", 0))
            ts_ms = 0 if (raw_ts < 0 or raw_ts >= MAX_VALID_RTMP_TS) else raw_ts
            flat_hint = _flatten_to_text(ev.get("values", []))
            if "cameraVoip_" in flat_hint or "screenshare_" in flat_hint:
                for m in FALLBACK_MEDIA_STEM_RE.finditer(flat_hint):
                    stem = _clean_stem(m.group(1))
                    if stem and stem not in media_map:
                        stype = "screenshare" if stem.startswith("screenshare") else "cameraVoip"
                        media_map[stem] = MediaStreamInfo(stem=stem, stream_type=stype, start_ms=ts_ms)

    return list(media_map.values()), list(pod_map.values()), contents


# ==========================================
# Connection Candidates & Stream Playback
# ==========================================

def build_connect_candidates(
    meta: SessionMeta,
    endpoint: RTMPEndpoint | None = None,
) -> list[tuple[str, str, str, tuple[Any, ...]]]:
    """
    Build ordered (app, tc_url, stream_prefix, extra_args) candidates.
    Prioritizes Adobe Connect 11.2+ authenticated ticket/ott extra_args first so
    university LMS servers connect on the very first attempt.
    """
    rtmp = endpoint or meta.rtmp
    edge_base = f"{rtmp.scheme}://{rtmp.host}:{rtmp.port}"
    origin_prefix = rtmp.origin_prefix

    app_inst = meta.app_instance.strip("/")
    stream_dir = meta.stream_name.strip("/")
    ticket = meta.ticket
    session = meta.session_token
    ott = meta.ott

    auth_parts = []
    if ticket:
        auth_parts.append(f"ticket={ticket}")
    if session:
        auth_parts.append(f"session={session}")
    if ott:
        auth_parts.append(f"ott={ott}")
    auth_query = "&".join(auth_parts)

    candidates: list[tuple[str, str, str, tuple[Any, ...]]] = []
    seen: set[tuple[str, str, str, tuple[Any, ...]]] = set()

    def _add(
        app_path: str,
        stream_prefix: str = "",
        extra_args: tuple[Any, ...] = (),
        include_variant_b: bool = False,
    ) -> None:
        if origin_prefix:
            app_val = f"?{origin_prefix}{app_path}"
            tc_val = f"{edge_base}/{app_val}"
            key = (app_val, tc_val, stream_prefix, extra_args)
            if key not in seen:
                seen.add(key)
                candidates.append(key)

            if include_variant_b:
                key_b = (app_path, tc_val, stream_prefix, extra_args)
                if key_b not in seen:
                    seen.add(key_b)
                    candidates.append(key_b)

        app_direct = app_path
        tc_direct = f"{edge_base}/{app_direct}"
        key2 = (app_direct, tc_direct, stream_prefix, extra_args)
        if key2 not in seen:
            seen.add(key2)
            candidates.append(key2)

    if app_inst:
        # Priority 1: Authenticated connect with ticket/ott extra_args (instant hit on AC 11.2+ FMS)
        if ticket:
            _add(f"flvplayeras3app/{app_inst}", stream_prefix="", extra_args=(ticket,))
        if ott:
            _add(f"flvplayeras3app/{app_inst}", stream_prefix="", extra_args=(ott,))
        # Priority 2: Standard unauthenticated or query-authenticated connect
        _add(f"flvplayeras3app/{app_inst}", stream_prefix="", include_variant_b=True)
        if auth_query:
            _add(f"flvplayeras3app/{app_inst}?{auth_query}", stream_prefix="")

    default_pref = f"/{stream_dir}/" if stream_dir else (f"{app_inst}/" if app_inst else "")
    if ticket:
        _add("flvplayeras3app/_definst_", stream_prefix=default_pref, extra_args=(ticket,))
    _add("flvplayeras3app/_definst_", stream_prefix=default_pref, include_variant_b=True)
    if auth_query:
        _add(f"flvplayeras3app/_definst_?{auth_query}", stream_prefix=default_pref)
    _add("flvplayeras3app", stream_prefix=default_pref)

    return candidates


def _connect_single_candidate(
    meta: SessionMeta,
    candidate: tuple[str, str, str, tuple[Any, ...]],
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
    label: str = "",
    endpoint: RTMPEndpoint | None = None,
) -> tuple[RTMPClient, str]:
    rtmp = endpoint or meta.rtmp
    app, tc_url, stream_prefix, extra_args = candidate
    client = RTMPClient(
        host=rtmp.host,
        port=rtmp.port,
        use_tls=rtmp.use_tls,
        timeout=25.0,
        cancel_event=cancel_event,
    )
    try:
        client.connect_socket()
        client.handshake()
        info = client.connect_app(
            app=app,
            tc_url=tc_url,
            swf_url=meta.swf_url,
            page_url=meta.page_url,
            extra_args=extra_args,
        )
        if log_fn:
            code = info.get("code", "OK") if isinstance(info, dict) else "OK"
            log_fn(f"[+] Connected to RTMPS app {label}: {app} ({code})")
        return client, stream_prefix
    except Exception:
        client.close()
        raise


MAX_VALID_RTMP_TS = 0xF0000000  # Guard against 32-bit unsigned -1 (0xFFFFFFFF) control timestamps


def _play_stream_to_handler(
    client: RTMPClient,
    stream_name: str,
    on_media_packet: Callable[[int, int, bytes], None],
    on_data_packet: Callable[[int, bytes, list[Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int, float, float | None], None] | None = None,
    log_fn: Callable[[str], None] | None = None,
    start_ms: float = 0.0,
    state_out: dict[str, Any] | None = None,
) -> int:
    """Play a recorded stream on an open RTMPClient from `start_ms` until completion or AMS throttle."""
    stream_id = client.create_stream(log_fn=log_fn)
    eof_seen = False
    completed = False
    duration_ms = 0.0
    bytes_seen = 0
    data_events_seen = 0
    last_progress_t = 0.0
    last_status_note = ""

    start_ms_int = max(0, int(round(start_ms)))
    ts_offset: int | None = 0 if start_ms_int == 0 else None
    last_effective_ts = start_ms_int

    try:
        client.send_command(
            "play",
            None,
            stream_name,
            float(start_ms_int),
            -1.0,
            True,
            csid=8,
            msg_stream_id=stream_id,
            track_tx=False,
        )
        client.send_set_buffer_length(stream_id, buffer_ms=36000000)

        def _resolve_ts(raw_ts: int, is_timeline_packet: bool) -> int:
            nonlocal ts_offset, last_effective_ts
            if raw_ts < 0 or raw_ts >= MAX_VALID_RTMP_TS:
                return last_effective_ts
            if ts_offset is None and is_timeline_packet:
                # AMS 5 resets RTMP packet timestamps to 0 when play(start_ms > 0) begins,
                # whereas some servers preserve absolute timestamps. Detect on first timeline packet.
                ts_offset = start_ms_int if raw_ts < (start_ms_int // 2) else 0
            eff = (ts_offset or 0) + raw_ts
            if eff > last_effective_ts:
                last_effective_ts = eff
            return eff

        def _handle_single(mtype: int, ts: int, data: bytes) -> str | None:
            nonlocal duration_ms, bytes_seen, data_events_seen, last_progress_t, completed
            if mtype in (8, 9):
                eff_ts = _resolve_ts(ts, is_timeline_packet=True)
                on_media_packet(mtype, eff_ts, data)
                bytes_seen += len(data)
            elif mtype == 18:
                data_events_seen += 1
                vals = amf0_decode_all(data)
                stop_marker = False
                is_meta_header = False
                if vals:
                    head = vals[0]
                    if head in ("|RtmpSampleAccess", "onStatus", "onMetaData"):
                        is_meta_header = True
                    if head == "onPlayStatus" and len(vals) > 1 and isinstance(vals[1], dict):
                        if vals[1].get("code") == "NetStream.Play.Complete":
                            completed = True
                            return "complete"
                    if head == "onMetaData" and len(vals) > 1 and isinstance(vals[1], dict):
                        dur = vals[1].get("duration")
                        if isinstance(dur, (int, float)) and dur > 0:
                            duration_ms = float(dur) * 1000.0
                    if head == "playEvent" and len(vals) >= 2 and vals[1] == "__stop__":
                        stop_marker = True
                eff_ts = _resolve_ts(ts, is_timeline_packet=not is_meta_header)
                if on_data_packet:
                    on_data_packet(eff_ts, data, vals)
                else:
                    on_media_packet(mtype, eff_ts, data)
                if stop_marker:
                    completed = True
                    return "complete"

            if progress_cb:
                now = time.monotonic()
                if now - last_progress_t >= 0.25:
                    last_progress_t = now
                    pct = min(99.0, (last_effective_ts / duration_ms) * 100.0) if duration_ms > 0 else None
                    progress_cb(bytes_seen, last_effective_ts, duration_ms, pct)
            return None

        while True:
            if cancel_event and cancel_event.is_set():
                raise RTMPCancelledError("Cancelled by user.")

            try:
                msg_type, ts, sid, payload = client.read_message(
                    idle_timeout=4.0 if eof_seen else 22.0
                )
            except TimeoutError:
                if eof_seen:
                    completed = True
                    break
                if data_events_seen > 0 or bytes_seen > 0:
                    # Cleanly exit so caller can resume from last_effective_ts with a fresh play(start_ms)
                    break
                raise RTMPError(f"Timed out receiving stream '{stream_name}'.")
            except EOFError as e:
                if eof_seen or bytes_seen > 0 or data_events_seen > 0:
                    break
                detail = f" (last status: {last_status_note})" if last_status_note else ""
                raise RTMPError(
                    f"Connection closed by peer during play('{stream_name}') with 0 packets{detail}."
                ) from e

            if msg_type == 4 and len(payload) >= 6:
                ev = struct.unpack(">H", payload[:2])[0]
                ev_sid = struct.unpack(">I", payload[2:6])[0]
                if ev == 1 and ev_sid == stream_id:  # StreamEOF
                    eof_seen = True
                continue

            if sid != stream_id and msg_type in (8, 9, 18, 22):
                continue

            if msg_type == 20:
                vals = amf0_decode_all(payload)
                if not vals:
                    continue
                cmd_name = vals[0]
                if cmd_name == "close":
                    if eof_seen or bytes_seen > 0 or data_events_seen > 0:
                        break
                    raise RTMPError(f"Server sent 'close' during play('{stream_name}').")
                if cmd_name == "onStatus" and len(vals) >= 4 and isinstance(vals[3], dict):
                    code = str(vals[3].get("code", ""))
                    desc = str(vals[3].get("description", ""))
                    last_status_note = f"{code}: {desc}".strip(": ")
                    if code in ("NetStream.Play.Stop", "NetStream.Play.Complete"):
                        completed = True
                        break
                    if code in ("NetStream.Play.StreamNotFound", "NetStream.Play.Failed"):
                        raise RTMPStreamNotFoundError(f"{code}: {desc}")
                    if any(k in code.lower() for k in ("closed", "rejected", "failed", "error")):
                        if log_fn:
                            log_fn(f"[-] RTMP status on '{stream_name}': {last_status_note}")
                        if "closed" in code.lower() or "rejected" in code.lower():
                            raise RTMPError(f"Stream aborted ({last_status_note})")
                elif cmd_name == "_error":
                    info = vals[3] if len(vals) > 3 else vals
                    raise RTMPError(f"RTMP error during play('{stream_name}'): {info}")
                continue

            if msg_type == 22:
                for sub_type, eff_ts, sub_data in unpack_aggregate_message(ts, payload):
                    if _handle_single(sub_type, eff_ts, sub_data) == "complete":
                        return bytes_seen
            elif msg_type in (8, 9, 18):
                if _handle_single(msg_type, ts, payload) == "complete":
                    return bytes_seen

        return bytes_seen
    finally:
        if state_out is not None:
            state_out["completed"] = completed or eof_seen
            state_out["duration_ms"] = duration_ms
            state_out["last_ts_ms"] = last_effective_ts
        client.delete_stream(stream_id)


def _download_data_stream_events(
    client: RTMPClient,
    name_candidates: list[tuple[str, str]],
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
    reconnect_fn: Callable[[], RTMPClient] | None = None,
) -> tuple[list[dict[str, Any]], str, RTMPClient]:
    """
    Download a data-only RTMP stream (mainstream or ftcontent*) into structured JSON events.
    Automatically continues across 1-hour AMS 5 delivery caps using fresh `play(start_ms)`
    on the same RTMP connection without closing or reusing one-time tickets.
    """
    events: list[dict[str, Any]] = []
    active_client = client
    last_err: Exception | None = None
    consecutive_drops = 0

    def _on_media(_mtype: int, _ts: int, _data: bytes) -> None:
        pass

    for cand_name, cand_prefix in name_candidates:
        events.clear()
        seen_play_ids: set[int] = set()
        max_local_ts = 0

        def _make_data_cb(min_ts_filter: int):
            def _on_data(eff_ts: int, _raw: bytes, vals: list[Any]) -> None:
                nonlocal max_local_ts
                if not vals:
                    return
                if eff_ts < 0 or eff_ts >= MAX_VALID_RTMP_TS:
                    eff_ts = max_local_ts

                # Deduplicate overlapping events when resuming from start_ms
                if min_ts_filter >= 0:
                    if vals[0] in ("|RtmpSampleAccess", "onStatus", "onMetaData"):
                        return
                    if vals[0] == "playEvent" and len(vals) >= 2 and vals[1] == "__start__":
                        return
                    if vals[0] == "playEvent" and len(vals) >= 2 and isinstance(vals[1], dict):
                        pid = vals[1].get("id")
                        if isinstance(pid, (int, float)) and int(pid) > 0:
                            if int(pid) in seen_play_ids:
                                return
                        elif eff_ts <= min_ts_filter:
                            return
                    elif eff_ts <= min_ts_filter:
                        return

                if vals[0] == "playEvent" and len(vals) >= 2 and isinstance(vals[1], dict):
                    pid = vals[1].get("id")
                    if isinstance(pid, (int, float)) and int(pid) > 0:
                        seen_play_ids.add(int(pid))

                if eff_ts > max_local_ts:
                    max_local_ts = eff_ts

                events.append({"time_ms": int(eff_ts), "values": _to_json_safe(vals)})

            return _on_data

        try:
            if log_fn:
                log_fn(f"[*] Fetching RTMPS data stream: {cand_name}")
            state: dict[str, Any] = {}
            _play_stream_to_handler(
                active_client,
                cand_name,
                on_media_packet=_on_media,
                on_data_packet=_make_data_cb(-1),
                cancel_event=cancel_event,
                log_fn=log_fn,
                start_ms=0.0,
                state_out=state,
            )
            if not events:
                continue

            # Continue across ~1-hour AMS 5 VOD buffer limits by issuing fresh play(start_ms)
            # on the SAME connection (or reconnecting transparently if the socket dropped).
            dur_ms = float(state.get("duration_ms", 0.0) or 0.0)
            resume_tries = 0
            resume_reconnects = 0
            force_resume = False
            while (
                not state.get("completed")
                and resume_tries < 24
                and (force_resume or (dur_ms > 0.0 and max_local_ts < (dur_ms - 5000.0)))
            ):
                force_resume = False
                resume_tries += 1
                prev_max = max_local_ts
                resume_at = float(max(0, prev_max - 1500))
                if log_fn:
                    log_fn(
                        f"[*] Continuing '{cand_name}' from {prev_max / 1000:.1f}s "
                        f"/ {dur_ms / 1000:.1f}s (chunk #{resume_tries + 1})..."
                    )
                state2: dict[str, Any] = {}
                try:
                    _play_stream_to_handler(
                        active_client,
                        cand_name,
                        on_media_packet=_on_media,
                        on_data_packet=_make_data_cb(prev_max),
                        cancel_event=cancel_event,
                        log_fn=log_fn,
                        start_ms=resume_at,
                        state_out=state2,
                    )
                except RTMPCancelledError:
                    raise
                except Exception as res_err:
                    if reconnect_fn and resume_reconnects < 3:
                        resume_reconnects += 1
                        if log_fn:
                            log_fn(
                                f"[-] Data stream '{cand_name}' interrupted ({res_err}); "
                                f"reconnecting (#{resume_reconnects})..."
                            )
                        active_client.close()
                        active_client = reconnect_fn()
                        force_resume = True
                        continue
                    if log_fn:
                        log_fn(f"[-] Resume chunk #{resume_tries + 1} interrupted ({res_err}); stopping resume.")
                    break

                state = state2
                if float(state.get("duration_ms", 0.0) or 0.0) > dur_ms:
                    dur_ms = float(state["duration_ms"])
                if max_local_ts <= prev_max + 500:
                    if log_fn:
                        log_fn(
                            f"[-] Stream '{cand_name}' did not advance past "
                            f"{max_local_ts / 1000:.1f}s / {dur_ms / 1000:.1f}s; continuing."
                        )
                    break

            return events, cand_prefix, active_client
        except RTMPStreamNotFoundError as e:
            last_err = e
            continue
        except RTMPCancelledError:
            raise
        except RTMPError as e:
            last_err = e
            if "during createStream" in str(e) or "aborted" in str(e):
                raise
            consecutive_drops += 1
            if reconnect_fn and consecutive_drops <= 2:
                active_client.close()
                active_client = reconnect_fn()
                continue
            raise

    raise RTMPStreamNotFoundError(f"Could not read data stream ({last_err})")


def _is_flv_video_keyframe(data: bytes) -> bool:
    """Return True if `data` is a seekable FLV video keyframe (not an empty AVC sequence header)."""
    if not data:
        return False
    frame_type = (data[0] >> 4) & 0x0F
    if frame_type != 1:
        return False
    codec_id = data[0] & 0x0F
    if codec_id == 7 and len(data) >= 2 and data[1] == 0:
        return False
    return True


def _download_single_flv(
    client: RTMPClient,
    stream_prefix: str,
    stem: str,
    dest_path: str,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int, float, float | None], None] | None = None,
    log_fn: Callable[[str], None] | None = None,
    reconnect_fn: Callable[[], RTMPClient] | None = None,
) -> tuple[bool, RTMPClient]:
    """
    Play a single audio/video stream over RTMP and save it as a standard .flv file.
    Automatically continues across 1-hour AMS 5 caps via fresh `play(start_ms)`, preserves
    pre-cut video GOP keyframes so resumed screenshare frames never corrupt, and resumes
    in-place across up to 3 transient network reconnects without discarding partial progress.
    """
    active_client = client
    raw_pref = stream_prefix[4:] if stream_prefix.startswith("flv:") else stream_prefix
    name_candidates = list(
        dict.fromkeys([
            f"{stream_prefix}{stem}",
            f"flv:{raw_pref}{stem}",
            f"{raw_pref}{stem}",
            f"{raw_pref}{stem}.flv",
        ])
    )
    last_err: Exception | None = None

    for cand in name_candidates:
        try:
            with FLVWriter(dest_path) as writer:
                max_written_ts = -1
                reconnect_attempts = 0

                def _make_media_cb(min_ts_cut: int):
                    video_catchup: list[bytes] = []
                    video_resynced = min_ts_cut < 0

                    def _on_media(mtype: int, ts: int, data: bytes) -> None:
                        nonlocal max_written_ts, video_resynced
                        if mtype == 8:
                            if min_ts_cut >= 0:
                                if len(data) >= 2 and (data[0] >> 4) == 10 and data[1] == 0:
                                    return
                                if ts <= min_ts_cut:
                                    return
                            if ts > max_written_ts:
                                max_written_ts = ts
                            writer.write_tag(8, ts, data)
                            return

                        if mtype == 9:
                            if min_ts_cut >= 0:
                                if len(data) >= 2 and (data[0] & 0x0F) == 7 and data[1] == 0:
                                    return
                                if ts <= min_ts_cut:
                                    # Buffer the latest pre-cut keyframe + its catch-up deltas so
                                    # post-cut interframes decode against an intact reference frame.
                                    if _is_flv_video_keyframe(data):
                                        video_catchup.clear()
                                        video_catchup.append(data)
                                    elif video_catchup and len(video_catchup) < 64:
                                        video_catchup.append(data)
                                    return

                                if not video_resynced:
                                    video_resynced = True
                                    if _is_flv_video_keyframe(data):
                                        video_catchup.clear()
                                    elif video_catchup:
                                        for pkt in video_catchup:
                                            writer.write_tag(9, min_ts_cut, pkt)
                                        video_catchup.clear()

                            if ts > max_written_ts:
                                max_written_ts = ts
                            writer.write_tag(9, ts, data)

                    return _on_media

                def _make_data_cb(is_resume: bool):
                    def _on_data(ts: int, raw_data: bytes, _vals: list[Any]) -> None:
                        if is_resume:
                            return
                        writer.write_tag(18, ts, raw_data)
                    return _on_data

                state: dict[str, Any] = {}
                force_resume_after_drop = False

                while True:
                    try:
                        _play_stream_to_handler(
                            active_client,
                            cand,
                            on_media_packet=_make_media_cb(-1),
                            on_data_packet=_make_data_cb(False),
                            cancel_event=cancel_event,
                            progress_cb=progress_cb,
                            log_fn=log_fn,
                            start_ms=0.0,
                            state_out=state,
                        )
                        break
                    except (RTMPCancelledError, RTMPStreamNotFoundError):
                        raise
                    except Exception as init_err:
                        if reconnect_fn and reconnect_attempts < 3:
                            reconnect_attempts += 1
                            if log_fn:
                                log_fn(
                                    f"[-] Stream '{stem}' interrupted ({init_err}); "
                                    f"reconnecting (#{reconnect_attempts}/3)..."
                                )
                            active_client.close()
                            active_client = reconnect_fn()
                            if max_written_ts >= 0:
                                # Keep already-written packets and continue in the resume loop!
                                force_resume_after_drop = True
                                break
                            continue
                        raise

                dur_ms = float(state.get("duration_ms", 0.0) or 0.0)
                resume_tries = 0
                while (
                    not state.get("completed")
                    and max_written_ts >= 0
                    and resume_tries < 24
                    and (
                        force_resume_after_drop
                        or (dur_ms > 0.0 and max_written_ts < (dur_ms - 5000.0))
                    )
                ):
                    was_drop_resume = force_resume_after_drop
                    force_resume_after_drop = False
                    resume_tries += 1
                    prev_max = max_written_ts
                    resume_at = float(max(0, prev_max - 500))
                    if log_fn:
                        log_fn(
                            f"[*] Continuing media '{stem}' from {prev_max / 1000:.1f}s "
                            f"/ {dur_ms / 1000:.1f}s (chunk #{resume_tries + 1})..."
                        )
                    state2: dict[str, Any] = {}
                    try:
                        _play_stream_to_handler(
                            active_client,
                            cand,
                            on_media_packet=_make_media_cb(prev_max),
                            on_data_packet=_make_data_cb(True),
                            cancel_event=cancel_event,
                            progress_cb=progress_cb,
                            log_fn=log_fn,
                            start_ms=resume_at,
                            state_out=state2,
                        )
                    except (RTMPCancelledError, RTMPStreamNotFoundError):
                        raise
                    except Exception as res_err:
                        if reconnect_fn and reconnect_attempts < 3:
                            reconnect_attempts += 1
                            if log_fn:
                                log_fn(
                                    f"[-] Stream '{stem}' interrupted at {max_written_ts / 1000:.1f}s "
                                    f"({res_err}); reconnecting (#{reconnect_attempts}/3)..."
                                )
                            active_client.close()
                            active_client = reconnect_fn()
                            force_resume_after_drop = True
                            continue
                        raise

                    state = state2
                    if float(state.get("duration_ms", 0.0) or 0.0) > dur_ms:
                        dur_ms = float(state["duration_ms"])
                    if max_written_ts <= prev_max + 200 and not was_drop_resume:
                        break

                incomplete_media = (
                    not state.get("completed")
                    and dur_ms > 15000.0
                    and max_written_ts < (dur_ms - 10000.0)
                )

            if incomplete_media:
                raise RTMPError(
                    f"Stream '{stem}' ended early at {max_written_ts / 1000:.1f}s / {dur_ms / 1000:.1f}s."
                )

            if os.path.exists(dest_path) and os.path.getsize(dest_path) > 13:
                return True, active_client
        except RTMPStreamNotFoundError as e:
            last_err = e
            if os.path.exists(dest_path):
                try:
                    os.remove(dest_path)
                except OSError:
                    pass
            continue
        except Exception:
            if os.path.exists(dest_path):
                try:
                    os.remove(dest_path)
                except OSError:
                    pass
            raise

    if last_err:
        raise last_err
    return False, active_client


def _write_compat_mainstream_xml(events: list[dict[str, Any]], xml_path: str) -> None:
    """Write a backward-compatible mainstream.xml alongside mainstream.json."""
    with open(xml_path, "w", encoding="utf-8") as xf:
        xf.write('<?xml version="1.0" encoding="utf-8"?>\n<root>\n')
        for ev in events:
            ts_ms = int(ev.get("time_ms", 0))
            body = _flatten_to_text(ev.get("values", []))
            if body:
                xf.write(f'  <Message time="{ts_ms}">{xml_escape(body)}</Message>\n')
        xf.write("</root>\n")


def download_recording_via_rtmps(
    raw_url: str,
    work_dir: str,
    session_token: str | None = None,
    log_fn: Callable[[str], None] = print,
    status_fn: Callable[[str, float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> RTMPSDownloadResult:
    """
    Download an Adobe Connect recording over RTMPS into `work_dir`:
      - mainstream.json (structured AMF0 events) + mainstream.xml (compatibility)
      - <pod>.json for each discovered FtContent* / FtStage* pod stream
      - cameraVoip*.flv and screenshare*.flv media files
      - manifest.json summarizing metadata, streams, pods, and presentation assets
    """
    os.makedirs(work_dir, exist_ok=True)
    if status_fn:
        status_fn("RTMPS: Fetching recording metadata...", 0.0)

    try:
        meta = fetch_session_metadata(raw_url, session_token=session_token, log_fn=log_fn)
    except MetadataAuthError as e:
        raise RTMPAuthError(str(e)) from e

    if status_fn:
        status_fn("RTMPS: Connecting to media server...", 5.0)

    endpoints = list(meta.rtmp_endpoints) if meta.rtmp_endpoints else [meta.rtmp]
    stream_dir = meta.stream_name.strip("/")
    app_inst = meta.app_instance.strip("/")

    client: RTMPClient | None = None
    active_candidate: tuple[str, str, str, tuple[Any, ...]] | None = None
    active_endpoint: RTMPEndpoint = endpoints[0]
    mainstream_events: list[dict[str, Any]] = []
    resolved_prefix = ""
    last_err: Exception | None = None

    attempt_plan: list[tuple[RTMPEndpoint, tuple[str, str, str, tuple[Any, ...]]]] = []
    for ep in endpoints:
        for cand in build_connect_candidates(meta, endpoint=ep):
            attempt_plan.append((ep, cand))

    for idx, (ep, cand) in enumerate(attempt_plan, 1):
        if cancel_event and cancel_event.is_set():
            raise RTMPCancelledError("Cancelled by user.")

        try:
            client, stream_prefix = _connect_single_candidate(
                meta,
                cand,
                cancel_event=cancel_event,
                log_fn=log_fn,
                label=f"(candidate #{idx}/{len(attempt_plan)})",
                endpoint=ep,
            )
        except RTMPCancelledError:
            raise
        except Exception as e:
            last_err = e
            log_fn(f"[-] RTMP connect candidate #{idx} ({ep.scheme}://{ep.host}:{ep.port}) failed: {e}")
            continue

        try:
            if status_fn:
                status_fn("RTMPS: Reading mainstream timeline...", 10.0)

            prefix_pool = list(
                dict.fromkeys([
                    stream_prefix,
                    "",
                    f"/{stream_dir}/" if stream_dir else "",
                    f"{stream_dir}/" if stream_dir else "",
                    f"{app_inst}/" if app_inst else "",
                ])
            )
            ms_cands: list[tuple[str, str]] = []
            for pref in prefix_pool:
                for cp in (pref, f"flv:{pref}"):
                    pair = (f"{cp}mainstream", cp)
                    if pair not in ms_cands:
                        ms_cands.append(pair)

            def _reconnect_same(bound_ep: RTMPEndpoint = ep, bound_cand=cand) -> RTMPClient:
                c_new, _ = _connect_single_candidate(
                    meta, bound_cand, cancel_event=cancel_event, endpoint=bound_ep
                )
                return c_new

            mainstream_events, resolved_prefix, client = _download_data_stream_events(
                client,
                ms_cands,
                cancel_event=cancel_event,
                log_fn=log_fn,
                reconnect_fn=_reconnect_same,
            )
            active_candidate = cand
            active_endpoint = ep
            meta.rtmp = ep
            break
        except RTMPCancelledError:
            if client:
                client.close()
            raise
        except Exception as e:
            last_err = e
            log_fn(f"[-] Candidate #{idx} could not read mainstream ({e}); trying next...")
            if client:
                client.close()
                client = None
            continue

    if client is None or active_candidate is None:
        raise RTMPError(f"All RTMPS candidates failed. Last error: {last_err}")

    try:
        mainstream_json = os.path.join(work_dir, "mainstream.json")
        with open(mainstream_json, "w", encoding="utf-8") as jf:
            json.dump(mainstream_events, jf, ensure_ascii=False, indent=2)

        _write_compat_mainstream_xml(mainstream_events, os.path.join(work_dir, "mainstream.xml"))

        media_streams, pod_streams, contents = extract_session_entities(mainstream_events)
        log_fn(
            f"[+] Parsed mainstream: {len(mainstream_events)} events | "
            f"{len(media_streams)} media stream(s) | "
            f"{len(pod_streams)} content pod(s) | "
            f"{len(contents)} presentation asset(s)"
        )

        def _reconnect_with_fresh_ticket() -> RTMPClient:
            """Re-fetch launch metadata using the session cookie to obtain a fresh one-time ticket."""
            nonlocal meta, active_candidate, active_endpoint
            try:
                fresh_meta = fetch_session_metadata(
                    raw_url,
                    session_token=session_token or meta.session_token,
                    log_fn=None,
                )
                fresh_eps = list(fresh_meta.rtmp_endpoints) if fresh_meta.rtmp_endpoints else [fresh_meta.rtmp]
                # Prefer the already-verified active endpoint host/port first
                fresh_eps.sort(
                    key=lambda e: 0 if (e.host == active_endpoint.host and e.port == active_endpoint.port) else 1
                )
                tried = 0
                for f_ep in fresh_eps:
                    for f_cand in build_connect_candidates(fresh_meta, endpoint=f_ep)[:6]:
                        tried += 1
                        try:
                            c_new, _ = _connect_single_candidate(
                                fresh_meta,
                                f_cand,
                                cancel_event=cancel_event,
                                log_fn=log_fn,
                                label=f"(reconnect #{tried})",
                                endpoint=f_ep,
                            )
                            fresh_meta.rtmp = f_ep
                            meta = fresh_meta
                            active_candidate = f_cand
                            active_endpoint = f_ep
                            return c_new
                        except RTMPCancelledError:
                            raise
                        except Exception:
                            continue
            except RTMPCancelledError:
                raise
            except Exception as meta_err:
                log_fn(f"[-] Could not refresh RTMPS ticket ({meta_err}); retrying cached candidate...")
            c_fallback, _ = _connect_single_candidate(
                meta,
                active_candidate,
                cancel_event=cancel_event,
                log_fn=log_fn,
                label="(reconnect)",
                endpoint=active_endpoint,
            )
            return c_fallback

        # Download pod streams (FtContent* / FtStage*) for slide-navigation timeline
        raw_pref = resolved_prefix[4:] if resolved_prefix.startswith("flv:") else resolved_prefix
        for pod in pod_streams:
            if cancel_event and cancel_event.is_set():
                raise RTMPCancelledError("Cancelled by user.")

            base_lower = os.path.basename(pod.file_name.lower())
            base_orig = os.path.basename(pod.file_name)
            pod_cands = list(
                dict.fromkeys([
                    (f"{resolved_prefix}{base_lower}", resolved_prefix),
                    (f"{resolved_prefix}{base_orig}", resolved_prefix),
                    (f"flv:{raw_pref}{base_lower}", f"flv:{raw_pref}"),
                    (f"flv:{raw_pref}{base_orig}", f"flv:{raw_pref}"),
                    (f"{raw_pref}{base_lower}", raw_pref),
                    (f"{raw_pref}{base_orig}", raw_pref),
                ])
            )
            try:
                pod_events, _, client = _download_data_stream_events(
                    client,
                    pod_cands,
                    cancel_event=cancel_event,
                    log_fn=log_fn,
                    reconnect_fn=_reconnect_with_fresh_ticket,
                )
                pod_json_path = os.path.join(work_dir, f"{base_lower}.json")
                with open(pod_json_path, "w", encoding="utf-8") as pf:
                    json.dump(pod_events, pf, ensure_ascii=False, indent=2)
                pod.events_path = pod_json_path
                pod.event_count = len(pod_events)
                log_fn(f"[+] Saved pod stream {base_lower}.json ({len(pod_events)} events)")
            except RTMPStreamNotFoundError:
                log_fn(f"[-] Pod stream '{pod.file_name}' not found on server; skipped.")
            except RTMPCancelledError:
                raise
            except Exception as e:
                log_fn(f"[-] Could not download pod stream '{pod.file_name}': {e}")

        # Download all audio/video FLV streams
        total_media = len(media_streams)
        downloaded_media = 0

        for idx, mstream in enumerate(media_streams, 1):
            if cancel_event and cancel_event.is_set():
                raise RTMPCancelledError("Cancelled by user.")

            safe_stem = os.path.basename(mstream.stem)
            dest_flv = os.path.join(work_dir, f"{safe_stem}.flv")
            log_fn(f"[*] Downloading stream [{idx}/{total_media}]: {safe_stem}.flv")

            base_pct = 15.0 + ((idx - 1) / max(1, total_media)) * 80.0
            span_pct = 80.0 / max(1, total_media)

            def _on_prog(bytes_seen: int, _ts: int, _dur_ms: float, stream_pct: float | None) -> None:
                if status_fn:
                    mb = bytes_seen / (1024 * 1024)
                    overall = (
                        base_pct + (stream_pct / 100.0) * span_pct
                        if stream_pct is not None
                        else base_pct
                    )
                    status_fn(f"RTMPS [{idx}/{total_media}] {safe_stem}: {mb:.1f} MB", overall)

            try:
                ok, client = _download_single_flv(
                    client,
                    resolved_prefix,
                    safe_stem,
                    dest_flv,
                    cancel_event=cancel_event,
                    progress_cb=_on_prog,
                    log_fn=log_fn,
                    reconnect_fn=_reconnect_with_fresh_ticket,
                )
            except RTMPStreamNotFoundError as e:
                log_fn(f"[-] Stream {safe_stem} not found ({e}); skipped.")
                continue
            except RTMPCancelledError:
                raise

            if ok:
                mstream.filepath = dest_flv
                downloaded_media += 1
                size_mb = os.path.getsize(dest_flv) / (1024 * 1024)
                log_fn(f"[+] Saved {mstream.stem}.flv ({size_mb:.2f} MB)")
            else:
                log_fn(f"[-] Stream {mstream.stem} returned empty data; skipped.")

        manifest_path = os.path.join(work_dir, "manifest.json")
        manifest_data = {
            "meta": meta.to_dict(),
            "media_streams": [m.to_dict() for m in media_streams],
            "pod_streams": [p.to_dict() for p in pod_streams],
            "contents": {cid: c.to_dict() for cid, c in contents.items()},
        }
        with open(manifest_path, "w", encoding="utf-8") as mf:
            json.dump(manifest_data, mf, ensure_ascii=False, indent=2)

        if downloaded_media == 0 and not pod_streams:
            raise RTMPError("Connected to RTMPS server, but no media or pod streams were downloaded.")

        if status_fn:
            status_fn("RTMPS download complete", 100.0)

        return RTMPSDownloadResult(
            work_dir=work_dir,
            meta=meta,
            mainstream_json=mainstream_json,
            manifest_json=manifest_path,
            media_streams=media_streams,
            pod_streams=pod_streams,
            contents=contents,
        )
    finally:
        client.close()


if __name__ == "__main__":
    import sys
    import tempfile

    if len(sys.argv) < 2:
        print("Usage: python3 -m ac_converter.downloader_rtmp <adobe_connect_url> [output_dir]")
        sys.exit(1)

    target_url = sys.argv[1]
    out_dir = sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp(prefix="ac_rtmp_v2_")
    print(f"[*] Output directory: {out_dir}")
    try:
        res = download_recording_via_rtmps(target_url, out_dir, log_fn=print)
        print(f"[+] Done! Manifest saved at: {res.manifest_json}")
    except Exception as exc:
        print(f"[!] RTMPS download failed: {exc}")
        sys.exit(2)
