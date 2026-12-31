"""输出格式决策与 FFmpeg 参数构造。"""

from __future__ import annotations

import math
import shutil
import subprocess
import threading

from .models import (
    PlaybackPlan,
    ProbeResult,
    SourceSpec,
    TrackInfo,
)
from .probe import INPUT_LIMITS, input_options

OUTPUT_SPECS = {
    "mp3": ("audio/mpeg", ".mp3"),
    "aac_adts": ("audio/aac", ".aac"),
    "mp3_copy": ("audio/mpeg", ".mp3"),
    "wav_file": ("audio/wav", ".wav"),
}
ALLOWED_MODES = ("mp3", "auto", "aac_adts", "mp3_copy", "wav_file")
AAC_LC_SAMPLE_RATES = {8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000}
MP3_SAMPLE_RATES = {8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000}
MP3_BITRATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)


_dependency_lock = threading.Lock()
_dependency_cache: dict | None = None


def detect_dependencies(*, refresh: bool = False) -> dict:
    """运行中的请求沿用上次结果，新探测完成后一次性替换。"""
    global _dependency_cache
    previous = _dependency_cache
    if previous is not None and not refresh:
        return previous
    with _dependency_lock:
        if previous is _dependency_cache:
            _dependency_cache = _probe_dependencies()
        return _dependency_cache


def _probe_dependencies() -> dict:
    """探测本机是否具备视频音频提取所需的 FFmpeg 能力 (只读探测, 缓存)。"""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    info = {
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
        "libmp3lame": False,
        "mov_demuxer": False,
        "adts_muxer": False,
        "mp3_muxer": False,
        "wav_muxer": False,
        "ready": False,
        "error": "",
    }
    if not ffmpeg or not ffprobe:
        info["error"] = "missing_binary"
        return info

    def _run(args: list[str]) -> str:
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", *args],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return (proc.stdout or "") + (proc.stderr or "")
        except (OSError, subprocess.SubprocessError):
            return ""

    encoders = _run(["-encoders"])
    demuxers = _run(["-demuxers"])
    muxers = _run(["-muxers"])
    info["libmp3lame"] = "libmp3lame" in encoders
    info["mov_demuxer"] = "mov" in demuxers
    info["adts_muxer"] = "adts" in muxers
    info["mp3_muxer"] = "mp3" in muxers
    info["wav_muxer"] = "wav" in muxers
    info["ready"] = bool(
        info["libmp3lame"] and info["mov_demuxer"] and info["mp3_muxer"]
    )
    if not info["ready"]:
        info["error"] = "missing_codec"
    return info


def dependencies_ready() -> bool:
    return bool(detect_dependencies().get("ready"))


def choose_output(probe: ProbeResult, track: TrackInfo, mode: str) -> str:
    mode = (mode or "mp3").strip().lower()
    if mode == "aac_adts":
        if (
            track.codec == "aac"
            and track.profile
            and track.profile.upper() in ("LC", "LOW")
            and track.channels in (1, 2)
            and track.sample_rate in AAC_LC_SAMPLE_RATES
            and detect_dependencies().get("adts_muxer")
        ):
            return "aac_adts"
        return "mp3"
    if mode == "mp3_copy":
        if (
            track.codec == "mp3"
            and track.channels in (1, 2)
            and track.sample_rate in MP3_SAMPLE_RATES
            and detect_dependencies().get("mp3_muxer")
        ):
            return "mp3_copy"
        return "mp3"
    if mode == "wav_file":
        return "wav_file"
    # auto 仅采纳有明确依据的设备档案; 当前无档案, 保守回退 MP3
    return "mp3"


def is_output_supported(output: str) -> bool:
    deps = detect_dependencies()
    if output in ("mp3", "mp3_copy"):
        return bool(deps.get("ffmpeg") and deps.get("libmp3lame") and deps.get("mp3_muxer"))
    if output == "aac_adts":
        return bool(deps.get("ffmpeg") and deps.get("adts_muxer"))
    if output == "wav_file":
        return bool(deps.get("ffmpeg") and deps.get("wav_muxer"))
    return False


def build_plan(
    source: SourceSpec,
    probe: ProbeResult,
    track: TrackInfo,
    *,
    mode: str = "mp3",
    offset_s: float = 0.0,
    seekable: bool = True,
    duration_s: float | None = None,
) -> PlaybackPlan:
    output = choose_output(probe, track, mode)
    mime, ext = OUTPUT_SPECS[output]
    delivery = "complete_file" if output == "wav_file" else "live_http"
    return PlaybackPlan(
        source=source,
        track=track,
        output=output,
        delivery=delivery,
        offset_s=max(0.0, float(offset_s)),
        duration_s=duration_s,
        seekable=bool(seekable),
        mime=mime,
        ext=ext,
        input_format=probe.input_format,
    )


def to_input_time(probe: ProbeResult, track: TrackInfo, target_s: float) -> float:
    """将选中音轨的相对时间换算为容器输入时间。

    input_offset = target + stream.start_time - format.start_time
    """
    stream_start = track.start_s if track.start_s is not None and math.isfinite(track.start_s) else 0.0
    format_start = (
        probe.format_start_s
        if probe.format_start_s is not None and math.isfinite(probe.format_start_s)
        else 0.0
    )
    return max(0.0, target_s + stream_start - format_start)


def build_ffmpeg_argv(
    binary: str,
    input_url: str,
    plan: PlaybackPlan,
    *,
    input_offset: float | None = None,
    out_path: str | None = None,
) -> list[str]:
    """构造转码/封装参数。所有索引与时间均做二次校验。"""
    idx = plan.track.index
    if type(idx) is not int or idx < 0:
        raise ValueError("bad stream index")
    pos = plan.offset_s if input_offset is None else input_offset
    if not math.isfinite(pos) or pos < 0:
        raise ValueError("bad timestamp")
    if out_path is not None:
        pass
    args = [
        binary,
        "-nostdin", "-hide_banner", "-loglevel", "error",
        *INPUT_LIMITS, "-filter_threads", "1",
        "-protocol_whitelist", "http,tcp",
        "-rw_timeout", "8000000",
        "-probesize", "2097152",
        "-analyzeduration", "3000000",
        *input_options(plan.input_format),
    ]
    if plan.offset_s > 0:
        if input_offset is None:
            raise ValueError("missing seek mapping")
        if pos <= 0:
            raise ValueError("bad offset")
        args += ["-ss", f"{pos:.6f}"]
    args += ["-i", input_url, "-map", f"0:{idx}", "-vn", "-sn", "-dn",
             "-map_metadata", "-1", "-map_chapters", "-1"]
    if plan.output == "aac_adts":
        args += ["-c:a", "copy", "-f", "adts", "pipe:1"]
    elif plan.output == "mp3_copy":
        args += ["-c:a", "copy", "-write_xing", "0", "-id3v2_version", "0",
                 "-f", "mp3", "-flush_packets", "1", "pipe:1"]
    elif plan.output == "wav_file":
        if not out_path:
            raise ValueError("missing output path")
        args += ["-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2",
                 "-fs", str(64 * 1024 * 1024), "-f", "wav", "-y", out_path]
    else:
        args += [
            "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            "-write_xing", "0", "-id3v2_version", "0",
            "-f", "mp3", "-flush_packets", "1", "pipe:1",
        ]
    return args
