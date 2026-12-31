"""FFprobe 调用、JSON 解析与选轨。"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import tempfile

from .models import (
    INVALID_TRACK,
    NO_AUDIO_TRACK,
    NO_PLAYABLE_AUDIO,
    PROBE_FAILED,
    PROBE_LIMIT,
    ProbeResult,
    TrackInfo,
    VideoFault,
)

PROBESIZE = "2097152"
ANALYZEDURATION = "3000000"
RW_TIMEOUT_US = "8000000"
# 限制单次分配与解码线程数。进程总内存和 CPU 配额由部署环境控制。
INPUT_LIMITS = ("-max_alloc", "134217728", "-threads", "2")
MAX_STREAMS = 64
MAX_JSON_BYTES = 256 * 1024
MAX_STDERR_BYTES = 4096

FFPROBE_FIELDS = (
    "format=format_name,start_time,duration,size:"
    "stream=index,codec_type,codec_name,profile,sample_rate,channels,channel_layout,"
    "start_time,duration,time_base:"
    "stream_disposition=default,attached_pic:"
    "stream_tags=language"
)

_PROTECTED_CODECS = {"encrypted", "drm", "none"}


def input_options(format_name: str) -> list[str]:
    """探测和解码只使用网关已识别的解复用器。"""
    if format_name == "mov":
        return ["-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0"]
    if format_name in ("mp3", "aac", "wav", "flac", "ogg"):
        return ["-f", format_name]
    raise ValueError("unsupported input format")


def build_ffprobe_argv(binary: str, input_url: str, *, format_name: str = "mov") -> list[str]:
    argv = [
        binary,
        "-v", "error",
        *INPUT_LIMITS,
        "-protocol_whitelist", "http,tcp",
        "-rw_timeout", RW_TIMEOUT_US,
        "-probesize", PROBESIZE,
        "-analyzeduration", ANALYZEDURATION,
    ]
    argv += input_options(format_name)
    argv += ["-show_entries", FFPROBE_FIELDS, "-of", "json", "-i", input_url]
    return argv


def _parse_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or text.upper() in ("N/A", "NAN", "INF", "-INF", "UNKNOWN"):
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def _parse_positive(value) -> float | None:
    number = _parse_float(value)
    if number is None or number <= 0:
        return None
    return number


def _parse_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _parse_nonneg_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def parse_probe_json(raw: bytes | str, declared_duration: float | None = None) -> ProbeResult:
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise VideoFault(PROBE_FAILED) from None
    else:
        text = raw
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise VideoFault(PROBE_FAILED) from None
    if not isinstance(data, dict):
        raise VideoFault(PROBE_FAILED)
    fmt = data.get("format")
    if fmt is None:
        fmt = {}
    if not isinstance(fmt, dict):
        raise VideoFault(PROBE_FAILED)
    streams = data.get("streams")
    if streams is None:
        streams = []
    if not isinstance(streams, list) or len(streams) > MAX_STREAMS:
        raise VideoFault(PROBE_FAILED)

    tracks: list[TrackInfo] = []
    seen_indices: set[int] = set()
    video_count = 0
    audio_count = 0
    protected = False
    for item in streams:
        if not isinstance(item, dict):
            raise VideoFault(PROBE_FAILED)
        index = item.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise VideoFault(PROBE_FAILED)
        if index in seen_indices:
            raise VideoFault(PROBE_FAILED)
        seen_indices.add(index)

        codec_type = str(item.get("codec_type") or "").strip().lower()
        codec = str(item.get("codec_name") or "").strip().lower()
        tags = item.get("tags") if isinstance(item.get("tags"), dict) else {}
        disposition = (
            item.get("disposition") if isinstance(item.get("disposition"), dict) else {}
        )
        attached_pic = _parse_nonneg_int(disposition.get("attached_pic", 0)) == 1
        is_default = _parse_nonneg_int(disposition.get("default", 0)) == 1
        profile = item.get("profile")
        profile = str(profile).strip() if isinstance(profile, (str, int, float)) and str(profile).strip() else None
        language = tags.get("language")
        language = str(language).strip().lower() if isinstance(language, str) and language.strip() else None
        if tags.get("encrypted") in ("1", 1, True, "true"):
            protected = True
        if codec in _PROTECTED_CODECS:
            protected = True

        if codec_type == "video":
            if not attached_pic:
                video_count += 1
            continue
        if codec_type != "audio":
            continue
        audio_count += 1
        tracks.append(
            TrackInfo(
                index=index,
                codec=codec,
                profile=profile,
                channels=_parse_int(item.get("channels")),
                sample_rate=_parse_int(item.get("sample_rate")),
                language=language,
                start_s=_parse_float(item.get("start_time")),
                duration_s=_parse_positive(item.get("duration")),
                is_default=is_default,
                attached_pic=attached_pic,
                media_type="audio",
                protected=codec in _PROTECTED_CODECS,
            )
        )

    duration = _parse_positive(fmt.get("duration"))
    if duration is None:
        candidates = [t.duration_s for t in tracks if t.duration_s]
        if candidates:
            duration = max(candidates)
    if duration is None and declared_duration is not None:
        duration = declared_duration if declared_duration > 0 else None

    return ProbeResult(
        format_name=str(fmt.get("format_name") or ""),
        format_start_s=_parse_float(fmt.get("start_time")),
        duration_s=duration,
        size=_parse_int(fmt.get("size")),
        tracks=tuple(tracks),
        video_count=video_count,
        audio_count=audio_count,
        protected=protected,
        declared_duration_s=declared_duration,
    )


def _lang_group(language: str | None) -> str:
    if not language:
        return ""
    value = language.strip().lower().replace("_", "-")
    primary = value.split("-", 1)[0]
    if primary in ("zh", "zho", "chi", "cmn", "chs", "cht"):
        return "zh"
    if primary in ("und", "unknown", "mul", "zxx"):
        return ""
    return primary


def select_track(
    probe: ProbeResult,
    language_pref: str = "",
    explicit_index: int | None = None,
) -> TrackInfo:
    audio_tracks = probe.audio_tracks()
    if not audio_tracks:
        raise VideoFault(NO_AUDIO_TRACK)
    if probe.protected:
        raise VideoFault("PROTECTED_CONTENT")
    playable = [t for t in audio_tracks if not t.protected and t.codec]
    if not playable:
        raise VideoFault(NO_PLAYABLE_AUDIO)

    if explicit_index is not None:
        for track in playable:
            if track.index == explicit_index:
                return track
        raise VideoFault(INVALID_TRACK)

    pref_groups = {_lang_group(item) for item in language_pref.replace(",", " ").split() if item.strip()}
    pref_groups.discard("")

    def sort_key(track: TrackInfo):
        group = _lang_group(track.language)
        if pref_groups:
            lang_rank = 0 if group in pref_groups else (1 if not group else 2)
        else:
            lang_rank = 0
        default_rank = 0 if track.is_default else 1
        channel_rank = 0 if track.channels in (None, 1, 2) else 1
        return (lang_rank, default_rank, channel_rank, track.index)

    return sorted(playable, key=sort_key)[0]


def resolve_duration(probe: ProbeResult, track: TrackInfo, declared: float | None = None) -> float | None:
    for value in (track.duration_s, probe.duration_s, declared, probe.declared_duration_s):
        if value is not None and value > 0 and math.isfinite(value):
            return float(value)
    return None


def _minimal_env(cwd: str | None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": cwd or "/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return env


async def run_ffprobe(
    binary: str,
    input_url: str,
    *,
    timeout: float,
    max_json_bytes: int = MAX_JSON_BYTES,
    format_name: str = "mov",
    cwd: str | None = None,
) -> bytes:
    """运行受限 FFprobe; 返回 stdout JSON 字节。失败抛 VideoFault。"""
    owns_workdir = cwd is None
    workdir = cwd or tempfile.mkdtemp(prefix="va-probe-")
    argv = build_ffprobe_argv(binary, input_url, format_name=format_name)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_minimal_env(workdir),
            cwd=workdir,
        )
    except OSError:
        if owns_workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        raise VideoFault("DEPENDENCY_MISSING") from None

    async def _read_stdout() -> bytes:
        chunks = bytearray()
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            if len(chunks) + len(chunk) > max_json_bytes:
                raise VideoFault(PROBE_LIMIT)
            chunks.extend(chunk)
        return bytes(chunks)

    async def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        kept = 0
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            kept += len(chunk)
            if kept > MAX_STDERR_BYTES:
                # 继续排空但丢弃, 避免管道阻塞子进程
                continue

    stdout_task = asyncio.create_task(_read_stdout())
    stderr_task = asyncio.create_task(_drain_stderr())
    try:
        try:
            raw, _, _ = await asyncio.wait_for(
                asyncio.gather(stdout_task, stderr_task, proc.wait()),
                timeout=max(0.1, timeout),
            )
        except (asyncio.TimeoutError, VideoFault):
            raise VideoFault(PROBE_LIMIT) from None
        if proc.returncode != 0:
            raise VideoFault(PROBE_FAILED)
        return raw
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        stdout_task.cancel()
        stderr_task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        # 超限时 stdout 消费者可能提前退出。先排空已终止进程的管道再等待退出。
        try:
            await asyncio.wait_for(proc.communicate(), timeout=2.0)
        except (asyncio.TimeoutError, OSError):
            pass
        if owns_workdir:
            shutil.rmtree(workdir, ignore_errors=True)
