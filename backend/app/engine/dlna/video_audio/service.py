"""视频音频服务: 探测缓存、编码并发预算、令牌与租约生命周期。"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import secrets
import shutil
import tempfile
import time
from bisect import bisect_left
from dataclasses import replace

from .classify import sniff_body_kind, is_iso_bmff
from .gateway import SourceGateway
from .models import (
    SourceVersion,
    AttemptKey,
    Classification,
    ILLEGAL_SEEK_TARGET,
    NO_OUTPUT,
    PROBE_FAILED,
    PROBE_LIMIT,
    PlaybackPlan,
    ProbeResult,
    SERVER_BUSY,
    SEEK_UNSUPPORTED,
    SourceSpec,
    UPSTREAM_ERROR,
    UPSTREAM_NOT_MEDIA,
    UNSUPPORTED_INPUT,
    MANIFEST_UNSUPPORTED,
    VideoFault,
    PROTECTED_CONTENT,
)
from .probe import (
    MAX_JSON_BYTES,
    parse_probe_json,
    resolve_duration,
    run_ffprobe,
    select_track,
)
from .profiles import (
    build_ffmpeg_argv,
    build_plan,
    dependencies_ready,
    detect_dependencies,
    is_output_supported,
    to_input_time,
)
from .worker import AudioWorker, WorkerError, worker_error_to_fault

log = logging.getLogger("miair")

PROBE_BUDGET_S = 6.0
PROBE_MAX_BYTES = 8 * 1024 * 1024
PROBE_MAX_REQUESTS = 16
FIRST_FRAME_BUDGET_S = 12.0
# 完整 WAV 必须等到 FFmpeg 写完文件头并退出，不能使用实时流首帧期限。
WAV_COMPLETION_BUDGET_S = 120.0
ENCODE_QUEUE_MAX = 2
ENCODE_QUEUE_WAIT_S = 2.0
STREAM_WALL_LIMIT_S = 4 * 3600
STREAM_MAX_SOURCE_BYTES = 8 * 1024 * 1024 * 1024
STREAM_MAX_REQUESTS = 4096
MAX_COMPLETE_FILE_BYTES = 64 * 1024 * 1024


def _minimal_fault(exc: VideoFault) -> VideoFault:
    return exc


class StreamLease:
    """一个已准备/发布的活动流。可变的运行时句柄。"""

    def __init__(
        self,
        service: "VideoAudioService",
        key: AttemptKey,
        plan: PlaybackPlan,
        worker: AudioWorker,
        ticket_id: str,
        source: SourceSpec,
        *,
        file_path: str | None = None,
        workdir: str | None = None,
        approved_bytes: int | None = None,
    ):
        self.service = service
        self.key = key
        self.plan = plan
        self.worker = worker
        self.ticket_id = ticket_id
        self.source = source
        self.file_path = file_path
        self.file_size = approved_bytes
        self.workdir = workdir
        self.created_at = time.monotonic()
        self.closed = False
        self.token: str | None = None
        self.filename = "stream" + plan.ext
        self.speaker_url: str | None = None
        self.command_accepted: bool | None = None
        self.first_body_written = False
        self.first_body_at: float | None = None
        self.http_finished = False
        self.http_ok = False
        self.worker_eof = False
        self.worker_ok = False
        self.bytes_written = 0
        self.reader_claimed = False
        self.file_readers = 0
        self._file_ranges: list[tuple[int, int]] = []
        self._slot_acquired = True
        self.on_first_body = None
        self.on_eof = None
        self.on_http_finished = None
        self.on_reader_closed = None
        self._cleanup_done = False

    def claim_reader(self) -> bool:
        if self.closed:
            return False
        if self.plan.delivery == "complete_file":
            if self.file_readers >= 4:
                return False
            self.file_readers += 1
            return True
        # 实时流没有可回放的字节缓存。第二次 GET 不能从旧游标接着读。
        if self.reader_claimed or self.http_finished:
            return False
        self.reader_claimed = True
        return True

    def release_reader(self) -> None:
        if self.plan.delivery == "complete_file":
            self.file_readers = max(0, self.file_readers - 1)
            if not self.closed and not self.file_readers and self._file_ranges == [(0, self.file_size)]:
                self.note_http_finished(True)
        else:
            self.reader_claimed = False

    def note_file_range(self, start: int, stop: int) -> None:
        """合并成功写完的半开区间 [start, stop)，重复下载不能填补空洞。"""
        if self.closed or self.http_finished:
            return
        ranges = self._file_ranges
        left = bisect_left(ranges, (start, stop))
        if left and ranges[left - 1][1] >= start:
            left -= 1
        right = left
        while right < len(ranges) and ranges[right][0] <= stop:
            start = min(start, ranges[right][0])
            stop = max(stop, ranges[right][1])
            right += 1
        ranges[left:right] = [(start, stop)]

    def note_body_written(self, count: int) -> None:
        if count <= 0:
            return
        self.bytes_written += count
        if not self.first_body_written:
            self.first_body_written = True
            self.first_body_at = time.monotonic()
            cb = self.on_first_body
            if cb is not None:
                try:
                    cb(self)
                except Exception:  # noqa: BLE001
                    log.warning("视频音频首次写入回调异常")

    def note_http_finished(self, ok: bool) -> None:
        if self.http_finished:
            return
        self.http_finished = True
        self.http_ok = bool(ok)
        cb = self.on_http_finished
        if cb is not None:
            try:
                cb(self)
            except Exception:  # noqa: BLE001
                log.warning("视频音频 HTTP 结束回调异常")

    def note_worker_eof(self, ok: bool) -> None:
        if self.worker_eof:
            return
        self.worker_eof = True
        self.worker_ok = bool(ok)
        cb = self.on_eof
        if cb is not None:
            try:
                cb(self, ok)
            except Exception:  # noqa: BLE001
                log.warning("视频音频 worker 结束回调异常")

    async def blocks(self):
        """产出选定音频字节 (含首批预热数据)。"""
        if self.plan.delivery == "complete_file":
            if not self.file_path:
                raise VideoFault(NO_OUTPUT)
            pos = 0
            size = self.file_size or os.path.getsize(self.file_path)
            with open(self.file_path, "rb") as fp:
                while pos < size:
                    if self.closed:
                        return
                    chunk = fp.read(65536)
                    if not chunk:
                        break
                    pos += len(chunk)
                    yield chunk
            return
        while True:
            if self.closed:
                return
            try:
                block = await self.worker.read_block(timeout=10.0)
            except WorkerError as err:
                raise worker_error_to_fault(err) from None
            if block is None:
                return
            yield block


class VideoAudioService:
    """每个 DeviceServer 一份的视频音频服务。"""

    def __init__(
        self,
        config,
        hostname: str,
        dlna_port: int,
        *,
        transport=None,
        ffprobe_bin: str | None = None,
        ffmpeg_bin: str | None = None,
    ):
        self.config = config
        self.hostname = hostname
        self.dlna_port = dlna_port
        self._transport = transport
        self._gateway: SourceGateway | None = None
        self._ffprobe_bin = ffprobe_bin
        self._ffmpeg_bin = ffmpeg_bin
        self._tokens: dict[str, StreamLease] = {}
        self._leases: set[StreamLease] = set()
        self._cleanup_tasks: set[asyncio.Task] = set()
        self._watch_tasks: set[asyncio.Task] = set()
        self._probe_sem = asyncio.Semaphore(2)
        self._encode_sem = asyncio.Semaphore(self.max_sessions)
        self._encode_waiting = 0
        self._active_streams = 0
        self._closed = False
        self._last_fault: dict[str, VideoFault] = {}

    # ---- 能力与配置 ----

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.config, "dlna_video_audio_enabled", False)) and dependencies_ready()

    @property
    def advertise(self) -> bool:
        return self.enabled and bool(getattr(self.config, "dlna_video_advertise", False))

    @property
    def dependencies_ready(self) -> bool:
        return dependencies_ready()

    @property
    def max_sessions(self) -> int:
        try:
            value = int(getattr(self.config, "dlna_video_max_sessions", 1))
        except (TypeError, ValueError):
            value = 1
        return max(1, min(4, value))

    def _ffprobe_binary(self) -> str | None:
        return self._ffprobe_bin or detect_dependencies().get("ffprobe")

    def _ffmpeg_binary(self) -> str | None:
        return self._ffmpeg_bin or detect_dependencies().get("ffmpeg")

    def classify(self, uri: str, metadata: str = "") -> Classification:
        from .classify import classify_uri

        return classify_uri(uri, metadata)

    # ---- 网关 ----

    def _get_gateway(self) -> SourceGateway:
        if self._gateway is None:
            self._gateway = SourceGateway(config=self.config, transport=self._transport)
        return self._gateway

    # ---- 探测 ----

    async def inspect(
        self,
        source: SourceSpec,
        key: AttemptKey | None = None,
        *,
        declared_duration: float | None = None,
        timeout: float = PROBE_BUDGET_S,
        max_bytes: int = PROBE_MAX_BYTES,
        max_requests: int = PROBE_MAX_REQUESTS,
    ) -> ProbeResult:
        if self._closed:
            raise VideoFault(SERVER_BUSY)
        gateway = self._get_gateway()
        deadline = time.monotonic() + timeout
        try:
            async with self._probe_sem:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VideoFault(PROBE_LIMIT)
                try:
                    peek = await asyncio.wait_for(
                        gateway.peek(
                            source,
                            deadline=deadline,
                            max_bytes=min(64 * 1024, max_bytes),
                        ),
                        timeout=max(0.1, remaining),
                    )
                except asyncio.TimeoutError:
                    raise VideoFault(PROBE_LIMIT) from None
                except VideoFault:
                    raise
                except Exception:  # noqa: BLE001
                    raise VideoFault(UPSTREAM_ERROR) from None

                kind = sniff_body_kind(peek.data)
                if kind == "html" or kind == "json":
                    raise VideoFault(UPSTREAM_NOT_MEDIA)
                if kind == "manifest":
                    raise VideoFault(MANIFEST_UNSUPPORTED)
                if kind == "empty":
                    raise VideoFault(UNSUPPORTED_INPUT)

                format_name = ""
                if kind == "mp4" or is_iso_bmff(peek.data):
                    format_name = "mov"
                elif kind in ("mp3", "aac", "wav"):
                    format_name = kind
                elif kind == "audio":
                    format_name = "flac" if peek.data.startswith(b"fLaC") else "ogg"
                else:
                    raise VideoFault(UNSUPPORTED_INPUT)

                version = SourceVersion(
                    etag=peek.etag,
                    total=peek.total,
                    last_modified=peek.last_modified,
                )
                range_ok = False
                if peek.status == 206:
                    cr = (peek.content_range or "").strip().lower()
                    range_ok = cr.startswith("bytes ") and cr.split(" ", 1)[1].split("-", 1)[0] == "0"

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VideoFault(PROBE_LIMIT)
                ticket_url = await gateway.issue_ticket(
                    source,
                    key,
                    deadline=deadline + 1.0,
                    max_bytes=max_bytes,
                    max_requests=max_requests,
                    ttl=timeout + 3.0,
                    expected=version,
                )
                ticket_id = gateway.ticket_id_from_url(ticket_url)
                try:
                    ffprobe_bin = self._ffprobe_binary()
                    if not ffprobe_bin:
                        raise VideoFault("DEPENDENCY_MISSING")
                    raw = await run_ffprobe(
                        ffprobe_bin,
                        ticket_url,
                        timeout=remaining,
                        max_json_bytes=MAX_JSON_BYTES,
                        format_name=format_name,
                    )
                except WorkerError:
                    raise VideoFault(PROBE_FAILED) from None
                finally:
                    gateway.close_ticket(ticket_id, "probe_done")

                probe = parse_probe_json(raw, declared_duration=declared_duration)
                if probe.protected:
                    raise VideoFault(PROTECTED_CONTENT)
                # 探测结果随当前媒体释放，避免为每次 SetURI 永久保留一份状态。
                probe = replace(probe, source_version=version, range_supported=range_ok,
                                input_format=format_name)
                log.info(
                    "event=va.probed audio_count=%d index=%s codec=%s seekable=%d",
                    probe.audio_count,
                    probe.audio_tracks()[0].index if probe.audio_tracks() else "-",
                    probe.audio_tracks()[0].codec if probe.audio_tracks() else "-",
                    1 if (range_ok and probe.duration_s) else 0,
                )
                return probe
        except VideoFault:
            raise
        except Exception:  # noqa: BLE001
            raise VideoFault(PROBE_FAILED) from None

    # ---- 计划与准备 ----

    def select_and_plan(
        self,
        source: SourceSpec,
        probe: ProbeResult,
        key: AttemptKey,
        offset_s: float = 0.0,
    ) -> PlaybackPlan:
        language = str(getattr(self.config, "dlna_video_language", "") or "")
        mode = str(getattr(self.config, "dlna_video_audio_mode", "mp3") or "mp3").lower()
        track = select_track(probe, language, explicit_index=None)
        duration = resolve_duration(probe, track, probe.declared_duration_s)
        range_ok = probe.range_supported
        # 时间轴换算缺失起点时无法可靠精确 Seek
        can_map = (
            probe.format_start_s is not None
            if track.start_s is not None
            else True
        )
        seekable = bool(range_ok and duration and duration > 0 and can_map)
        try:
            offset = float(offset_s)
        except (TypeError, ValueError):
            raise VideoFault(ILLEGAL_SEEK_TARGET) from None
        if not math.isfinite(offset) or offset < 0:
            raise VideoFault(ILLEGAL_SEEK_TARGET)
        if offset > 0:
            if not seekable:
                raise VideoFault(SEEK_UNSUPPORTED)
            if duration is not None and offset >= duration:
                raise VideoFault(ILLEGAL_SEEK_TARGET)
        plan = build_plan(
            source,
            probe,
            track,
            mode=mode,
            offset_s=offset,
            seekable=seekable,
            duration_s=duration,
        )
        if not is_output_supported(plan.output):
            raise VideoFault("DEPENDENCY_MISSING")
        return plan

    async def _acquire_encode_slot(self) -> None:
        if self._encode_waiting >= ENCODE_QUEUE_MAX:
            raise VideoFault(SERVER_BUSY)
        self._encode_waiting += 1
        deadline = time.monotonic() + ENCODE_QUEUE_WAIT_S
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VideoFault(SERVER_BUSY)
                try:
                    await asyncio.wait_for(self._encode_sem.acquire(), timeout=remaining)
                    return
                except asyncio.TimeoutError:
                    raise VideoFault(SERVER_BUSY) from None
        finally:
            self._encode_waiting = max(0, self._encode_waiting - 1)

    def _release_encode_slot(self) -> None:
        try:
            self._encode_sem.release()
        except ValueError:
            pass

    async def prepare(
        self,
        key: AttemptKey,
        source: SourceSpec,
        probe: ProbeResult,
        offset_s: float = 0.0,
        *,
        on_first_body=None,
        on_eof=None,
        on_http_finished=None,
        on_reader_closed=None,
    ) -> StreamLease:
        if self._closed or not self.enabled:
            raise VideoFault(SERVER_BUSY)
        if self._active_streams >= self.max_sessions:
            raise VideoFault(SERVER_BUSY)
        plan = self.select_and_plan(source, probe, key, offset_s)
        gateway = self._get_gateway()
        ffmpeg_bin = self._ffmpeg_binary()
        if not ffmpeg_bin:
            raise VideoFault("DEPENDENCY_MISSING")

        await self._acquire_encode_slot()
        got_slot = True
        ticket_id = ""
        worker: AudioWorker | None = None
        workdir: str | None = None
        try:
            now = time.monotonic()
            wall_deadline = now + STREAM_WALL_LIMIT_S
            ticket_url = await gateway.issue_ticket(
                source,
                key,
                deadline=wall_deadline,
                max_bytes=STREAM_MAX_SOURCE_BYTES,
                max_requests=STREAM_MAX_REQUESTS,
                ttl=None,
                expected=probe.source_version,
            )
            ticket_id = gateway.ticket_id_from_url(ticket_url)
            input_offset = None
            if plan.offset_s > 0:
                input_offset = to_input_time(probe, plan.track, plan.offset_s)
            file_path = None
            if plan.output == "wav_file":
                workdir = tempfile.mkdtemp(prefix="va-wav-")
                file_path = os.path.join(workdir, "output.wav")
            try:
                argv = build_ffmpeg_argv(
                    ffmpeg_bin,
                    ticket_url,
                    plan,
                    input_offset=input_offset,
                    out_path=file_path,
                )
            except ValueError as exc:
                raise VideoFault(ILLEGAL_SEEK_TARGET) from None
            worker = AudioWorker(
                argv,
                output=plan.output,
                file_path=file_path,
                cwd=workdir,
            )
            await worker.start()
            try:
                timeout = WAV_COMPLETION_BUDGET_S if plan.output == "wav_file" else FIRST_FRAME_BUDGET_S
                await worker.wait_ready(timeout=timeout)
            except WorkerError as err:
                raise worker_error_to_fault(err) from None
            if plan.output == "wav_file":
                size = os.path.getsize(file_path) if file_path and os.path.exists(file_path) else 0
                if size <= 44 or size > MAX_COMPLETE_FILE_BYTES:
                    raise VideoFault(NO_OUTPUT)
            lease = StreamLease(
                self,
                key,
                plan,
                worker,
                ticket_id,
                source,
                file_path=file_path,
                workdir=workdir,
                approved_bytes=worker.output_bytes if plan.output == "wav_file" else None,
            )
            lease._slot_acquired = got_slot
            lease.on_first_body = on_first_body
            lease.on_eof = on_eof
            lease.on_http_finished = on_http_finished
            lease.on_reader_closed = on_reader_closed
            self._leases.add(lease)
            self._active_streams += 1
            got_slot = False  # 所有权移交给 lease
            worker = None
            ticket_id = ""
            workdir = None
            self._spawn(self._watch_worker(lease))
            return lease
        except VideoFault:
            raise
        except Exception:  # noqa: BLE001
            raise VideoFault("ENCODE_FAILED") from None
        finally:
            if got_slot:
                # Stop 会清空渲染器的启动任务句柄，服务仍需等待整个回收过程。
                closing = asyncio.create_task(
                    self._cleanup_preparation(worker, gateway, ticket_id, workdir)
                )
                self.track_cleanup(closing)
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    await asyncio.shield(closing)
                    raise

    async def _cleanup_preparation(self, worker, gateway, ticket_id, workdir) -> None:
        try:
            if worker is not None:
                await worker.aclose()
        finally:
            self._release_encode_slot()
            if ticket_id:
                gateway.close_ticket(ticket_id, "prepare_failed")
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)

    async def _watch_worker(self, lease: StreamLease) -> None:
        try:
            await lease.worker._done.wait()
        except asyncio.CancelledError:
            return
        if lease.closed:
            return
        ok = lease.worker.verify_successful_eof()
        lease.note_worker_eof(ok)

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._watch_tasks.add(task)
        task.add_done_callback(self._watch_tasks.discard)
        return task

    def track_cleanup(self, task: asyncio.Task) -> None:
        """保留已取消的启动任务及其清理任务，直到进程退出、资源释放。"""
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    # ---- 令牌发布与撤销 ----

    def publish(self, lease: StreamLease) -> str:
        if self._closed or lease.closed or lease.token is not None:
            raise VideoFault(SERVER_BUSY)
        token = secrets.token_urlsafe(24)
        lease.token = token
        lease.filename = "stream" + lease.plan.ext
        self._tokens[token] = lease
        lease.speaker_url = (
            f"http://{self.hostname}:{self.dlna_port}"
            f"/media/video-audio/{token}/{lease.filename}"
        )
        return lease.speaker_url

    def lookup_token(self, token: str, filename: str) -> StreamLease | None:
        if not token or len(token) > 128:
            return None
        lease = self._tokens.get(token)
        if lease is None or lease.closed:
            return None
        if lease.filename != filename:
            return None
        return lease

    def token_count(self) -> int:
        return len(self._tokens)

    def active_lease_count(self) -> int:
        return len(self._leases)

    def active_stream_count(self) -> int:
        return self._active_streams

    def revoke_lease(self, lease: StreamLease | None, reason: str = "revoked") -> None:
        if lease is None or lease.closed:
            return
        lease.closed = True
        if lease.token and self._tokens.get(lease.token) is lease:
            self._tokens.pop(lease.token, None)
        if lease in self._leases:
            self._leases.discard(lease)
            self._active_streams = max(0, self._active_streams - 1)
        self.track_cleanup(self._spawn(self._cleanup_lease(lease, reason)))

    async def _cleanup_lease(self, lease: StreamLease, reason: str) -> None:
        if lease._cleanup_done:
            return
        lease._cleanup_done = True
        try:
            if lease.token and self._tokens.get(lease.token) is lease:
                self._tokens.pop(lease.token, None)
            gateway = self._gateway
            if gateway is not None and lease.ticket_id:
                gateway.close_ticket(lease.ticket_id, "revoked")
            try:
                await lease.worker.aclose()
            except Exception:  # noqa: BLE001
                pass
            if lease.workdir:
                shutil.rmtree(lease.workdir, ignore_errors=True)
            log.info(
                "event=va.closed dev=%s rev=%s gen=%s reason=%s",
                lease.key.udn[:12],
                lease.key.media_revision,
                lease.key.generation,
                reason,
            )
        finally:
            if lease._slot_acquired:
                lease._slot_acquired = False
                self._release_encode_slot()

    def revoke_udn(self, udn: str, reason: str = "revoked") -> None:
        for lease in [l for l in self._leases if l.key.udn == udn]:
            self.revoke_lease(lease, reason)

    async def close_renderer(self, udn: str) -> None:
        for lease in [l for l in self._leases if l.key.udn == udn]:
            self.revoke_lease(lease, "renderer_closed")
        await self.wait_idle()

    async def wait_idle(self) -> None:
        while True:
            pending = [t for t in self._cleanup_tasks if not t.done()]
            if pending:
                await asyncio.gather(*(asyncio.shield(t) for t in pending), return_exceptions=True)
            if not self._cleanup_tasks or all(t.done() for t in self._cleanup_tasks):
                break

    async def shutdown(self) -> None:
        self._closed = True
        for lease in list(self._leases):
            self.revoke_lease(lease, "shutdown")
        for token, lease in list(self._tokens.items()):
            if lease.closed:
                self._tokens.pop(token, None)
        await self.wait_idle()
        for task in list(self._watch_tasks):
            if not task.done():
                task.cancel()
        if self._watch_tasks:
            await asyncio.gather(*self._watch_tasks, return_exceptions=True)
        self._watch_tasks.clear()
        if self._gateway is not None:
            await self._gateway.shutdown()
            self._gateway = None
        self._tokens.clear()
        self._leases.clear()
