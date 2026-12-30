"""视频投放音频提取: 不可变媒体描述与错误类型。

本模块不持有任何网络会话、进程或令牌; 运行时对象见 service.py。
"""

from __future__ import annotations

import math
import secrets
import time
from dataclasses import dataclass, field
from typing import Literal


# ---- 错误原因 (仅用于内部诊断与脱敏日志) ----
URL_TOO_LONG = "URL_TOO_LONG"
URL_INVALID = "URL_INVALID"
SOURCE_FORBIDDEN = "SOURCE_FORBIDDEN"
ACCESS_DENIED = "ACCESS_DENIED"
NOT_FOUND = "NOT_FOUND"
UPSTREAM_ERROR = "UPSTREAM_ERROR"
UPSTREAM_NOT_MEDIA = "UPSTREAM_NOT_MEDIA"
RANGE_UNSUPPORTED = "RANGE_UNSUPPORTED"
SOURCE_CHANGED = "SOURCE_CHANGED"
MANIFEST_UNSUPPORTED = "MANIFEST_UNSUPPORTED"
PROTECTED_CONTENT = "PROTECTED_CONTENT"
UNSUPPORTED_INPUT = "UNSUPPORTED_INPUT"
INCOMPLETE_SEGMENT = "INCOMPLETE_SEGMENT"
NO_AUDIO_TRACK = "NO_AUDIO_TRACK"
NO_PLAYABLE_AUDIO = "NO_PLAYABLE_AUDIO"
PROBE_FAILED = "PROBE_FAILED"
PROBE_LIMIT = "PROBE_LIMIT"
INVALID_TRACK = "INVALID_TRACK"
FIRST_FRAME_TIMEOUT = "FIRST_FRAME_TIMEOUT"
ENCODE_FAILED = "ENCODE_FAILED"
NO_OUTPUT = "NO_OUTPUT"
SERVER_BUSY = "SERVER_BUSY"
SEEK_UNSUPPORTED = "SEEK_UNSUPPORTED"
ILLEGAL_SEEK_TARGET = "ILLEGAL_SEEK_TARGET"
TRANSITION_UNAVAILABLE = "TRANSITION_UNAVAILABLE"
INVALID_ARGS = "INVALID_ARGS"
INVALID_INSTANCE_ID = "INVALID_INSTANCE_ID"
STREAM_LIMIT = "STREAM_LIMIT"
DEPENDENCY_MISSING = "DEPENDENCY_MISSING"
PULL_TIMEOUT = "PULL_TIMEOUT"
STOPPED = "STOPPED"
PREEMPTED = "PREEMPTED"


# UPnP AVTransport 错误码
UPNP_INVALID_ARGS = 402
UPNP_NOT_IN_TRANSITION = 701
UPNP_NO_CONTENTS = 702
UPNP_FORMAT_NOT_SUPPORTED = 704
UPNP_SEEK_MODE_NOT_SUPPORTED = 710
UPNP_ILLEGAL_SEEK_TARGET = 711
UPNP_ILLEGAL_MIME = 714
UPNP_RESOURCE_NOT_FOUND = 716
UPNP_INVALID_INSTANCE = 718
UPNP_ACTION_FAILED = 501

