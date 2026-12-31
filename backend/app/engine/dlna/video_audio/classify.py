"""媒体 URI 结构与 DIDL-Lite 提示分类 (不发网络请求)。"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from app.engine.dlna.xmlsafe import safe_fromstring

from .models import (
    Classification,
    INCOMPLETE_SEGMENT,
    MANIFEST_UNSUPPORTED,
    URL_INVALID,
    URL_TOO_LONG,
)

MAX_URI_LEN = 2048
MAX_DIDL_BYTES = 64 * 1024
MAX_RES_ITEMS = 16

AUDIO_EXTENSIONS = {
    ".mp3", ".flac", ".wav", ".ogg", ".opus", ".aac", ".m4a", ".wma", ".ape",
}
# .m4a/.aac 视为显式音频; 其余视频容器在 P1 走受控探测
VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".flv", ".wmv",
    ".3gp", ".ts", ".mts", ".m2ts",
}
MANIFEST_EXTENSIONS = {".m3u8", ".mpd"}
_UNSUPPORTED_SEGMENT_EXTENSIONS = {".m4s"}

_CONTROL_CHARS = re.compile(r"[\x00-\x20\x7f]")
_TIME_RE = re.compile(r"^(?:(\d+):)?(?:(\d{1,2}):)?(\d{1,2}(?:\.\d+)?)$")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _split_uri(uri: str) -> tuple[str, str, int | None, str]:
    """校验 URI 结构并返回 (scheme, hostname, port, path)。"""
    if not isinstance(uri, str) or not uri:
        raise ValueError(URL_INVALID)
    if len(uri) > MAX_URI_LEN:
        raise ValueError(URL_TOO_LONG)
    if "\\" in uri or _CONTROL_CHARS.search(uri):
        raise ValueError(URL_INVALID)
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        raise ValueError(URL_INVALID) from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(URL_INVALID)
    if not parts.netloc or "@" in parts.netloc:
        raise ValueError(URL_INVALID)
    host = parts.hostname
    if not host or "%" in host or host.startswith(".") or host.endswith("."):
        raise ValueError(URL_INVALID)
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(URL_INVALID)
    if parts.fragment:
        raise ValueError(URL_INVALID)
    return scheme, host, port, parts.path


def _path_suffix(path: str) -> str:
    last = path.rsplit("/", 1)[-1]
    lower = last.lower()
    # 用最后一个点作为扩展名; 无点或形如 ".hidden" 视为无扩展名
    idx = lower.rfind(".")
    if idx <= 0 or idx == len(lower) - 1:
        return ""
    return lower[idx:]


def _parse_clock(value: str) -> float | None:
    if not value:
        return None
    raw = value.strip()
    if not raw or ":" not in raw:
        return None
    match = _TIME_RE.match(raw)
    if not match:
        return None
    h, m, s = match.groups()
    try:
        seconds = float(s)
        minutes = int(m) if m is not None else 0
        hours = int(h) if h is not None else 0
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    if minutes >= 60 or seconds >= 60:
        return None
    return hours * 3600 + minutes * 60 + seconds


def parse_didl_hints(uri: str, metadata: str) -> dict:
    """从 DIDL-Lite 提取与当前 URI 匹配的 MIME/duration/class 提示。

    解析失败或超限时返回空提示, 不更新 URI; 多个 res 未能唯一匹配时
    只保留弱提示 (upnp:class), 不自动选择其它 URL。
    """
    hints = {
        "declared_mime": "",
        "upnp_class": "",
        "declared_duration_s": None,
        "has_video_metadata": False,
    }
    if not metadata or not isinstance(metadata, str):
        return hints
    if len(metadata.encode("utf-8", "ignore")) > MAX_DIDL_BYTES:
        return hints
    try:
        root = safe_fromstring(metadata)
    except (ET.ParseError, ValueError):
        return hints

    item = None
    for elem in root.iter():
        name = _local(elem.tag)
        if name in ("item", "container"):
            item = elem
            break
    scope = item if item is not None else root

    etags = []
    res_items = []
    for elem in scope.iter():
        name = _local(elem.tag)
        ns = elem.tag.split("}", 1)[0].lstrip("{") if "}" in elem.tag else ""
        if name == "class" and ns.endswith("metadata-1-0/upnp/"):
            etags.append((elem.text or "").strip().lower())
        elif name == "res":
            res_items.append(elem)
            if len(res_items) > MAX_RES_ITEMS:
                return hints

    upnp_class = etags[0] if etags else ""
    hints["upnp_class"] = upnp_class
    if "video" in upnp_class:
        hints["has_video_metadata"] = True

    matching = []
    for elem in res_items:
        try:
            text = (elem.text or "").strip()
        except Exception:  # noqa: BLE001
            continue
        if text == uri:
            matching.append(elem)

    if len(matching) == 1 or (
        len(matching) > 1
        and all(
            (m.get("protocolInfo") or "", m.get("duration") or "", (m.text or "").strip())
            == (
                matching[0].get("protocolInfo") or "",
                matching[0].get("duration") or "",
                (matching[0].text or "").strip(),
            )
            for m in matching[1:]
        )
    ):
        elem = matching[0]
        proto = (elem.get("protocolInfo") or "").strip()
        parts = proto.split(":", 3)
        if len(parts) >= 3:
            mime = parts[2].strip().lower()
            hints["declared_mime"] = mime
            if mime.startswith("video/"):
                hints["has_video_metadata"] = True
        duration = _parse_clock(elem.get("duration") or "")
        hints["declared_duration_s"] = duration

    # 无匹配 res 但唯一 res 时, 协议信息视为弱提示不采信
    return hints


def classify_uri(uri: str, metadata: str = "") -> Classification:
    """基于 URI 路径扩展名与 DIDL 提示给出候选类别。"""
    try:
        _, _, _, path = _split_uri(uri)
    except ValueError as exc:
        return Classification(kind="invalid", hint="blocked", reason=str(exc))

    ext = _path_suffix(path)
    hints = parse_didl_hints(uri, metadata)
    declared_mime = hints["declared_mime"]
    upnp_class = hints["upnp_class"]
    video_meta = hints["has_video_metadata"] or declared_mime.startswith("video/") or (
        "videoitem" in upnp_class
    )
    audio_meta = (declared_mime.startswith("audio/") or "audioitem" in upnp_class) and not video_meta

    base = {
        "ext": ext,
        "declared_mime": declared_mime,
        "upnp_class": upnp_class,
        "declared_duration_s": hints["declared_duration_s"],
        "has_video_metadata": video_meta,
    }

    if ext in MANIFEST_EXTENSIONS or declared_mime in (
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "application/dash+xml",
    ):
        return Classification(kind="manifest", hint="blocked", reason=MANIFEST_UNSUPPORTED, **base)
    if ext in _UNSUPPORTED_SEGMENT_EXTENSIONS:
        return Classification(kind="invalid", hint="blocked", reason=INCOMPLETE_SEGMENT, **base)

    if ext in VIDEO_EXTENSIONS:
        return Classification(kind="video_candidate", hint="mp4", **base)

    if ext in AUDIO_EXTENSIONS:
        if video_meta:
            return Classification(kind="ambiguous", hint="unknown", **base)
        return Classification(kind="audio", hint="audio", **base)

    # 无扩展名/未知扩展名/octet-stream: 交给受控文件头与容器探测
    if video_meta:
        return Classification(kind="video_candidate", hint="mp4", **base)
    if audio_meta:
        # 明确声明的音频但仍需首块检查, 不直接走旧整文件缓冲
        return Classification(kind="ambiguous", hint="unknown", **base)
    return Classification(kind="ambiguous", hint="unknown", **base)


def sniff_body_kind(data: bytes) -> str:
    """根据响应首块判断是否为可继续探测的媒体; 返回候选类别名。"""
    if not data:
        return "empty"
    head = data[:4096]
    stripped = head.lstrip()
    lowered = stripped[:512].lower()
    if lowered.startswith(b"#extm3u"):
        return "manifest"
    if lowered.startswith(b"<?xml") or lowered.startswith(b"<mpd") or b"<mpd" in lowered[:256]:
        return "manifest"
    if lowered.startswith(b"<!doctype html") or lowered.startswith(b"<html") or b"<html" in lowered[:512]:
        return "html"
    if stripped[:1] in (b"{", b"["):
        return "json"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "mp4"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"fLaC" or head[:4] == b"OggS":
        return "audio"
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE6) == 0xE2:
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xF6) == 0xF0:
        return "aac"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "mkv"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "mp4"
    return "unknown"


def is_iso_bmff(data: bytes) -> bool:
    """检查前 64 字节中是否存在合法的 ftyp box (容器提示, 不证明流结构)。"""
    if len(data) < 12:
        return False
    limit = min(len(data) - 8, 64)
    pos = 0
    while pos <= limit:
        size = int.from_bytes(data[pos : pos + 4], "big")
        typ = data[pos + 4 : pos + 8]
        if typ == b"ftyp":
            return size == 0 or size == 1 or size >= 8
        if size == 0:
            return False
        if size == 1:
            if len(data) < pos + 16:
                return False
            size = int.from_bytes(data[pos + 8 : pos + 16], "big")
        if size < 8:
            return False
        pos += size
    return False


def safe_uri_summary(uri: str) -> str:
    """用于日志的脱敏 URI 摘要 (不含签名/查询串/路径 ID)。"""
    try:
        parts = urlsplit(uri)
        host = parts.hostname or "?"
        ext = _path_suffix(parts.path)
        if ext not in (AUDIO_EXTENSIONS | VIDEO_EXTENSIONS | MANIFEST_EXTENSIONS | _UNSUPPORTED_SEGMENT_EXTENSIONS):
            ext = ""
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}/…{ext or ''}"
    except Exception:  # noqa: BLE001
        return "invalid-uri"
