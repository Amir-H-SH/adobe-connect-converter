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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RTMPEndpoint:
        return cls(
            scheme=str(data.get("scheme", "rtmps")),
            host=str(data.get("host", "")),
            port=int(data.get("port", 2443)),
            use_tls=bool(data.get("use_tls", True)),
            origin_prefix=str(data.get("origin_prefix", "")),
        )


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
    title: str = ""
    rtmp_endpoints: list[RTMPEndpoint] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionMeta:
        rtmp_raw = data.get("rtmp") or {}
        endpoint = RTMPEndpoint.from_dict(rtmp_raw) if isinstance(rtmp_raw, dict) else RTMPEndpoint()
        raw_eps = data.get("rtmp_endpoints")
        endpoints: list[RTMPEndpoint] = []
        if isinstance(raw_eps, list):
            for item in raw_eps:
                if isinstance(item, dict):
                    endpoints.append(RTMPEndpoint.from_dict(item))
        if not endpoints and endpoint.host:
            endpoints = [endpoint]
        return cls(
            raw_url=str(data.get("raw_url", "")),
            page_url=str(data.get("page_url", "")),
            host=str(data.get("host", "")),
            rtmp=endpoint,
            app_instance=str(data.get("app_instance", "")),
            stream_name=str(data.get("stream_name", "")),
            session_token=str(data.get("session_token", "")),
            ticket=str(data.get("ticket", "")),
            ott=str(data.get("ott", "")),
            sco_id=str(data.get("sco_id", "")),
            account_id=str(data.get("account_id", "")),
            swf_url=str(data.get("swf_url", "")),
            title=str(data.get("title", "")),
            rtmp_endpoints=endpoints,
        )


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

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContentAsset:
        return cls(
            ct_id=str(data.get("ct_id", "")),
            name=str(data.get("name", "")),
            content_type=str(data.get("content_type", "")),
            content_output_path=str(data.get("content_output_path", "")),
            playback_output_path=str(data.get("playback_output_path", "")),
            playback_file_html=str(data.get("playback_file_html", "")),
            download_url=str(data.get("download_url", "")),
            sco_id=str(data.get("sco_id", "")),
            total_slides=int(data.get("total_slides", 0) or 0),
            width=int(data.get("width", 0) or 0),
            height=int(data.get("height", 0) or 0),
            local_source_path=str(data.get("local_source_path", "")),
        )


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


@dataclass(slots=True)
class TimelineClip:
    """Positioned audio or video FLV clip on the session timeline."""

    stem: str
    filepath: str
    stream_type: str  # "cameraVoip" or "screenshare"
    start_ms: int
    end_ms: int | None = None
    duration_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SlideSegment:
    """Represents a single active slide/page (with optional whiteboard overlay) during [start_ms, end_ms)."""

    start_ms: int
    end_ms: int
    ct_id: str  # "" means blank / no active slide
    page_index: int = 0  # 0-based page or slide index
    rotation: int = 0    # degrees (0, 90, 180, 270)
    title: str = ""
    image_path: str = ""
    wb_shapes: list[dict[str, Any]] = field(default_factory=list)
    wb_native_size: tuple[float, float] = (0.0, 0.0)

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PresenterSlideAsset:
    """Visual assets for one slide of a producer-hybrid PowerPoint presentation."""

    slide_index: int
    width: int = 960
    height: int = 540
    image_paths: list[str] = field(default_factory=list)
    layer_boxes: list[tuple[int, int, int, int] | None] = field(default_factory=list)


@dataclass(slots=True)
class FetchedAssets:
    """Container of locally downloaded presentation assets indexed by ct_id."""

    pdf_paths: dict[str, str] = field(default_factory=dict)
    presenter_slides: dict[str, dict[int, PresenterSlideAsset]] = field(default_factory=dict)
    exported_files: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SessionTimeline:
    """Unified timeline combining audio, screenshare, and slide segments."""

    total_duration_ms: int
    base_start_ms: int = 0
    audio_clips: list[TimelineClip] = field(default_factory=list)
    video_clips: list[TimelineClip] = field(default_factory=list)
    slide_segments: list[SlideSegment] = field(default_factory=list)
    contents: dict[str, ContentAsset] = field(default_factory=dict)


@dataclass(slots=True)
class JobConfig:
    """User-configurable options for downloading and rendering a recording."""

    output_dir: str
    output_name: str = ""
    output_format: str = "mp4"   # "mp4" or "mp3"
    width: int = 1280
    height: int = 720
    fps: int = 6
    download_mode: str = "auto"  # "auto", "rtmps", or "zip"
    delete_zip: bool = True
    export_slides: bool = True
    overwrite: bool = False


@dataclass(slots=True)
class JobResult:
    """Result summary returned by the conversion engine for a single task."""

    status: str  # "ok", "skipped", "cancelled", "failed"
    output_path: str = ""
    exported_files: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    message: str = ""
