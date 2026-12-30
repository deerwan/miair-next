"""会真实拉流、解码并测量的无声模拟音箱。"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from array import array
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger("miair")

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2
WINDOW_BYTES = BYTES_PER_SECOND  # 1 秒 16kHz 单声道 s16le


def measure_one_second(pcm: bytes) -> dict:
    assert len(pcm) == WINDOW_BYTES
    x = array("h")
    x.frombytes(pcm)
    if array("h").itemsize == 2:
        import sys

        if sys.byteorder != "little":
            x.byteswap()
    rms = math.sqrt(sum(v * v for v in x) / len(x)) / 32768
    hz = sum(a < 0 <= b for a, b in zip(x, x[1:]))
    return {"dbfs": 20 * math.log10(max(rms, 1e-9)), "tone_hz": hz, "rms": rms}


class FakeSpeaker:
    """实现 SpeakerController 最小接口的无声假音箱。"""

    def __init__(
        self,
        spec,
        *,
        mode: str = "normal",
        allowed_netloc: str = "127.0.0.1:18200",
        allowed_path_prefix: str = "/media/video-audio/",
        legacy_paths: set[str] | None = None,
        playback_rate: float = 1.0,
        ffmpeg_bin: str = "ffmpeg",
    ):
        self.speaker = spec
        self.did = getattr(spec, "did", "")
        self.mode = mode
        self.allowed_netloc = allowed_netloc
        self.allowed_path_prefix = allowed_path_prefix
        self.legacy_paths = set(legacy_paths or ())
        self.playback_rate = playback_rate
        self.ffmpeg_bin = ffmpeg_bin
        self.volume = 0
        self.status = 0
        self.command_at = 0.0
        self.get_at = 0.0
        self.first_audio_at: float | None = None
        self.first_pcm_at: float | None = None
        self.samples = 0
        self.rms = 0.0
        self.rms_dbfs = -180.0
        self.last_tone = 0
        self.tones: list[dict] = []
        self.tone_history: list[int] = []
        self.requests: list[dict] = []
        self.commands: list[dict] = []
        self.urls: list[str] = []
        self.rejected_urls: list[str] = []
        self.exit_code: int | None = None
        self.disconnect_reason = ""
        self.status_override: int | None = None
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task | None = None
        self._decoder = None
        self._decoder_tasks: list[asyncio.Task] = []
        self._closed = False
        self._active = 0
        self._sum_sq = 0.0
        self._pcm_buf = bytearray()
        self._stderr_tail = bytearray()
        self._seq = 0

    # ---- URL 校验 ----

    def is_allowed_url(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        if parts.scheme != "http":
            return False
        if parts.netloc != self.allowed_netloc:
            return False
        if parts.query or parts.fragment:
            return False
        path = parts.path
        if path in self.legacy_paths:
            return True
        return path.startswith(self.allowed_path_prefix)

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                trust_env=False,
                auto_decompress=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(
                    total=None, connect=3, sock_connect=3, sock_read=15
                ),
            )
        return self._session

    def _reset_run(self) -> None:
        self.get_at = 0.0
        self.first_audio_at = None
        self.first_pcm_at = None
        self.samples = 0
        self.rms = 0.0
        self.rms_dbfs = -180.0
        self.last_tone = 0
        self.tones = []
        self.exit_code = None
        self.disconnect_reason = ""
        self._sum_sq = 0.0
        self._pcm_buf = bytearray()
        self._stderr_tail = bytearray()

    # ---- 控制接口 ----

    async def play_url(self, url: str, audio_id=None) -> bool:
        if not self.is_allowed_url(url):
            self.rejected_urls.append(url)
            raise ValueError("fake speaker refused unexpected url")
        self._seq += 1
        seq = self._seq
        await self._cancel_playback()
        self._reset_run()
        self.command_at = time.monotonic()
        self.commands.append({"seq": seq, "at": self.command_at, "url": url})
        self.urls.append(url)
        if self.mode == "reject":
            return False
        if self.mode == "accepted_no_get":
            return True
        self._task = asyncio.create_task(self._fetch_loop(url, seq))
        self._active = 1
        if self.mode == "delayed_ack":
            await asyncio.sleep(0.4)
        return True

    async def get_status(self) -> dict:
        if self.status_override is not None:
            return {"status": self.status_override, "volume": self.volume}
        return {"status": self.status, "volume": self.volume}

    async def pause(self) -> bool:
        await self._cancel_playback()
        self.status = 0 if self.mode == "stop_as_pause" else 2
        return True

    async def stop(self) -> bool:
        await self._cancel_playback()
        self.status = 0
        await self._cancel_decoder()
        return True

    async def set_volume(self, volume: int) -> bool:
        self.volume = max(0, min(100, int(volume)))
        return True

    async def get_volume(self) -> int:
        return self.volume

    async def search_audio_id(self, title: str, artist: str = "") -> str:
        return ""

    # ---- 拉流与解码 ----

    async def _cancel_playback(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self._active > 0:
            self._active = 0
        await self._cancel_decoder()

    async def _cancel_decoder(self) -> None:
        proc = self._decoder
        self._decoder = None
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except (asyncio.TimeoutError, Exception):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.5)
                    except (asyncio.TimeoutError, Exception):
                        pass
            self.exit_code = proc.returncode
        tasks = self._decoder_tasks
        self._decoder_tasks = []
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _start_decoder(self, fmt: str) -> None:
        cmd = [
            self.ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "pipe",
            "-f", fmt, "-i", "pipe:0",
            "-map", "0:a:0", "-vn", "-sn", "-dn",
            "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
        ]
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": "/tmp",
            "TMPDIR": "/tmp",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        self._decoder = proc
        self._decoder_tasks = [
            asyncio.create_task(self._consume_pcm(proc.stdout)),
            asyncio.create_task(self._drain_stderr(proc.stderr)),
        ]

    async def _drain_stderr(self, stream) -> None:
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    break
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > 512:
                    del self._stderr_tail[: len(self._stderr_tail) - 512]
        except (asyncio.CancelledError, Exception):
            return

    async def _consume_pcm(self, stream) -> None:
        try:
            while True:
                chunk = await stream.read(8192)
                if not chunk:
                    break
                if self.first_pcm_at is None:
                    self.first_pcm_at = time.monotonic()
                self._pcm_buf.extend(chunk)
                while len(self._pcm_buf) >= WINDOW_BYTES:
                    window = bytes(self._pcm_buf[:WINDOW_BYTES])
                    del self._pcm_buf[:WINDOW_BYTES]
                    result = measure_one_second(window)
                    second = len(self.tones) + 1
                    self.tones.append(
                        {"second": second, **result}
                    )
                    self.last_tone = result["tone_hz"]
                    self.tone_history.append(result["tone_hz"])
                    x = array("h")
                    x.frombytes(window)
                    self._sum_sq += sum(v * v for v in x)
                    self.samples += WINDOW_BYTES // 2
                    if self.samples:
                        rms = math.sqrt(self._sum_sq / self.samples) / 32768
                        self.rms = rms
                        self.rms_dbfs = 20 * math.log10(max(rms, 1e-9))
        except asyncio.CancelledError:
            return
        except Exception:
            return

    def _format_for_url(self, url: str) -> str:
        path = urlsplit(url).path.lower()
        if path.endswith(".aac"):
            return "aac"
        if path.endswith(".wav"):
            return "wav"
        return "mp3"

    async def _fetch_loop(self, url: str, seq: int) -> None:
        session = self._get_session()
        try:
            if self.mode == "normal":
                try:
                    async with session.head(url, allow_redirects=False) as head:
                        self.requests.append(
                            {"seq": seq, "method": "HEAD", "status": head.status,
                             "at": time.monotonic()}
                        )
                except Exception:
                    pass
            headers = {}
            if self.mode == "range0":
                headers["Range"] = "bytes=0-"
            attempts = 2 if self.mode == "retry" else 1
            for attempt in range(attempts):
                dropped = await self._do_get(session, url, headers, seq, attempt)
                if self.mode == "retry" and dropped and attempt + 1 < attempts:
                    await self._cancel_decoder()
                    self._reset_decode_stats_keep_clock()
                    await asyncio.sleep(0.1)
                    continue
                break
        except asyncio.CancelledError:
            self.disconnect_reason = self.disconnect_reason or "cancelled"
            raise
        except Exception:
            self.disconnect_reason = self.disconnect_reason or "error"
        finally:
            if self.status == 1:
                self.status = 0
            if self._task is asyncio.current_task():
                self._task = None
                self._active = 0

    def _reset_decode_stats_keep_clock(self) -> None:
        self._sum_sq = 0.0
        self._pcm_buf = bytearray()
        self.samples = 0
        self.tones = []

    async def _do_get(self, session, url: str, headers: dict, seq: int, attempt: int = 0) -> bool:
        async with session.get(
            url, headers=headers, allow_redirects=False
        ) as resp:
            self.requests.append(
                {
                    "seq": seq,
                    "method": "GET",
                    "status": resp.status,
                    "at": time.monotonic(),
                    "headers": dict(resp.headers),
                }
            )
            self.get_at = time.monotonic()
            if resp.status != 200:
                self.disconnect_reason = f"http_{resp.status}"
                return False
            content_length = resp.headers.get("Content-Length")
            if self.mode == "needs_length" and not content_length:
                self.disconnect_reason = "needs_length"
                return False
            fmt = self._format_for_url(url)
            await self._start_decoder(fmt)
            proc = self._decoder
            assert proc is not None and proc.stdin is not None
            if fmt == "mp3":
                bytes_per_second = 24000.0
            elif fmt == "wav":
                bytes_per_second = 176400.0
            else:
                bytes_per_second = 16000.0
            received = 0
            pace_start = time.monotonic()
            try:
                async for chunk in resp.content.iter_chunked(8192):
                    if not chunk:
                        continue
                    if self.first_audio_at is None:
                        self.first_audio_at = time.monotonic()
                    if self.status == 0:
                        self.status = 1
                    received += len(chunk)
                    if self.mode in ("drop", "retry") and attempt == 0 and received >= 32768:
                        self.disconnect_reason = "dropped"
                        return True
                    if proc.returncode is None:
                        try:
                            proc.stdin.write(chunk)
                            await proc.stdin.drain()
                        except (BrokenPipeError, ConnectionError):
                            self.disconnect_reason = "decoder_closed"
                            return False
                    if self.playback_rate and self.playback_rate > 0:
                        audio_s = received / bytes_per_second
                        target = audio_s / self.playback_rate
                        elapsed = time.monotonic() - pace_start
                        if target > elapsed:
                            await asyncio.sleep(min(target - elapsed, 0.5))
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, ConnectionError):
                self.disconnect_reason = "network_error"
                return True
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            try:
                self.exit_code = await asyncio.wait_for(proc.wait(), timeout=10.0)
            except (asyncio.TimeoutError, Exception):
                self.exit_code = proc.returncode
            self.disconnect_reason = self.disconnect_reason or "eof"
            return False

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._cancel_playback()
        await self._cancel_decoder()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        assert self._active == 0
        assert self._task is None or self._task.done()
