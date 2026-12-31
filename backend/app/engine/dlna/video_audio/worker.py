"""FFmpeg 子进程管理: 首帧校验、有界队列、背压与回收。"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import tempfile
from collections import deque

from .models import (
    ENCODE_FAILED,
    FIRST_FRAME_TIMEOUT,
    NO_OUTPUT,
    VideoFault,
)

BLOCK_SIZE = 16384
QUEUE_BLOCKS = 8
PREFILL_BYTES = 12 * 1024
MAX_PROBE_BYTES = 64 * 1024
MAX_STDERR_BYTES = 512
PACE_LEAD_S = 4.0

_MPEG1_L3_BITRATES = (
    0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0,
)
_MPEG2_L3_BITRATES = (
    0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0,
)
_ADTS_SAMPLE_RATES = (
    96000, 88200, 64000, 48000, 44100, 32000,
    24000, 22050, 16000, 12000, 11025, 8000,
)


def mp3_frame_info(data: bytes | bytearray, offset: int = 0) -> tuple[int, float] | None:
    """校验并返回 (MP3 帧长度, 帧时长秒); 仅接受 Layer III 常见采样率/码率。"""
    if len(data) < offset + 4:
        return None
    b0, b1, b2 = data[offset], data[offset + 1], data[offset + 2]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    version = (b1 >> 3) & 0x03  # 3=MPEG1, 2=MPEG2, 0=MPEG2.5, 1=reserved
    layer = (b1 >> 1) & 0x03  # 1=Layer III
    if version == 1 or layer != 1:  # 仅 Layer III
        return None
    bitrate_idx = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    padding = (b2 >> 1) & 0x01
    if bitrate_idx in (0, 15) or sr_idx == 3:
        return None
    if version == 3:
        bitrate = _MPEG1_L3_BITRATES[bitrate_idx]
        sample_rate = (44100, 48000, 32000)[sr_idx]
        frame_len = (144 * bitrate * 1000) // sample_rate + padding
        samples_per_frame = 1152
    else:
        bitrate = _MPEG2_L3_BITRATES[bitrate_idx]
        sample_rate = (22050, 24000, 16000)[sr_idx] if version == 2 else (11025, 12000, 8000)[sr_idx]
        frame_len = (72 * bitrate * 1000) // sample_rate + padding
        samples_per_frame = 576
    if frame_len < 24 or frame_len > 4096:
        return None
    return frame_len, samples_per_frame / sample_rate


def mp3_frame_length(data: bytes | bytearray, offset: int = 0) -> int | None:
    info = mp3_frame_info(data, offset)
    return info[0] if info is not None else None


def adts_frame_info(data: bytes | bytearray, offset: int = 0) -> tuple[int, float] | None:
    """返回 (ADTS 帧长度, 帧时长秒)。"""
    if len(data) < offset + 7:
        return None
    b0, b1, b2 = data[offset], data[offset + 1], data[offset + 2]
    if b0 != 0xFF or (b1 & 0xF0) != 0xF0:
        return None
    if (b1 & 0x06) != 0:  # layer 必须为 00
        return None
    sr_idx = (b2 >> 2) & 0x0F
    if sr_idx >= len(_ADTS_SAMPLE_RATES):
        return None
    b3, b4, b5 = data[offset + 3], data[offset + 4], data[offset + 5]
    b6 = data[offset + 6]
    frame_len = ((b3 & 0x03) << 11) | (b4 << 3) | (b5 >> 5)
    header_len = 7 if (b1 & 0x01) else 9
    if frame_len <= header_len or frame_len > 8192:
        return None
    blocks = (b6 & 0x03) + 1
    return frame_len, (1024 * blocks) / _ADTS_SAMPLE_RATES[sr_idx]


def adts_frame_length(data: bytes | bytearray, offset: int = 0) -> int | None:
    info = adts_frame_info(data, offset)
    return info[0] if info is not None else None


def has_two_mp3_frames(data: bytes | bytearray, offset: int = 0) -> bool:
    first = mp3_frame_length(data, offset)
    if first is None:
        return False
    second = mp3_frame_length(data, offset + first)
    return second is not None


def has_two_adts_frames(data: bytes | bytearray, offset: int = 0) -> bool:
    first = adts_frame_length(data, offset)
    if first is None:
        return False
    second = adts_frame_length(data, offset + first)
    return second is not None


def _is_valid_header(output: str, data: bytes | bytearray) -> bool:
    if output in ("mp3", "mp3_copy"):
        return has_two_mp3_frames(data, 0)
    if output == "aac_adts":
        return has_two_adts_frames(data, 0)
    if output == "wav_file":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    return False


class _OutputMeter:
    """按输出帧累计已产出的音频时长, 供实时限速使用。"""

    def __init__(self, output: str):
        if output in ("mp3", "mp3_copy"):
            self._info = mp3_frame_info
        elif output == "aac_adts":
            self._info = adts_frame_info
        else:
            self._info = None
        self._buf = bytearray()

    def feed(self, data: bytes) -> float:
        if self._info is None:
            return 0.0
        buf = self._buf
        buf.extend(data)
        pos = 0
        size = len(buf)
        total = 0.0
        while pos < size:
            info = self._info(buf, pos)
            if info is None:
                nxt = buf.find(b"\xff", pos + 1)
                if nxt < 0:
                    pos = size
                    break
                pos = nxt
                continue
            length, duration = info
            if pos + length > size:
                break
            total += duration
            pos += length
        if pos:
            del buf[:pos]
        if len(buf) > 65536:
            del buf[:-1024]
        return total


class WorkerError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class AudioWorker:
    """一次编码尝试一个受管理的 FFmpeg worker。"""

    def __init__(
        self,
        argv: list[str],
        *,
        output: str = "mp3",
        prefill_bytes: int = PREFILL_BYTES,
        queue_blocks: int = QUEUE_BLOCKS,
        block_size: int = BLOCK_SIZE,
        first_frame_timeout: float = 12.0,
        file_path: str | None = None,
        cwd: str | None = None,
    ):
        self.argv = list(argv)
        self.output = output
        self.prefill_bytes = prefill_bytes
        self.block_size = block_size
        self.first_frame_timeout = first_frame_timeout
        self.file_path = file_path
        self._owns_cwd = cwd is None
        self._cwd = cwd or tempfile.mkdtemp(prefix="va-worker-")
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=queue_blocks)
        self._prefill: deque[bytes] = deque()
        self._probe_buf = bytearray()
        self._ready = asyncio.Event()
        self._done = asyncio.Event()
        self._eof = False
        self._closed = False
        self._proc: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task] = []
        self._stderr_tail = bytearray()
        self.error: str | None = None
        self.valid_frames = False
        self.finished_ok = False
        self.output_bytes = 0
        self.started_at = 0.0
        self._meter = _OutputMeter(output)
        self._media_s = 0.0
        self._pace_anchor: float | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.started_at = loop.time()
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self._cwd,
            "TMPDIR": self._cwd,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=(
                    asyncio.subprocess.DEVNULL
                    if self.output == "wav_file"
                    else asyncio.subprocess.PIPE
                ),
                stderr=asyncio.subprocess.PIPE,
                cwd=self._cwd,
                env=env,
                start_new_session=(os.name == "posix"),
            )
        except OSError:
            self.error = "DEPENDENCY_MISSING"
            self.finished_ok = False
            self._ready.set()
            self._eof = True
            self._done.set()
            raise WorkerError("DEPENDENCY_MISSING") from None
        self._tasks = [
            asyncio.create_task(self._pump(), name="va-worker-pump"),
            asyncio.create_task(self._drain_stderr(), name="va-worker-stderr"),
        ]

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > MAX_STDERR_BYTES:
                    del self._stderr_tail[: len(self._stderr_tail) - MAX_STDERR_BYTES]
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            return

    def _push_chunks(self, data: bytes) -> None:
        for pos in range(0, len(data), self.block_size):
            part = data[pos : pos + self.block_size]
            if part:
                self._prefill.append(part)
                self.output_bytes += len(part)

    async def _pace(self, loop: asyncio.AbstractEventLoop) -> None:
        """限制产出领先实时播放不超过固定预取时长, 避免下游缓冲无界堆积。"""
        if self._pace_anchor is None:
            self._pace_anchor = loop.time()
        ahead = self._media_s - (PACE_LEAD_S + (loop.time() - self._pace_anchor))
        if ahead > 0:
            await asyncio.sleep(ahead)

    async def _pump(self) -> None:
        proc = self._proc
        assert proc is not None
        loop = asyncio.get_running_loop()
        try:
            if self.output == "wav_file":
                rc = await proc.wait()
                if rc != 0:
                    self.error = ENCODE_FAILED
                elif not self.file_path or not os.path.isfile(self.file_path):
                    self.error = NO_OUTPUT
                else:
                    size = os.path.getsize(self.file_path)
                    if size <= 44:
                        self.error = NO_OUTPUT
                    else:
                        with open(self.file_path, "rb") as fp:
                            head = fp.read(12)
                        if _is_valid_header("wav_file", head):
                            self.valid_frames = True
                            self.output_bytes = size
                            self.finished_ok = True
                        else:
                            self.error = NO_OUTPUT
                self._ready.set()
                return

            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(self.block_size * 2)
                if not chunk:
                    break
                if not self._ready.is_set():
                    self._probe_buf.extend(chunk)
                    if len(self._probe_buf) > MAX_PROBE_BYTES and not self.valid_frames:
                        if not _is_valid_header(self.output, self._probe_buf):
                            self.error = NO_OUTPUT
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                            break
                    if not self.valid_frames and _is_valid_header(self.output, self._probe_buf):
                        self.valid_frames = True
                    if self.valid_frames and len(self._probe_buf) >= self.prefill_bytes:
                        probe = bytes(self._probe_buf)
                        self._probe_buf.clear()
                        self._media_s += self._meter.feed(probe)
                        self._pace_anchor = loop.time()
                        self._push_chunks(probe)
                        self._ready.set()
                    continue
                self._media_s += self._meter.feed(chunk)
                await self._pace(loop)
                self.output_bytes += len(chunk)
                for pos in range(0, len(chunk), self.block_size):
                    await self._queue.put(chunk[pos : pos + self.block_size])

            rc = await proc.wait()
            if not self._ready.is_set():
                if not self.valid_frames and _is_valid_header(self.output, self._probe_buf):
                    self.valid_frames = True
                if self.valid_frames and len(self._probe_buf) > 0:
                    self._push_chunks(bytes(self._probe_buf))
                    self._probe_buf.clear()
                    self._ready.set()
                else:
                    self.error = self.error or (NO_OUTPUT if rc == 0 else ENCODE_FAILED)
                    self._ready.set()
            if rc != 0:
                self.error = self.error or ENCODE_FAILED
            self.finished_ok = rc == 0 and self.error is None and self.valid_frames
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            self.error = self.error or ENCODE_FAILED
            self._ready.set()
        finally:
            self._eof = True
            self._done.set()
            try:
                self._queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def wait_ready(self, timeout: float | None = None) -> None:
        if self._ready.is_set():
            if not self.valid_frames:
                raise WorkerError(self.error or NO_OUTPUT)
            return
        limit = self.first_frame_timeout if timeout is None else timeout
        ready_task = asyncio.create_task(self._ready.wait())
        done_task = asyncio.create_task(self._done.wait())
        try:
            done, _pending = await asyncio.wait(
                {ready_task, done_task},
                timeout=max(0.05, limit),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                self.error = FIRST_FRAME_TIMEOUT
                raise WorkerError(FIRST_FRAME_TIMEOUT)
            if not self.valid_frames:
                raise WorkerError(self.error or NO_OUTPUT)
        finally:
            for task in (ready_task, done_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(ready_task, done_task, return_exceptions=True)

    async def read_block(self, timeout: float = 10.0) -> bytes | None:
        if self._prefill:
            return self._prefill.popleft()
        if not self._queue.empty():
            item = self._queue.get_nowait()
            if item is None:
                self._eof = True
                return None
            return item
        if self._eof:
            return None
        try:
            item = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            if self._eof:
                return None
            raise WorkerError("QUEUE_STALLED") from None
        if item is None:
            self._eof = True
            return None
        return item

    def verify_successful_eof(self) -> bool:
        return bool(self.finished_ok and self.error is None and self.valid_frames)

    def error_category(self) -> str:
        return self.error or ("OK" if self.finished_ok else "NO_OUTPUT")

    async def _drain_stdout(self, stream) -> None:
        try:
            while await stream.read(65536):
                pass
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            return

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        tasks = self._tasks
        self._tasks = []
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if proc is not None:
            # 子进程退出时管道中仍可能有积压数据。等待 EOF，防止事件循环
            # 关闭后遗留暂停读取的 transport。StreamReader 没有 close()。
            drains = [asyncio.create_task(self._drain_stdout(pipe))
                      for pipe in (proc.stdout, proc.stderr) if pipe is not None]
            try:
                if proc.returncode is None:
                    try:
                        if os.name == "posix":
                            # 只终止本 worker 新建的进程组，避免包装脚本的子进程占着管道。
                            os.killpg(proc.pid, signal.SIGTERM)
                        else:
                            proc.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        try:
                            if os.name == "posix":
                                os.killpg(proc.pid, signal.SIGKILL)
                            else:
                                proc.kill()
                        except ProcessLookupError:
                            pass
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                await asyncio.wait_for(asyncio.gather(*drains), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            finally:
                for task in drains:
                    task.cancel()
                await asyncio.gather(*drains, return_exceptions=True)
        self._eof = True
        if self._owns_cwd:
            shutil.rmtree(self._cwd, ignore_errors=True)


def worker_from_plan(argv: list[str], plan, *, file_path: str | None = None, cwd: str | None = None) -> AudioWorker:
    return AudioWorker(
        argv,
        output=plan.output,
        prefill_bytes=PREFILL_BYTES,
        queue_blocks=QUEUE_BLOCKS,
        block_size=BLOCK_SIZE,
        first_frame_timeout=12.0,
        file_path=file_path,
        cwd=cwd,
    )


def worker_error_to_fault(err: WorkerError) -> VideoFault:
    reason = err.reason
    if reason == FIRST_FRAME_TIMEOUT:
        return VideoFault(FIRST_FRAME_TIMEOUT)
    if reason in (NO_OUTPUT, ENCODE_FAILED):
        return VideoFault(reason)
    return VideoFault(ENCODE_FAILED)
