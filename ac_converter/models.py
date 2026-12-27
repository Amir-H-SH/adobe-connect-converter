"""Core data models shared across downloader, timeline, slide, and composer modules."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class RTMPEndpoint:
    """Parsed RTMP/RTMPS connection endpoint from Adobe Connect conStrings."""

    scheme: str = "rtmps"
    host: str = ""
    port: int = 2443
    use_tls: bool = True
    origin_prefix: str = ""  # e.g. "rtmp://localhost:8506/"


@dataclass(slots=True)
class SessionMeta:
    """Authentication and streaming metadata extracted from a recording launch page."""

    raw_url: str
    page_url: str
    host: str
    rtmp: RTMPEndpoint
    app_instance: str = ""
    stream_name: str = ""
    session_token: str = ""
    ticket: str = ""
    ott: str = ""
    sco_id: str = ""
    account_id: str = ""
    swf_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class MediaStreamInfo:
    """Represents a single audio or video stream (cameraVoip / screenshare)."""

    stem: str
    stream_type: str  # "cameraVoip" or "screenshare"
    start_ms: int = 0
    end_ms: int | None = None
    filepath: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ContentAsset:
    """Represents a PDF or PowerPoint presentation uploaded into a Share pod."""

    ct_id: str
    name: str = ""
    content_type: str = ""  # e.g. "pdf2swf", "producer-hybrid", "wb"
    content_output_path: str = ""
    playback_output_path: str = ""
    playback_file_html: str = ""
    download_url: str = ""
    sco_id: str = ""
    total_slides: int = 0
    width: int = 0
    height: int = 0
    local_source_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PodStreamInfo:
    """Represents a pod-level data stream (e.g. FtContent1) holding slide sync events."""

    file_name: str  # e.g. "FtContent1"
    pod_type: str   # e.g. "FtContent"
    pod_id: str = ""
    events_path: str = ""
    event_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RTMPSDownloadResult:
    """Structured output returned by the RTMPS downloader."""

    work_dir: str
    meta: SessionMeta
    mainstream_json: str
    manifest_json: str
    media_streams: list[MediaStreamInfo] = field(default_factory=list)
    pod_streams: list[PodStreamInfo] = field(default_factory=list)
    contents: dict[str, ContentAsset] = field(default_factory=dict)