_PUBLIC_MESSAGES = {
    NO_AUDIO_TRACK: "No contents",
    NO_PLAYABLE_AUDIO: "Format not supported for playback",
    UNSUPPORTED_INPUT: "Format not supported for playback",
    MANIFEST_UNSUPPORTED: "Format not supported for playback",
    INCOMPLETE_SEGMENT: "Format not supported for playback",
    PROTECTED_CONTENT: "Format not supported for playback",
    NOT_FOUND: "Resource not found",
    ACCESS_DENIED: "Action failed",
    UPSTREAM_NOT_MEDIA: "Format not supported for playback",
    UPSTREAM_ERROR: "Action failed",
    SERVER_BUSY: "Action failed",
    FIRST_FRAME_TIMEOUT: "Action failed",
    ENCODE_FAILED: "Action failed",
    NO_OUTPUT: "Action failed",
    PROBE_FAILED: "Action failed",
    PROBE_LIMIT: "Action failed",
    SOURCE_CHANGED: "Action failed",
    RANGE_UNSUPPORTED: "Action failed",
    URL_TOO_LONG: "Invalid Args",
    URL_INVALID: "Invalid Args",
    SOURCE_FORBIDDEN: "Action failed",
    INVALID_TRACK: "Invalid Args",
    INVALID_ARGS: "Invalid Args",
    SEEK_UNSUPPORTED: "Seek mode not supported",
    ILLEGAL_SEEK_TARGET: "Illegal seek target",
    TRANSITION_UNAVAILABLE: "Transition not available",
    INVALID_INSTANCE_ID: "Invalid InstanceID",
    STREAM_LIMIT: "Action failed",
    DEPENDENCY_MISSING: "Action failed",
    PULL_TIMEOUT: "Action failed",
    STOPPED: "Transition not available",
    PREEMPTED: "Transition not available",
}

# Play 阶段与 Set 阶段不同的错误码映射
_PLAY_FAULTS = {
    NO_AUDIO_TRACK: UPNP_NO_CONTENTS,
    NO_PLAYABLE_AUDIO: UPNP_FORMAT_NOT_SUPPORTED,
    UNSUPPORTED_INPUT: UPNP_FORMAT_NOT_SUPPORTED,
    MANIFEST_UNSUPPORTED: UPNP_FORMAT_NOT_SUPPORTED,
    INCOMPLETE_SEGMENT: UPNP_FORMAT_NOT_SUPPORTED,
    PROTECTED_CONTENT: UPNP_FORMAT_NOT_SUPPORTED,
    UPSTREAM_NOT_MEDIA: UPNP_FORMAT_NOT_SUPPORTED,
    NOT_FOUND: UPNP_RESOURCE_NOT_FOUND,
    ACCESS_DENIED: UPNP_ACTION_FAILED,
    SEEK_UNSUPPORTED: UPNP_SEEK_MODE_NOT_SUPPORTED,
    ILLEGAL_SEEK_TARGET: UPNP_ILLEGAL_SEEK_TARGET,
    INVALID_TRACK: UPNP_INVALID_ARGS,
    INVALID_ARGS: UPNP_INVALID_ARGS,
    TRANSITION_UNAVAILABLE: UPNP_NOT_IN_TRANSITION,
}


def fault_code_for(reason: str, *, stage: str = "play") -> int:
    if stage == "set":
        if reason in (MANIFEST_UNSUPPORTED, UNSUPPORTED_INPUT, PROTECTED_CONTENT):
            return UPNP_ILLEGAL_MIME
        if reason in (URL_TOO_LONG, URL_INVALID, INVALID_ARGS, INVALID_TRACK):
            return UPNP_INVALID_ARGS
        if reason == NOT_FOUND:
            return UPNP_RESOURCE_NOT_FOUND
        if reason == INVALID_INSTANCE_ID:
            return UPNP_INVALID_INSTANCE
        if reason == SERVER_BUSY:
            return UPNP_ACTION_FAILED
        return UPNP_ACTION_FAILED
    return _PLAY_FAULTS.get(reason, UPNP_ACTION_FAILED)


class VideoFault(Exception):
    """视频音频路径的可预期故障。

    ``reason`` 只包含固定诊断码; ``public_message`` 用于 SOAP Fault 文本,
    不包含 URL、令牌或源站正文。
    """

    def __init__(
        self,
        reason: str,
        *,
        upnp_code: int | None = None,
        stage: str = "play",
        public_message: str | None = None,
    ):
        self.reason = reason
        self.stage = stage
        self.upnp_code = (
            upnp_code if upnp_code is not None else fault_code_for(reason, stage=stage)
        )
        self.public_message = public_message or _PUBLIC_MESSAGES.get(
            reason, "Action failed"
        )
        super().__init__(reason)


