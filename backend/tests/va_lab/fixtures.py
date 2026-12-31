"""合成测试媒体生成 (仅使用 ffmpeg lavfi 音调/静音, 不播放声音)。"""

from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

FIXTURE_NAMES = (
    "tail.mp4",
    "fast.mp4",
    "video-only.mp4",
    "only-audio.mp4",
    "multi.mp4",
    "quiet.mp4",
    "reference.mp3",
    "reference.wav",
    "reference.aac",
    "padded.mp4",
)


def _run(ffmpeg: str, args: list[str], cwd: Path) -> None:
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args]
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr[-400:]}")


def _write_padded(source: Path, target: Path) -> None:
    raw = source.read_bytes()
    pos = 0
    while pos + 8 <= len(raw):
        size, typ = struct.unpack_from(">I4s", raw, pos)
        if typ == b"moov":
            break
        if not (8 <= size <= len(raw) - pos):
            raise RuntimeError("invalid mp4 box")
        pos += size
    else:
        raise RuntimeError("missing moov")
    if b"mdat" not in raw[:pos]:
        raise RuntimeError("unexpected layout")
    gap = 68 * 1024 * 1024
    with target.open("wb") as fp:
        fp.write(raw[:pos])
        fp.write(struct.pack(">I4s", gap, b"free"))
        fp.seek(pos + gap)
        fp.write(raw[pos:])


def ensure_fixtures(directory: str | Path) -> Path:
    """幂等生成全部合成夹具, 已存在时直接复用。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")
    present = {p.name for p in directory.iterdir() if p.is_file()}
    if all(name in present for name in FIXTURE_NAMES):
        return directory
    if "tail.mp4" not in present:
        _run(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "color=black:s=160x90:r=10:d=12",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=6",
                "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100:duration=6",
                "-filter_complex", "[1:a][2:a]concat=n=2:v=0:a=1[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "mpeg4", "-c:a", "aac", "-b:a", "128k",
                "-metadata:s:a:0", "language=zho", "tail.mp4",
            ],
            directory,
        )
    if "fast.mp4" not in present:
        _run(
            ffmpeg,
            ["-i", "tail.mp4", "-c", "copy", "-movflags", "+faststart", "fast.mp4"],
            directory,
        )
    if "video-only.mp4" not in present:
        _run(
            ffmpeg,
            ["-i", "tail.mp4", "-map", "0:v:0", "-c", "copy", "-an", "video-only.mp4"],
            directory,
        )
    if "only-audio.mp4" not in present:
        _run(
            ffmpeg,
            [
                "-i", "fast.mp4", "-map", "0:a:0", "-c", "copy",
                "-movflags", "+faststart", "only-audio.mp4",
            ],
            directory,
        )
    if "multi.mp4" not in present:
        _run(
            ffmpeg,
            [
                "-i", "fast.mp4",
                "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=44100:duration=12",
                "-map", "0:v:0", "-map", "1:a:0", "-map", "0:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-metadata:s:a:0", "language=eng",
                "-metadata:s:a:1", "language=zho",
                "-disposition:a:0", "0", "-disposition:a:1", "default",
                "-movflags", "+faststart", "multi.mp4",
            ],
            directory,
        )
    if "quiet.mp4" not in present:
        _run(
            ffmpeg,
            [
                "-i", "fast.mp4",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=12",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac",
                "-movflags", "+faststart", "quiet.mp4",
            ],
            directory,
        )
    if "reference.mp3" not in present:
        _run(
            ffmpeg,
            [
                "-i", "fast.mp4", "-map", "0:a:0",
                "-c:a", "libmp3lame", "-b:a", "192k", "reference.mp3",
            ],
            directory,
        )
    if "reference.wav" not in present:
        _run(
            ffmpeg,
            [
                "-i", "fast.mp4", "-map", "0:a:0",
                "-c:a", "pcm_s16le", "-ar", "44100", "-ac", "2", "reference.wav",
            ],
            directory,
        )
    if "reference.aac" not in present:
        _run(
            ffmpeg,
            [
                "-i", "fast.mp4", "-map", "0:a:0",
                "-c:a", "copy", "-f", "adts", "reference.aac",
            ],
            directory,
        )
    if "padded.mp4" not in present:
        _write_padded(directory / "tail.mp4", directory / "padded.mp4")
    return directory