@dataclass(frozen=True)
class SourceSpec:
    source_id: str
    url: str = field(repr=False, compare=False)
    hint: Literal["audio", "mp4", "unknown", "blocked"] = "unknown"
    request_profile: str = "default"

    @staticmethod
    def create(url: str, hint: str = "unknown") -> "SourceSpec":
        return SourceSpec(
            source_id=secrets.token_hex(8),
            url=url,
            hint=hint if hint in ("audio", "mp4", "unknown", "blocked") else "unknown",
        )


@dataclass(frozen=True)
class Classification:
    """URI + DIDL 的结构分类结果 (未发网络请求)。"""

    kind: Literal["audio", "video_candidate", "ambiguous", "manifest", "invalid"]
    hint: Literal["audio", "mp4", "unknown", "blocked"] = "unknown"
    ext: str = ""
    declared_mime: str = ""
    upnp_class: str = ""
    declared_duration_s: float | None = None
    reason: str = ""
    has_video_metadata: bool = False


@dataclass(frozen=True)
class TrackInfo:
    index: int
    codec: str
    profile: str | None
    channels: int | None
    sample_rate: int | None
    language: str | None
    start_s: float | None
    duration_s: float | None
    is_default: bool = False
    attached_pic: bool = False
    media_type: str = "audio"
    protected: bool = False


@dataclass(frozen=True)
class SourceVersion:
    etag: str | None = None
    total: int | None = None
    last_modified: str | None = None

    def matches(self, other: "SourceVersion") -> bool:
        if self.total is not None and other.total is not None and self.total != other.total:
            return False
        if self.etag and other.etag and self.etag != other.etag:
            return False
        if (
            self.last_modified
            and other.last_modified
            and self.total is not None
            and other.total is not None
            and self.last_modified != other.last_modified
            and (self.etag is None or other.etag is None)
        ):
            return False
        return True


@dataclass(frozen=True)
class ProbeResult:
    format_name: str
    format_start_s: float | None
    duration_s: float | None
    size: int | None
    tracks: tuple[TrackInfo, ...]
    video_count: int = 0
    audio_count: int = 0
    protected: bool = False
    declared_duration_s: float | None = None
    source_version: SourceVersion | None = None
    range_supported: bool = False
    input_format: str = "mov"

    def audio_tracks(self) -> tuple[TrackInfo, ...]:
        return tuple(t for t in self.tracks if t.media_type == "audio")

    @property
    def effective_duration_s(self) -> float | None:
        return self.duration_s if self.duration_s and self.duration_s > 0 else None


@dataclass(frozen=True)
class PlaybackPlan:
    source: SourceSpec
    track: TrackInfo
    output: Literal["mp3", "aac_adts", "mp3_copy", "wav_file"]
    delivery: Literal["live_http", "complete_file"]
    offset_s: float
    duration_s: float | None
    seekable: bool
    mime: str
    ext: str = ".mp3"
    input_format: str = "mov"


@dataclass(frozen=True)
class AttemptKey:
    udn: str
    media_revision: int
    generation: int


class MediaClock:
    """基于单调时钟的播放位置估算。"""

    def __init__(self) -> None:
        self._committed = 0.0
        self._anchor: float | None = None

    def reset(self, offset: float = 0.0) -> None:
        self._committed = max(0.0, float(offset))
        self._anchor = None

    def commit(self, offset: float, now: float | None = None) -> None:
        self._committed = max(0.0, float(offset))
        self._anchor = time.monotonic() if now is None else now

    def set_frozen(self, offset: float) -> None:
        self._committed = max(0.0, float(offset))
        self._anchor = None

    def freeze(self, now: float | None = None) -> float:
        if self._anchor is not None:
            now = time.monotonic() if now is None else now
            self._committed += max(0.0, now - self._anchor)
            self._anchor = None
        return self._committed

    @property
    def running(self) -> bool:
        return self._anchor is not None

    @property
    def committed(self) -> float:
        return self._committed

    def position(self, now: float | None = None, duration: float | None = None) -> float:
        pos = self._committed
        if self._anchor is not None:
            now = time.monotonic() if now is None else now
            pos += max(0.0, now - self._anchor)
        if duration is not None and math.isfinite(duration) and duration > 0:
            pos = min(pos, duration)
        return max(0.0, pos)
