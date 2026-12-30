"""DLNA 渲染器状态机"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from typing import Callable

from app.engine.const import (
    TRANSPORT_STATE_NO_MEDIA,
    TRANSPORT_STATE_PAUSED,
    TRANSPORT_STATE_PLAYING,
    TRANSPORT_STATE_STOPPED,
    TRANSPORT_STATE_TRANSITIONING,
    TRANSPORT_STATUS_ERROR,
    TRANSPORT_STATUS_OK,
    PLAY_MODE_NORMAL,
    PLAY_MODE_REPEAT_ONE,
)
from app.engine.speaker import SpeakerController
from app.engine.dlna.cover import resolve_default_cover_url
from app.engine.dlna.xmlsafe import safe_fromstring
from app.engine.dlna.video_audio.classify import classify_uri, safe_uri_summary
from app.engine.dlna.video_audio.models import (
    AttemptKey,
    ILLEGAL_SEEK_TARGET,
    PULL_TIMEOUT,
    SEEK_UNSUPPORTED,
    TRANSITION_UNAVAILABLE,
    MediaClock,
    SourceSpec,
    VideoFault,
)

log = logging.getLogger("miair")

# 元数据与嗅探均无法确定曲长时, 连续播放超过该秒数即模拟自然播完
# (防止位置计时无上限累加、控制端时间跑飞)
_UNKNOWN_DURATION_PLAY_LIMIT = 7200.0

# 视频自然结束仲裁: 轮询间隔、末尾容差、无时长时的排空上限、设备空闲确认次数
_VA_DRAIN_POLL_S = 0.2
_VA_END_GRACE_S = 0.35
_VA_DRAIN_TIMEOUT_S = 30.0
_VA_FILE_GRACE_S = 10.0
_VA_IDLE_CONFIRM_POLLS = 2


class DLNARenderer:
    """每个音箱对应一个 DLNA 渲染器实例，管理传输状态"""

    def __init__(self, udn: str, friendly_name: str, speaker: SpeakerController, default_volume: int = 50, config=None):
        self.udn = udn
        self.friendly_name = friendly_name
        self.speaker = speaker
        self.config = config
        # 保存did以便快速访问
        self.did = speaker.did
        self._lock = asyncio.Lock()
        self._va_device_lock = asyncio.Lock()

        # 传输状态
        self.transport_state = TRANSPORT_STATE_NO_MEDIA
        self.transport_status = TRANSPORT_STATUS_OK
        self.current_uri = ""
        self.current_uri_metadata = ""
        self.play_speed = "1"
        # 当前可执行的播放模式。此渲染器没有完整播放列表，因此只支持
        # NORMAL 与 REPEAT_ONE，避免对控制端谎报 REPEAT_ALL/SHUFFLE。
        self.play_mode = PLAY_MODE_NORMAL

        # 音量/静音
        self.volume = default_volume
        self.mute = False
        self._pre_mute_volume = default_volume

        # 事件管理器 (由 DeviceServer 注入)
        self.event_manager = None
        # 代理 URL 生成函数 (由 DeviceServer 注入)
        self.proxy_url_func = None
        # Seek 代理 URL 生成函数 (由 DeviceServer 注入)
        self.seek_url_func = None
        # 时长嗅探函数 (由 DeviceServer 注入, 元数据缺失 duration 时兜底)
        self.probe_duration_func = None
        # 预缓冲函数 (由 DeviceServer 注入，SetAVTransportURI 时提前下载)
        self.pre_buffer_func = None
        # 代理中止回调 (由 DeviceServer 注入，替代双向引用)
        self.abort_proxy_func: Callable[[str], None] | None = None
        # 代理恢复回调 (由 DeviceServer 注入，暂停后恢复代理访问)
        self.resume_proxy_func: Callable[[str], None] | None = None

        # 位置追踪 (基于定时器的近似值)
        self._play_start_time: float = 0.0
        self._accumulated_time: float = 0.0
        self._track_duration: float = 0.0

        # 当前曲目元数据 (触屏歌词匹配用)：None 表示未搜索，"" 表示搜过未命中
        self._track_title: str = ""
        self._track_artist: str = ""
        self._track_audio_id: str | None = None

        # Next URI
        self.next_uri: str = ""
        self.next_uri_metadata: str = ""
        
        # 播放状态检查任务
        self._play_check_task: asyncio.Task | None = None
        # 时长嗅探任务 (元数据缺失 duration 时启动, 切歌/重置时取消)
        self._duration_probe_task: asyncio.Task | None = None
        # play() 后的宽限期，在此时间之前轮询不覆盖 PLAYING 状态
        self._play_grace_until: float = 0.0
        # 用户主动暂停/停止标志：True 表示用户手动暂停/停止，不应自动续播
        self._user_stopped: bool = False
        # 最后一次接收 DLNA 控制命令的时间（用于检测控制端断开）
        self._last_control_time: float = 0.0
        # 检测 "音箱已停而渲染器被强制保持PAUSED" 的起始时间
        # 当此模式持续超过阈值时，判定控制端已断开并重置为空闲
        self._stuck_paused_since: float = 0.0
        # 标记是否已应用过默认音量（避免切歌时重复重置）
        self._volume_initialized: bool = False

        # ---- 视频投放音频提取 (video_audio) ----
        # 由 DeviceServer 注入 VideoAudioService; 未注入时功能视为关闭
        self.video_service = None
        self._media_kind = "empty"  # empty | audio | video
        self._va_source = None
        self._va_class = None
        self._va_declared_duration = None
        self._va_probe = None
        self._va_probe_error: VideoFault | None = None
        self._va_probe_ready = asyncio.Event()
        self._va_probe_task: asyncio.Task | None = None
        self._va_probe_revision = 0
        self._va_media_revision = 0
        self._va_generation = 0
        self._va_phase = "EMPTY"
        self._va_lease = None
        self._va_start_task: asyncio.Task | None = None
        self._va_pull_timer: asyncio.Task | None = None
        self._va_drain_task: asyncio.Task | None = None
        self._va_clock = MediaClock()
        self._va_duration = 0.0
        self._va_seekable = False
        self._va_error_reason: str | None = None
        self._va_next_source = None
        self._va_next_class = None
        self._va_next_revision = 0
        self._va_seek_pending = False
        self._va_device_active = False

    # 视频格式扩展名列表
    VIDEO_EXTENSIONS = {'.mp4', '.mov', '.avi', '.mkv', '.flv', '.wmv', '.m4v', '.3gp', '.ts', '.mts', '.m2ts'}
    
    def _is_video_uri(self, uri: str) -> bool:
        """检查URI是否为视频文件"""
        uri_lower = uri.lower()
        # 检查常见的视频扩展名
        for ext in self.VIDEO_EXTENSIONS:
            if uri_lower.endswith(ext) or f"{ext}?" in uri_lower or f"{ext}&" in uri_lower:
                return True
        # 检查URL中的content-type提示
        if 'video/' in uri_lower:
            return True
        return False

    def _needs_transcode(self) -> bool:
        """检查当前音箱是否需要转码（不支持无损格式的硬件）"""
        if not self.speaker:
            return False
        speaker_cfg = getattr(self.speaker, 'speaker', None)
        if not speaker_cfg:
            return False
        return getattr(speaker_cfg, 'hardware', '') in (
            getattr(speaker_cfg, '_NON_LOSSLESS_HARDWARE', set())
        )
    
    # ---- 视频投放音频提取 ----

    @property
    def _va_enabled(self) -> bool:
        svc = self.video_service
        return bool(svc is not None and getattr(svc, "enabled", False))

    def is_video_media(self) -> bool:
        return self._media_kind == "video"

    def video_audio_status(self) -> dict:
        """供 Web 接口暴露的脱敏视频状态摘要。"""
        return {
            "active": self._media_kind == "video",
            "phase": self._va_phase,
            "format": (
                self._va_lease.plan.ext.lstrip(".") if self._va_lease is not None else ""
            ),
            "reason": self._va_error_reason or "",
        }

    def _va_cancel_task(self, attr: str) -> None:
        task = getattr(self, attr, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            if attr == "_va_start_task" and self.video_service is not None:
                # 取消要等事件循环再次调度才生效，关闭服务可能先于 prepare 的 finally。
                self.video_service.track_cleanup(task)
        setattr(self, attr, None)

    def _va_drop_lease(self, reason: str) -> None:
        self._va_cancel_task("_va_drain_task")
        lease = self._va_lease
        self._va_lease = None
        if lease is not None and self.video_service is not None:
            self.video_service.revoke_lease(lease, reason)

    def _va_reset_media(self, reason: str = "reset") -> None:
        """清空视频业务状态并撤销其资源 (不改变 current_uri 以外的旧音频字段)。"""
        self._va_generation += 1
        self._va_cancel_task("_va_start_task")
        self._va_cancel_task("_va_pull_timer")
        self._va_cancel_task("_va_probe_task")
        self._va_drop_lease(reason)
        self._va_source = None
        self._va_class = None
        self._va_declared_duration = None
        self._va_probe = None
        self._va_probe_error = None
        self._va_probe_ready = asyncio.Event()
        self._va_probe_revision = self._va_media_revision
        self._va_phase = "EMPTY"
        self._va_clock.reset(0)
        self._va_duration = 0.0
        self._va_seekable = False
        self._va_error_reason = None
        self._va_seek_pending = False
        self._va_device_active = False
        if self._media_kind == "video":
            self._media_kind = "empty"

    async def before_speaker_play(self, url: str) -> None:
        """AirPlay、Spotify 或 Web 接管时撤销视频流，不向新会话发 Stop。"""
        if self._media_kind != "video":
            return
        lease = self._va_lease
        if lease is not None and url == lease.speaker_url:
            return
        await self.reset_to_idle()

    async def close_video_session(self) -> None:
        """注销前使所有进行中的启动、探测和延迟切歌失效。"""
        if getattr(self.speaker, "before_play_url", None) == self.before_speaker_play:
            self.speaker.before_play_url = None
        tasks = [self._va_probe_task, self._va_start_task, self._va_pull_timer,
                 self._va_drain_task]
        if self._media_kind == "video":
            self._va_clear_media("detach")
            self.current_uri = self.current_uri_metadata = ""
            self.transport_state = TRANSPORT_STATE_NO_MEDIA
            self.transport_status = TRANSPORT_STATUS_OK
            self._track_duration = self._accumulated_time = self._play_start_time = 0.0
        else:
            self._va_generation += 1
        self.video_service = None
        await asyncio.gather(*(t for t in tasks if t and t is not asyncio.current_task()),
                             return_exceptions=True)

    async def _va_device_stop(self, *, pause: bool = False) -> bool:
        gen = self._va_generation
        async with self._va_device_lock:
            if not self.speaker or gen != self._va_generation:
                return False
            try:
                command = self.speaker.pause if pause else self.speaker.stop
                return bool(await asyncio.wait_for(command(), timeout=8.0))
            except Exception:  # noqa: BLE001
                log.warning("event=va.control_failed dev=%s gen=%d", self.udn[:8], gen)
                return False

    def _va_clear_media(self, reason: str) -> None:
        self._va_reset_media(reason)
        self._va_cancel_task("_duration_probe_task")
        self._va_cancel_task("_play_check_task")
        self.next_uri = self.next_uri_metadata = ""
        self._media_kind = "empty"
        self._va_next_source = None
        self._va_next_class = None
        self._va_next_revision += 1

    def _va_is_current(self, gen: int) -> bool:
        return (
            self._media_kind == "video"
            and self._va_generation == gen
            and self._va_source is not None
        )

    def _va_classify(self, uri: str, metadata: str):
        svc = self.video_service
        if svc is not None:
            try:
                return svc.classify(uri, metadata)
            except Exception:  # noqa: BLE001
                pass
        return classify_uri(uri, metadata)

    def _va_start_probe_locked(self) -> None:
        if (
            self._va_probe is not None
            or self._va_probe_error is not None
            or self._va_probe_task is not None
            or self._va_source is None
        ):
            return
        self._va_probe_ready = asyncio.Event()
        self._va_probe_revision = self._va_media_revision
        self._va_probe_task = asyncio.get_running_loop().create_task(
            self._va_run_probe(
                self._va_probe_revision,
                self._va_source,
                self._va_declared_duration,
            )
        )

    def _va_log(self, template: str, *args) -> None:
        try:
            log.info(
                template,
                self.udn[:8],
                self._va_media_revision,
                self._va_generation,
                *args,
            )
        except Exception:  # noqa: BLE001
            pass

    async def set_av_transport_uri(self, uri: str, metadata: str = "") -> bool:
        """设置媒体 URI (DLNA SetAVTransportURI)"""
        uri = uri or ""
        if not uri.strip():
            was_active = self._media_kind == "video" or self.transport_state in (
                TRANSPORT_STATE_PLAYING, TRANSPORT_STATE_PAUSED, TRANSPORT_STATE_TRANSITIONING
            )
            self._va_clear_media("empty_uri")
            async with self._lock:
                self.current_uri = ""
                self.current_uri_metadata = ""
                self._media_kind = "empty"
                self._track_duration = 0.0
                self.transport_state = TRANSPORT_STATE_NO_MEDIA
                self.transport_status = TRANSPORT_STATUS_OK
                self._accumulated_time = 0.0
                self._play_start_time = 0.0
                self._user_stopped = False
            if was_active:
                await self._va_device_stop()
            await self.notify_state_change()
            return True

        cls = self._va_classify(uri, metadata)
        if cls.kind == "manifest" or (
            cls.kind == "invalid" and cls.reason == "INCOMPLETE_SEGMENT"
        ):
            if self._va_enabled:
                raise VideoFault(cls.reason or "UNSUPPORTED_INPUT", stage="set")
            log.warning(f"[{self.friendly_name}] 拒绝视频清单/分段资源: {cls.reason}")
            return False
        if cls.kind == "invalid":
            if self._va_enabled:
                raise VideoFault(cls.reason or "URL_INVALID", stage="set")
            log.warning(f"[{self.friendly_name}] 拒绝非法媒体地址: {cls.reason}")
            return False

        video_like = cls.kind == "video_candidate" or (
            cls.kind == "ambiguous" and self._va_enabled
        )
        if not self._va_enabled:
            if video_like or self._is_video_uri(uri):
                log.warning(
                    f"[{self.friendly_name}] 拒绝视频文件: {safe_uri_summary(uri)}"
                )
                return False
            return await self._legacy_set_uri(uri, metadata)
        if not video_like:
            return await self._legacy_set_uri(uri, metadata)
        await self._va_set_media(uri, metadata, cls)
        return True

    async def _legacy_set_uri(self, uri: str, metadata: str) -> bool:
        was_video = self._media_kind == "video"
        async with self._lock:
            if was_video:
                self._va_reset_media("switch_audio")
            else:
                self._va_generation += 1
            self._media_kind = "audio"
            self.current_uri = uri
            self.current_uri_metadata = self._inject_default_cover(metadata)
            self.transport_state = TRANSPORT_STATE_STOPPED
            self.transport_status = TRANSPORT_STATUS_OK
            # 重置位置
            self._play_start_time = 0.0
            self._accumulated_time = 0.0
            self._track_duration = self._parse_duration_from_metadata(metadata)
            # 解析歌名/歌手供触屏歌词匹配，并重置 audioID 缓存
            self._track_title, self._track_artist = self._parse_track_info(metadata)
            self._track_audio_id = None
            log.info(
                f"[{self.friendly_name}] SetAVTransportURI: {safe_uri_summary(uri)}"
            )

        # 取消上一曲可能仍在进行的时长嗅探
        if self._duration_probe_task:
            self._duration_probe_task.cancel()
            self._duration_probe_task = None

        # 元数据缺失 duration 时, 从预缓冲的音频数据异步嗅探回填 (不阻塞 SOAP 响应)
        if self._track_duration <= 0 and self.probe_duration_func:
            self._duration_probe_task = asyncio.get_running_loop().create_task(
                self._probe_track_duration(uri)
            )
        # 提前开始缓冲音频（在 Play 之前下载，减少等待）
        if self.pre_buffer_func:
            self.pre_buffer_func(uri)
        if was_video:
            await self._va_device_stop()
        await self.notify_state_change()
        return True

    async def _va_set_media(self, uri: str, metadata: str, cls) -> None:
        svc = self.video_service
        if svc is None:
            raise VideoFault("DEPENDENCY_MISSING", stage="set")
        full_metadata = self._inject_default_cover(metadata)
        was_playing = self.transport_state in (TRANSPORT_STATE_PLAYING, TRANSPORT_STATE_TRANSITIONING)
        was_paused = self.transport_state == TRANSPORT_STATE_PAUSED
        old_device_active = self._va_device_active or (self._media_kind == "audio" and was_playing)
        self._va_generation += 1
        gen = self._va_generation
        self._va_cancel_task("_va_start_task")
        self._va_cancel_task("_va_pull_timer")
        self._va_cancel_task("_va_probe_task")
        self._va_drop_lease("replace")
        if self._media_kind == "audio" and self.abort_proxy_func:
            self.abort_proxy_func(self.udn)
        source = SourceSpec.create(uri, hint=cls.hint)
        self._va_media_revision += 1
        revision = self._va_media_revision
        async with self._lock:
            # 若之前播放的是旧音频, 取消其嗅探
            if self._duration_probe_task:
                self._duration_probe_task.cancel()
                self._duration_probe_task = None
            if self._play_check_task:
                self._play_check_task.cancel()
                self._play_check_task = None
            self._media_kind = "video"
            self.current_uri = uri
            self.current_uri_metadata = full_metadata
            self._va_source = source
            self._va_class = cls
            self._va_declared_duration = cls.declared_duration_s
            self._va_probe = None
            self._va_probe_error = None
            self._va_probe_ready = asyncio.Event()
            self._va_probe_revision = revision
            self._va_probe_task = None
            self._va_duration = 0.0
            self._va_seekable = False
            self._va_error_reason = None
            self._va_seek_pending = False
            self._va_clock.reset(0)
            self._va_device_active = False
            self.transport_status = TRANSPORT_STATUS_OK
            self._track_duration = 0.0
            self._track_title, self._track_artist = self._parse_track_info(metadata)
            self._track_audio_id = ""
            self._accumulated_time = 0.0
            self._play_start_time = 0.0
            if was_paused:
                self.transport_state = TRANSPORT_STATE_PAUSED
                self._va_phase = "PAUSED"
            else:
                self.transport_state = TRANSPORT_STATE_STOPPED
                self._va_phase = "LOADED"
            self._va_start_probe_locked()
            self._va_log("event=va.accept dev=%s rev=%d gen=%d kind=%s hint=%s",
                         cls.kind, cls.hint)
        if old_device_active:
            await self._va_device_stop()
        if was_playing and self._va_is_current(gen):
            try:
                await self._va_start_play(0.0)
            except VideoFault:
                pass
        await self.notify_state_change()

    async def _va_run_probe(self, revision: int, source, declared) -> None:
        svc = self.video_service
        try:
            if svc is None:
                raise VideoFault("DEPENDENCY_MISSING")
            probe = await svc.inspect(source, declared_duration=declared)
        except asyncio.CancelledError:
            return
        except VideoFault as fault:
            await self._va_probe_finish(revision, None, fault)
            return
        except Exception:  # noqa: BLE001
            await self._va_probe_finish(revision, None, VideoFault("PROBE_FAILED"))
            return
        await self._va_probe_finish(revision, probe, None)

    async def _va_probe_finish(self, revision: int, probe, fault) -> None:
        async with self._lock:
            if revision != self._va_probe_revision or self._media_kind != "video":
                return
            self._va_probe_task = None
            if fault is not None:
                self._va_probe_error = fault
                self._va_error_reason = fault.reason
                self._va_probe_ready.set()
                log.warning(
                    "event=va.probe_failed dev=%s rev=%d gen=%d reason=%s",
                    self.udn[:8], revision, self._va_generation, fault.reason,
                )
            else:
                self._va_probe = probe
                plan_error = None
                plan = None
                svc = self.video_service
                if svc is not None:
                    try:
                        key = AttemptKey(self.udn, revision, self._va_generation)
                        plan = svc.select_and_plan(self._va_source, probe, key, 0.0)
                    except VideoFault as err:
                        plan_error = err
                if plan_error is not None:
                    self._va_probe_error = plan_error
                    self._va_error_reason = plan_error.reason
                else:
                    self._va_probe_error = None
                    self._va_error_reason = None
                    self._va_duration = float(plan.duration_s or 0.0) if plan else 0.0
                    self._va_seekable = bool(plan.seekable) if plan else False
                    self._track_duration = self._va_duration
                    audio = probe.audio_tracks()
                    log.info(
                        "event=va.probed dev=%s rev=%d gen=%d audio_count=%d index=%s codec=%s seekable=%d",
                        self.udn[:8], revision, self._va_generation, probe.audio_count,
                        audio[0].index if audio else "-",
                        audio[0].codec if audio else "-",
                        1 if self._va_seekable else 0,
                    )
                self._va_probe_ready.set()
        await self.notify_state_change()

    async def _va_start_play(self, offset: float) -> None:
        offset = float(offset or 0.0)
        if not math.isfinite(offset) or offset < 0:
            raise VideoFault(ILLEGAL_SEEK_TARGET)
        async with self._lock:
            if self._media_kind != "video" or self._va_source is None:
                raise VideoFault(TRANSITION_UNAVAILABLE)
            if self._va_probe_error is not None:
                err = self._va_probe_error
                raise VideoFault(err.reason, stage="play")
            if offset > 0:
                if self._va_duration and offset >= self._va_duration:
                    raise VideoFault(ILLEGAL_SEEK_TARGET)
                if self._va_probe_ready.is_set() and not self._va_seekable:
                    raise VideoFault(SEEK_UNSUPPORTED)
            self._va_start_probe_locked()
            self._va_generation += 1
            gen = self._va_generation
            self._va_cancel_task("_va_start_task")
            self._va_cancel_task("_va_pull_timer")
            self._va_drop_lease("restart")
            self._va_seek_pending = False
            self._va_error_reason = None
            self.transport_status = TRANSPORT_STATUS_OK
            self.transport_state = TRANSPORT_STATE_TRANSITIONING
            self._va_phase = "PREPARING"
            # 目标位置在首包写入且下发成功后提交。重建失败时保留最后有效位置。
            self._accumulated_time = self._va_clock.freeze()
            self._play_start_time = 0.0
            self._user_stopped = False
            self._stuck_paused_since = 0.0
            key = AttemptKey(self.udn, self._va_media_revision, gen)
            source = self._va_source
            self._va_start_task = asyncio.get_running_loop().create_task(
                self._va_play_flow(key, source, offset, gen)
            )
        await self.notify_state_change()

    async def _va_play_flow(self, key, source, offset: float, gen: int) -> None:
        svc = self.video_service
        lease = None
        try:
            await self._va_probe_ready.wait()
            async with self._lock:
                if not self._va_is_current(gen):
                    return
                probe = self._va_probe
                err = self._va_probe_error
            if probe is None:
                reason = err.reason if err is not None else "PROBE_FAILED"
                raise VideoFault(reason, stage="play")
            if svc is None:
                raise VideoFault("DEPENDENCY_MISSING")
            lease = await svc.prepare(
                key, source, probe, offset,
                on_first_body=self._va_on_first_body,
                on_eof=self._va_on_worker_eof,
                on_http_finished=self._va_on_http_finished,
                on_reader_closed=self._va_on_reader_closed,
            )
            async with self._lock:
                if not self._va_is_current(gen) or lease.closed:
                    svc.revoke_lease(lease, "stale")
                    return
                url = svc.publish(lease)
                self._va_lease = lease
                self._va_phase = "WAIT_PULL"
                log.info(
                    "event=va.ready dev=%s rev=%d gen=%d out=%s",
                    self.udn[:8], key.media_revision, gen, lease.plan.output,
                )
            accepted = False
            async with self._va_device_lock:
                if not self._va_is_current(gen) or self._va_lease is not lease:
                    return
                self._va_arm_pull_timer(gen, lease)
                self._va_device_active = True
                if self.speaker:
                    try:
                        accepted = bool(await asyncio.wait_for(
                            self.speaker.play_url(url, None), timeout=8.0
                        ))
                    except Exception:  # noqa: BLE001
                        accepted = False
            log.info(
                "event=va.dispatch dev=%s rev=%d gen=%d accepted=%d",
                self.udn[:8], key.media_revision, gen, 1 if accepted else 0,
            )
            committed = False
            async with self._lock:
                if not self._va_is_current(gen) or self._va_lease is not lease:
                    return
                lease.command_accepted = accepted
                if accepted:
                    committed = self._va_try_commit_locked(lease)
            if committed:
                await self.notify_state_change()
                await self._va_check_finish(lease)
            if not accepted:
                await self._va_fail(gen, VideoFault(TRANSITION_UNAVAILABLE))
        except asyncio.CancelledError:
            if lease is not None and svc is not None and self._va_lease is not lease:
                svc.revoke_lease(lease, "cancelled")
            raise
        except VideoFault as fault:
            if lease is not None and svc is not None and self._va_lease is not lease:
                svc.revoke_lease(lease, "failed")
            await self._va_fail(gen, fault)
        except Exception:  # noqa: BLE001
            if lease is not None and svc is not None and self._va_lease is not lease:
                svc.revoke_lease(lease, "failed")
            await self._va_fail(gen, VideoFault("ENCODE_FAILED"))

        finally:
            if self._va_start_task is asyncio.current_task():
                self._va_start_task = None

    def _va_try_commit_locked(self, lease) -> bool:
        if lease.closed or self._va_lease is not lease:
            return False
        if not self._va_is_current(lease.key.generation):
            return False
        if not (lease.first_body_written and lease.command_accepted):
            return False
        if self._va_phase in ("STREAMING", "DRAINING"):
            return False
        self._va_phase = "STREAMING"
        self.transport_state = TRANSPORT_STATE_PLAYING
        self.transport_status = TRANSPORT_STATUS_OK
        anchor = lease.first_body_at or time.monotonic()
        self._va_clock.commit(lease.plan.offset_s, now=anchor)
        if lease.plan.delivery == "complete_file" and not lease.http_finished:
            self._va_arm_pull_timer(lease.key.generation, lease, complete_file=True)
        self._accumulated_time = lease.plan.offset_s
        self._play_start_time = time.time()
        elapsed_ms = int(max(0.0, anchor - lease.created_at) * 1000)
        log.info(
            "event=va.first_body dev=%s rev=%d gen=%d elapsed_ms=%d",
            self.udn[:8], lease.key.media_revision, lease.key.generation, elapsed_ms,
        )
        return True

    def _va_arm_pull_timer(self, gen: int, lease, *, complete_file: bool = False) -> None:
        self._va_cancel_task("_va_pull_timer")
        timeout = 8.0
        if complete_file:
            # 首个 Range 可能只探测文件头。按剩余时长设定一次期限，重读不能续期。
            remaining = self._va_duration - lease.plan.offset_s
            if self._va_duration <= 0:
                remaining = _VA_DRAIN_TIMEOUT_S
            timeout = min(max(0.0, remaining), _UNKNOWN_DURATION_PLAY_LIMIT) + _VA_FILE_GRACE_S

        async def _timer():
            try:
                await asyncio.sleep(timeout)
            except asyncio.CancelledError:
                return
            async with self._lock:
                if not self._va_is_current(gen) or self._va_lease is not lease:
                    return
                received = lease.http_finished if complete_file else lease.first_body_written
                if received:
                    return
            await self._va_fail(gen, VideoFault(PULL_TIMEOUT))

        self._va_pull_timer = asyncio.get_running_loop().create_task(_timer())

    def _va_on_first_body(self, lease) -> None:
        try:
            asyncio.get_running_loop().create_task(self._va_after_first_body(lease))
        except RuntimeError:
            pass

    async def _va_after_first_body(self, lease) -> None:
        committed = False
        async with self._lock:
            if self._va_try_commit_locked(lease):
                committed = True
            if self._va_lease is lease and self._va_is_current(lease.key.generation):
                log.info(
                    "event=va.pull dev=%s rev=%d gen=%d method=GET status=200 range_kind=from_zero bytes=%d",
                    self.udn[:8], lease.key.media_revision, lease.key.generation,
                    lease.bytes_written,
                )
        if committed:
            await self.notify_state_change()
            await self._va_check_finish(lease)

    def _va_on_worker_eof(self, lease, ok: bool) -> None:
        try:
            asyncio.get_running_loop().create_task(self._va_check_finish(lease))
        except RuntimeError:
            pass

    def _va_on_http_finished(self, lease) -> None:
        try:
            asyncio.get_running_loop().create_task(self._va_after_http(lease))
        except RuntimeError:
            pass

    async def _va_after_http(self, lease) -> None:
        phase_draining = False
        failed = False
        async with self._lock:
            if lease.closed or self._va_lease is not lease:
                return
            if not self._va_is_current(lease.key.generation):
                return
            if lease.http_ok:
                if lease.file_readers:
                    return
                if self._va_phase == "STREAMING":
                    self._va_phase = "DRAINING"
                    phase_draining = True
            elif lease.first_body_written:
                failed = True
        if failed:
            await self._va_fail(lease.key.generation, VideoFault("ENCODE_FAILED"))
            return
        if phase_draining:
            log.info(
                "event=va.http_finished dev=%s rev=%d gen=%d ok=1",
                self.udn[:8], lease.key.media_revision, lease.key.generation,
            )
        await self._va_check_finish(lease)

    def _va_on_reader_closed(self, lease) -> None:
        try:
            asyncio.get_running_loop().create_task(self._va_after_reader_closed(lease))
        except RuntimeError:
            pass

    async def _va_after_reader_closed(self, lease) -> None:
        async with self._lock:
            if lease.closed or self._va_lease is not lease:
                return
            if not self._va_is_current(lease.key.generation):
                return
            if lease.http_finished and not lease.http_ok and lease.first_body_written:
                failed = True
            else:
                failed = False
        if failed:
            await self._va_fail(lease.key.generation, VideoFault("ENCODE_FAILED"))
        elif lease.plan.delivery == "complete_file" and lease.http_finished:
            await self._va_check_finish(lease)

    async def _va_check_finish(self, lease) -> None:
        failed = False
        async with self._lock:
            if lease.closed or self._va_lease is not lease:
                return
            if not self._va_is_current(lease.key.generation):
                return
            if not (lease.http_finished and lease.worker_eof):
                return
            if not (lease.http_ok and lease.worker_ok):
                failed = True
            elif lease.file_readers or not lease.command_accepted or self._va_phase == "WAIT_PULL":
                return
            else:
                if self._va_phase == "STREAMING":
                    self._va_phase = "DRAINING"
                if self._va_drain_task is None or self._va_drain_task.done():
                    gen = lease.key.generation
                    self._va_drain_task = asyncio.get_running_loop().create_task(
                        self._va_drain_wait(lease, gen)
                    )
        if failed:
            await self._va_fail(lease.key.generation, VideoFault("ENCODE_FAILED"))

    async def _va_drain_wait(self, lease, gen: int) -> None:
        """HTTP 与编码器都已正常收尾后, 等到位置接近结尾或设备确认消费结束。"""
        loop = asyncio.get_running_loop()
        started = loop.time()
        dur = self._va_duration
        remaining = max(0.0, (dur or 0.0) - self._va_clock.position(duration=dur or None))
        timeout = (remaining + 3.0) if dur > 0 else _VA_DRAIN_TIMEOUT_S
        idle_polls = 0
        end_since: float | None = None
        try:
            while True:
                await asyncio.sleep(_VA_DRAIN_POLL_S)
                if lease.closed or self._va_lease is not lease:
                    return
                if not self._va_is_current(gen):
                    return
                if lease.file_readers:
                    idle_polls = 0
                    if loop.time() - started > timeout:
                        await self._va_fail(gen, VideoFault(PULL_TIMEOUT))
                        return
                    continue
                pos = self._va_clock.position(duration=dur or None)
                status = None
                if self.speaker:
                    try:
                        info = await asyncio.wait_for(self.speaker.get_status(), timeout=2.0)
                        status = info.get("status") if isinstance(info, dict) else None
                    except Exception:  # noqa: BLE001
                        status = None
                if lease.file_readers:
                    continue
                if status == 0:
                    idle_polls += 1
                    if idle_polls >= _VA_IDLE_CONFIRM_POLLS:
                        break
                else:
                    idle_polls = 0
                if dur > 0 and pos >= dur:
                    if end_since is None:
                        end_since = loop.time()
                    elif loop.time() - end_since >= _VA_END_GRACE_S:
                        break
                else:
                    end_since = None
                if loop.time() - started > timeout:
                    break
        except asyncio.CancelledError:
            return
        await self._va_finish_natural(lease, gen)

    async def _va_finish_natural(self, lease, gen: int) -> None:
        advance = False
        async with self._lock:
            if lease.closed or self._va_lease is not lease:
                return
            if not self._va_is_current(gen):
                return
            if not (lease.http_finished and lease.worker_eof and lease.http_ok and lease.worker_ok):
                return
            if lease.file_readers:
                # 查询设备状态期间可能又有 Range 到达，等最后一个 reader 退出后重试。
                return
            self._va_generation += 1
            self._va_cancel_task("_va_pull_timer")
            self._va_drop_lease("finished")
            self._va_device_active = False
            dur = self._va_duration
            pos = self._va_clock.freeze()
            if dur and dur > 0:
                pos = dur
            self._va_clock.set_frozen(pos)
            self._accumulated_time = pos
            self._play_start_time = 0.0
            self.transport_state = TRANSPORT_STATE_STOPPED
            self.transport_status = TRANSPORT_STATUS_OK
            self._va_phase = "STOPPED"
            self._user_stopped = True
            finished_gen = self._va_generation
            next_revision = self._va_next_revision
            advance = (
                bool(self.next_uri)
                or self._va_next_source is not None
                or self.play_mode == PLAY_MODE_REPEAT_ONE
            )
            log.info(
                "event=va.finished dev=%s rev=%d gen=%d pos=%.1f",
                self.udn[:8], self._va_media_revision, self._va_generation, pos,
            )
        await self.notify_state_change()
        if (advance and self._va_is_current(finished_gen)
                and self._va_next_revision == next_revision):
            await self.next_track(automatic=True)

    async def _va_fail(self, gen: int, fault: VideoFault) -> None:
        async with self._lock:
            if not self._va_is_current(gen):
                return
            self._va_generation += 1
            self._va_cancel_task("_va_start_task")
            self._va_cancel_task("_va_pull_timer")
            self._va_drop_lease("failed")
            self._va_device_active = False
            self._va_error_reason = fault.reason
            self._va_phase = "FAILED"
            self._va_clock.set_frozen(self._va_clock.position(duration=self._va_duration or None))
            self._accumulated_time = self._va_clock.committed
            self._play_start_time = 0.0
            self.transport_state = TRANSPORT_STATE_STOPPED
            self.transport_status = TRANSPORT_STATUS_ERROR
            self._user_stopped = True
            log.warning(
                "event=va.failed dev=%s rev=%d gen=%d reason=%s",
                self.udn[:8], self._va_media_revision, gen, fault.reason,
            )
        await self.notify_state_change()

    async def _va_play(self) -> bool:
        async with self._lock:
            if self._media_kind != "video" or self._va_source is None:
                raise VideoFault(TRANSITION_UNAVAILABLE)
            if not self.speaker:
                return False
            if self._va_probe_error is not None:
                err = self._va_probe_error
                raise VideoFault(err.reason, stage="play")
            if self._va_phase == "PREPARING" and self._va_start_task is not None:
                if not self._va_start_task.done():
                    return True
            if self._va_phase in ("WAIT_PULL", "STREAMING", "DRAINING") and (
                self.transport_state in (TRANSPORT_STATE_TRANSITIONING, TRANSPORT_STATE_PLAYING)
            ):
                return True
            if self.transport_state == TRANSPORT_STATE_PAUSED:
                offset = self._va_clock.committed
            elif self._va_seek_pending:
                offset = self._va_clock.committed
            else:
                offset = 0.0
            self._va_error_reason = None
            self._va_start_probe_locked()
        await self._va_start_play(offset)
        return True

    async def _va_pause(self) -> bool:
        async with self._lock:
            if self.transport_state == TRANSPORT_STATE_PAUSED and self._va_phase == "PAUSED":
                if not self._va_device_active:
                    return True
            elif self._va_phase not in ("PREPARING", "WAIT_PULL", "STREAMING", "DRAINING"):
                raise VideoFault(TRANSITION_UNAVAILABLE)
            if self._va_probe is not None and not self._va_seekable:
                raise VideoFault(TRANSITION_UNAVAILABLE)
            # 先撤销旧流，避免设备在回复 Pause 前断开 GET 被判为播放失败。
            pos = self._va_clock.position(duration=self._va_duration or None)
            self._va_clock.set_frozen(pos)
            self._va_generation += 1
            gen = self._va_generation
            self._va_cancel_task("_va_start_task")
            self._va_cancel_task("_va_pull_timer")
            self._va_drop_lease("pause")
            self._va_phase = "PAUSED"
            self.transport_state = TRANSPORT_STATE_PAUSED
            self.transport_status = TRANSPORT_STATUS_OK
            self._user_stopped = True
            self._stuck_paused_since = time.time()
            self._accumulated_time = pos
            self._play_start_time = 0.0
        success = await self._va_finish_control(gen, pause=True)
        if success:
            log.info(f"[{self.friendly_name}] 视频播放已暂停, 位置={pos:.1f}s")
        return success

    async def _va_stop(self) -> bool:
        async with self._lock:
            self._user_stopped = True
            self._va_generation += 1
            gen = self._va_generation
            self._va_cancel_task("_va_start_task")
            self._va_cancel_task("_va_pull_timer")
            self._va_cancel_task("_va_probe_task")
            self._va_drop_lease("user_stop")
            if self._va_probe is None and self._va_probe_error is None:
                self._va_probe_ready = asyncio.Event()
            self._va_phase = "STOPPED"
            self._va_error_reason = None
            self._va_seek_pending = False
            self.transport_state = TRANSPORT_STATE_STOPPED
            self.transport_status = TRANSPORT_STATUS_OK
            self._va_clock.reset(0)
            self._accumulated_time = 0.0
            self._play_start_time = 0.0
            self._stuck_paused_since = 0.0
        success = await self._va_finish_control(gen)
        log.info(
            "event=va.closed dev=%s rev=%d gen=%d reason=user_stop",
            self.udn[:8], self._va_media_revision, gen,
        )
        return success

    async def _va_finish_control(self, gen: int, *, pause: bool = False) -> bool:
        # 仅装载视频时设备可能还在播放 Web 下发的音频，显式 Stop 始终下发。
        success = (pause and not self._va_device_active) or await self._va_device_stop(pause=pause)
        async with self._lock:
            if not self._va_is_current(gen):
                return False
            if success:
                self._va_device_active = False
                self.transport_status = TRANSPORT_STATUS_OK
                self._va_error_reason = None
            else:
                self.transport_status = TRANSPORT_STATUS_ERROR
                self._va_error_reason = TRANSITION_UNAVAILABLE
        await self.notify_state_change()
        return success

    async def _va_seek(self, unit: str, target: str) -> bool:
        if unit != "REL_TIME":
            raise VideoFault(SEEK_UNSUPPORTED)
        seconds = self._parse_time(target)
        if not math.isfinite(seconds) or seconds < 0:
            raise VideoFault(ILLEGAL_SEEK_TARGET)
        rebuild = False
        end_now = False
        notify_only = False
        need_stop = False
        async with self._lock:
            if self._va_source is None:
                raise VideoFault(TRANSITION_UNAVAILABLE)
            if self._va_probe_error is not None:
                err = self._va_probe_error
                raise VideoFault(err.reason, stage="play")
            duration = self._va_duration or 0.0
            if duration > 0 and seconds > duration:
                raise VideoFault(ILLEGAL_SEEK_TARGET)
            if self._va_probe is None and not self._va_probe_ready.is_set():
                raise VideoFault(SEEK_UNSUPPORTED)
            if seconds > 0 and not self._va_seekable:
                raise VideoFault(SEEK_UNSUPPORTED)
            if duration > 0 and seconds == duration:
                self._va_generation += 1
                self._va_cancel_task("_va_start_task")
                self._va_cancel_task("_va_pull_timer")
                self._va_drop_lease("seek_end")
                self._va_clock.set_frozen(seconds)
                self._accumulated_time = seconds
                self._play_start_time = 0.0
                self._va_phase = "STOPPED"
                self._va_seek_pending = False
                self.transport_state = TRANSPORT_STATE_STOPPED
                self.transport_status = TRANSPORT_STATUS_OK
                self._user_stopped = True
                need_stop = self._va_device_active
                self._va_device_active = False
                end_now = True
            elif self.transport_state in (
                TRANSPORT_STATE_PAUSED,
                TRANSPORT_STATE_STOPPED,
                TRANSPORT_STATE_NO_MEDIA,
            ):
                self._va_clock.set_frozen(seconds)
                self._accumulated_time = seconds
                self._play_start_time = 0.0
                self._va_seek_pending = True
                notify_only = True
            else:
                if seconds > 0 and not self._va_seekable:
                    raise VideoFault(SEEK_UNSUPPORTED)
                rebuild = True
        if end_now:
            if need_stop:
                await self._va_device_stop()
            await self.notify_state_change()
            return True
        if rebuild:
            await self._va_start_play(seconds)
            return True
        if notify_only:
            await self.notify_state_change()
        return True

    async def _va_next(self) -> None:
        if self.next_uri:
            self._va_generation += 1
            gen, revision = self._va_generation, self._va_next_revision
            self._va_cancel_task("_va_start_task")
            self._va_cancel_task("_va_pull_timer")
            self._va_cancel_task("_va_probe_task")
            self._va_cancel_task("_play_check_task")
            self._va_drop_lease("next")
            if self._media_kind == "audio" and self.abort_proxy_func:
                self.abort_proxy_func(self.udn)
            self._va_device_active = False
            self._user_stopped = True
            self.transport_state = TRANSPORT_STATE_STOPPED
            self._play_start_time = 0.0
            if self._media_kind == "video":
                self._accumulated_time = self._va_clock.freeze()
                self._va_phase = "STOPPED"
            if self.speaker:
                await self._va_device_stop()
                if gen != self._va_generation:
                    return
                await asyncio.sleep(1.0)
            if gen != self._va_generation:
                return
            if revision != self._va_next_revision:
                await self.notify_state_change()
                return
            uri = self.next_uri
            metadata = self.next_uri_metadata
            next_class = self._va_next_class
            self.next_uri = ""
            self.next_uri_metadata = ""
            self._va_next_source = None
            self._va_next_class = None
            self._va_next_revision += 1
            if next_class is not None or self._va_classify(uri, metadata).kind in (
                "video_candidate",
                "ambiguous",
            ):
                cls = next_class or self._va_classify(uri, metadata)
                if self._media_kind == "video":
                    self._va_reset_media("next")
                await self._va_promote_video(uri, metadata, cls)
                return
            # 下一项为旧音频路径
            self._va_reset_media("next_audio")
            self._media_kind = "audio"
            async with self._lock:
                self.current_uri = uri
                self.current_uri_metadata = metadata
                self.transport_status = TRANSPORT_STATUS_OK
                self._accumulated_time = 0.0
                self._play_start_time = 0.0
                self.transport_state = TRANSPORT_STATE_STOPPED
                self._track_duration = self._parse_duration_from_metadata(metadata)
                self._track_title, self._track_artist = self._parse_track_info(metadata)
                self._track_audio_id = None
            if self._duration_probe_task:
                self._duration_probe_task.cancel()
                self._duration_probe_task = None
            if self._track_duration <= 0 and self.probe_duration_func:
                self._duration_probe_task = asyncio.get_running_loop().create_task(
                    self._probe_track_duration(uri)
                )
            await self.play()
            return
        # 无下一项: 自然结束只通知一次
        was_dev_active = self._va_device_active
        self._va_generation += 1
        self._va_cancel_task("_va_start_task")
        self._va_cancel_task("_va_pull_timer")
        self._va_drop_lease("eof")
        self._va_device_active = False
        gen = self._va_generation
        if self.speaker and (self._media_kind == "video" or was_dev_active):
            await self._va_device_stop()
            await asyncio.sleep(0.5)
            if gen != self._va_generation:
                return
        async with self._lock:
            if self._media_kind == "video":
                dur = self._va_duration
                pos = self._va_clock.freeze()
                if dur and dur > 0:
                    pos = dur
                self._va_clock.set_frozen(pos)
                self._accumulated_time = pos
                self._va_phase = "STOPPED"
            elif self._track_duration > 0:
                self._accumulated_time = self._track_duration
            self._play_start_time = 0.0
            self.transport_state = TRANSPORT_STATE_STOPPED
            self.transport_status = TRANSPORT_STATUS_OK
            self._user_stopped = True
            if self._play_check_task:
                self._play_check_task.cancel()
                self._play_check_task = None
        await self.notify_state_change()

    async def _va_promote_video(self, uri: str, metadata: str, cls) -> None:
        svc = self.video_service
        if svc is None:
            raise VideoFault("DEPENDENCY_MISSING")
        source = SourceSpec.create(uri, hint=cls.hint)
        self._va_media_revision += 1
        revision = self._va_media_revision
        self._va_generation += 1
        async with self._lock:
            self._media_kind = "video"
            self.current_uri = uri
            self.current_uri_metadata = self._inject_default_cover(metadata)
            self._va_source = source
            self._va_class = cls
            self._va_declared_duration = cls.declared_duration_s
            self._va_probe = None
            self._va_probe_error = None
            self._va_probe_ready = asyncio.Event()
            self._va_probe_revision = revision
            self._va_probe_task = None
            self._va_duration = 0.0
            self._va_seekable = False
            self._va_error_reason = None
            self._va_seek_pending = False
            self._va_clock.reset(0)
            self._track_duration = 0.0
            self._track_title, self._track_artist = self._parse_track_info(metadata)
            self._track_audio_id = ""
            self._accumulated_time = 0.0
            self._play_start_time = 0.0
            self.transport_status = TRANSPORT_STATUS_OK
            self._va_phase = "LOADED"
            self._va_start_probe_locked()
        await self._va_start_play(0.0)

    async def _probe_track_duration(self, uri: str):
        """从缓冲音频数据嗅探曲长并回填 _track_duration (元数据缺失时)"""
        try:
            duration = await self.probe_duration_func(uri)
            if duration <= 0:
                return
            async with self._lock:
                # URI 已切换或已有有效时长 (如新元数据携带) 时丢弃过期结果
                if self.current_uri != uri or self._track_duration > 0:
                    return
                self._track_duration = duration
            log.info(
                f"[{self.friendly_name}] 元数据缺失时长, 已从音频数据嗅探回填: "
                f"{duration:.1f}s"
            )
            await self.notify_state_change()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"[{self.friendly_name}] 曲长嗅探失败: {e}")

    @staticmethod
    def _parse_track_info(metadata: str) -> tuple[str, str]:
        """从 DIDL-Lite 元数据解析歌名/歌手 (触屏歌词匹配用)"""
        if not metadata:
            return "", ""
        try:
            root = safe_fromstring(metadata)
        except ET.ParseError:
            return "", ""
        didl_ns = "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"
        # 必须用 is None 判断: ElementTree 元素的真值语义是"有无子元素",
        # 空 <item/> 会被判为 False 从而误落到无命名空间分支 (且该写法在
        # 未来 Python 版本会反转行为, 已产生 DeprecationWarning)。
        item = root.find(f".//{{{didl_ns}}}item")
        if item is None:
            item = root.find(".//item")
        if item is None:
            return "", ""
        ns = {
            "dc": "http://purl.org/dc/elements/1.1/",
            "upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
        }
        title = (item.findtext("dc:title", default="", namespaces=ns) or "").strip()
        artist = (item.findtext("upnp:artist", default="", namespaces=ns) or "").strip()
        return title, artist

    async def _resolve_audio_id(self) -> str:
        """解析当前曲目的触屏歌词 audioID (每曲搜一次并缓存；空串回退默认封面)"""
        if not getattr(self.config, "touchscreen_lyrics", False):
            return ""
        if self._track_audio_id is not None:
            return self._track_audio_id
        if not self._track_title or not self.speaker:
            return ""
        try:
            self._track_audio_id = await asyncio.wait_for(
                self.speaker.search_audio_id(self._track_title, self._track_artist),
                timeout=5.0,
            )
        except Exception as e:
            log.warning(f"[{self.friendly_name}] 触屏歌词搜索失败: {e}")
            self._track_audio_id = ""
        if self._track_audio_id:
            log.info(
                f"[{self.friendly_name}] 触屏歌词命中: "
                f"{self._track_title}-{self._track_artist} audioID={self._track_audio_id}"
            )
        return self._track_audio_id

    def _inject_default_cover(self, metadata: str) -> str:
        """若投送元数据缺少 albumArtURI，注入通用默认封面地址。

        仅在元数据为空、或其中确实没有 upnp:albumArtURI 时兜底，
        尊重控制端传来的真实封面。返回处理后的元数据。
        """
        if not metadata or "albumArtURI" not in metadata:
            cover_url = resolve_default_cover_url(
                self.config, self.config.hostname, self.config.dlna_port
            )
            log.info(f"[{self.friendly_name}] 元数据缺少封面，注入默认封面: {cover_url}")
            return self._build_didl_with_cover(metadata, cover_url)
        return metadata

    @staticmethod
    def _build_didl_with_cover(metadata: str, cover_url: str) -> str:
        """在接收到的 DIDL 中注入默认 albumArtURI；若无有效 DIDL 则构造最小可用 DIDL。"""
        try:
            root = safe_fromstring(metadata)
        except ET.ParseError:
            root = None

        if root is not None:
            # 命名空间映射，确保注入的 albumArtURI 被正确识别
            ns = {
                "upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
                "didl": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
            }
            item = root.find(".//didl:item", ns)
            if item is None:
                item = root.find(".//item")  # 无命名空间时退化为本地名查找
            if item is not None:
                ET.register_namespace("upnp", ns["upnp"])
                art = ET.SubElement(item, "{%s}albumArtURI" % ns["upnp"])
                art.text = cover_url
                return ET.tostring(root, encoding="unicode")

        # 无有效 DIDL：构造最小可用 DIDL-Lite（含默认封面），保证触屏有图
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<item id="0" parentID="-1" restricted="0">'
            f'<upnp:albumArtURI>{cover_url}</upnp:albumArtURI>'
            "</item></DIDL-Lite>"
        )

    async def _check_play_status(self):
        """定期检查播放状态，当歌曲接近结束时主动触发下一曲"""
        near_end_count = 0  # 连续检测到接近结尾的次数
        while True:
            await asyncio.sleep(1)
            async with self._lock:
                if self.transport_state != TRANSPORT_STATE_PLAYING:
                    break
                
                # 计算当前播放位置
                current_position = self._get_elapsed_time()
                
                # 如果有曲长信息，且接近结束（剩余1秒以内）
                # 需要连续2次检测确认，避免位置计算偏差导致误触发
                if self._track_duration > 0 and (self._track_duration - current_position) < 1.0:
                    near_end_count += 1
                    if near_end_count >= 2:
                        log.info(f"[{self.friendly_name}] 歌曲即将结束，剩余 {self._track_duration - current_position:.1f} 秒")
                        # 主动触发下一曲
                        asyncio.get_running_loop().create_task(
                            self.next_track(automatic=True)
                        )
                        break
                elif self._track_duration <= 0 and current_position >= _UNKNOWN_DURATION_PLAY_LIMIT:
                    # 曲长未知 (元数据缺失且嗅探失败) 且已连续播放超过上限:
                    # 模拟自然播完, 防止位置计时无上限累加导致控制端时间跑飞
                    log.warning(
                        f"[{self.friendly_name}] 曲长未知且已连续播放 "
                        f"{current_position:.0f}s (超过 {_UNKNOWN_DURATION_PLAY_LIMIT:.0f}s 上限), "
                        "模拟自然播完以重置计时"
                    )
                    asyncio.get_running_loop().create_task(
                        self.next_track(automatic=True)
                    )
                    break
                else:
                    near_end_count = 0

    async def play(self) -> bool:
        """开始播放 (DLNA Play)"""
        if self._media_kind == "video":
            return await self._va_play()
        # 恢复代理访问（暂停时会屏蔽，此处解除以便音箱重新拉取音频）
        if self.resume_proxy_func:
            self.resume_proxy_func(self.udn)

        needs_transcode = self._needs_transcode()
        play_url = None
        gen = self._va_generation

        async with self._lock:
            if not self.current_uri:
                log.warning(f"[{self.friendly_name}] Play 但没有设置 URI")
                return False
            if not self.speaker:
                log.error(f"[{self.friendly_name}] 无可用 speaker 控制器")
                return False

            # 取消之前的检查任务
            if self._play_check_task:
                self._play_check_task.cancel()
                self._play_check_task = None

            self.transport_state = TRANSPORT_STATE_TRANSITIONING
            self._user_stopped = False
            self._stuck_paused_since = 0.0
            log.info(f"[{self.friendly_name}] Play: {safe_uri_summary(self.current_uri)}")

            # 计算当前播放位置（用于从暂停位置继续播放）
            resume_position = self._accumulated_time
            if self._play_start_time > 0:
                resume_position += time.time() - self._play_start_time

            # 通过本地代理转发 URL (避免音箱直接拉取远端长 URL 失败)
            play_url = self.current_uri
            if self.proxy_url_func:
                play_url = self.proxy_url_func(self.current_uri, self.udn)
                log.info(f"[{self.friendly_name}] 代理 URL 已生成")

            # 如果有累计播放时间，使用seek功能从该位置继续播放
            if resume_position > 0 and self.seek_url_func:
                log.info(f"[{self.friendly_name}] 从 {self._format_time(resume_position)} 继续播放")
                track_duration = self._track_duration if self._track_duration > 0 else 3600.0
                seek_url = await self.seek_url_func(
                    self.current_uri, resume_position, track_duration, self.udn
                )
                if seek_url:
                    play_url = seek_url
                    log.info(f"[{self.friendly_name}] Seek URL 已生成")

            # 转码模式: 立即标记为 PLAYING 并设置宽限期
            # 让手机端先收到 PLAYING 通知，避免转码期间手机显示暂停
            # WAV 转码很快（1-2秒），8秒宽限期绰绰有余
            if needs_transcode:
                self.transport_state = TRANSPORT_STATE_PLAYING
                self._play_grace_until = time.time() + 8.0
                log.info(f"[{self.friendly_name}] 转码模式: 先返回 PLAYING 状态")

        # 转码模式: 释放锁后立即推送 PLAYING 给手机端
        if needs_transcode:
            await self.notify_state_change()

        # 发送实际播放指令 (先解析触屏歌词 audioID，不在锁内等待曲库搜索)
        audio_id = await self._resolve_audio_id()
        async with self._lock:
            if self._va_generation != gen or self._media_kind == "video":
                return False
            success = await self.speaker.play_url(play_url, audio_id)
            if success:
                self.transport_state = TRANSPORT_STATE_PLAYING
                self._play_start_time = time.time()
                if not needs_transcode:
                    self._play_grace_until = time.time() + 8.0
                log.info(f"[{self.friendly_name}] 播放成功")
                self._play_check_task = asyncio.create_task(self._check_play_status())
                asyncio.create_task(self._apply_default_volume())
            else:
                self.transport_state = TRANSPORT_STATE_STOPPED
                self._play_grace_until = 0.0
                log.error(f"[{self.friendly_name}] 播放失败")
        await self.notify_state_change()
        return success

    async def _apply_default_volume(self):
        """播放开始后应用默认音量（仅首次连接时应用，切歌不重置）"""
        try:
            if getattr(self.config, 'follow_device_volume', False):
                return
            
            # 仅首次播放时应用默认音量，避免切歌时覆盖用户调整的音量
            if self._volume_initialized:
                return
            
            default_vol = getattr(self.config, 'default_volume', 50)
            if default_vol <= 0:
                return
                
            await asyncio.sleep(0.5)
            if self.speaker:
                await self.speaker.set_volume(default_vol)
                self.volume = default_vol
                self._volume_initialized = True
                log.info(f"[{self.friendly_name}] 已应用默认音量: {default_vol}%")
                await self.notify_state_change()
        except Exception as e:
            log.error(f"[{self.friendly_name}] 应用默认音量失败: {e}")

    async def pause(self) -> bool:
        """暂停播放 (DLNA Pause)"""
        if self._media_kind == "video":
            return await self._va_pause()
        # 中止媒体代理连接，让音箱失去音频源后停止播放
        # 解决部分型号（如 L05C）通过 MiNA API 发送 stop/pause 无效的问题
        if self.abort_proxy_func:
            self.abort_proxy_func(self.udn)

        async with self._lock:
            if not self.speaker:
                self.transport_state = TRANSPORT_STATE_PAUSED
                return True
            success = await self.speaker.pause()
            if success:
                # 累计播放时间
                if self._play_start_time > 0:
                    self._accumulated_time += time.time() - self._play_start_time
                    self._play_start_time = 0.0
                self.transport_state = TRANSPORT_STATE_PAUSED
                self._user_stopped = True
                # 启动 idle 超时计时器，以便控制端断开后可以正常重置
                self._stuck_paused_since = time.time()
                # 取消播放状态检查任务
                if self._play_check_task:
                    self._play_check_task.cancel()
                    self._play_check_task = None
                log.info(f"[{self.friendly_name}] 已暂停")
        await self.notify_state_change()
        return success

    async def stop(self) -> bool:
        """停止播放 (DLNA Stop)"""
        if self._media_kind == "video":
            return await self._va_stop()
        self._va_generation += 1
        # 立即中止所有活跃的媒体代理连接，防止音箱在断开后播放缓存残余
        if self.abort_proxy_func:
            self.abort_proxy_func(self.udn)

        # 停止后解除暂停屏蔽（暂停时会加入屏蔽集合）
        if self.resume_proxy_func:
            self.resume_proxy_func(self.udn)

        async with self._lock:
            if not self.speaker:
                self.transport_state = TRANSPORT_STATE_STOPPED
                return True
            success = await self.speaker.stop()
            if success:
                self.transport_state = TRANSPORT_STATE_STOPPED
                self._accumulated_time = 0.0
                self._play_start_time = 0.0
                self._user_stopped = True
                # 取消播放状态检查任务
                if self._play_check_task:
                    self._play_check_task.cancel()
                    self._play_check_task = None
                log.info(f"[{self.friendly_name}] 已停止")
        await self.notify_state_change()
        return success

    async def reset_to_idle(self):
        """重置为空闲状态（控制端断开连接后调用）"""
        self._va_clear_media("idle")
        async with self._lock:
            if self.transport_state == TRANSPORT_STATE_NO_MEDIA:
                return
            old_state = self.transport_state
            self.transport_state = TRANSPORT_STATE_NO_MEDIA
            self.current_uri = ""
            self.current_uri_metadata = ""
            self.next_uri = ""
            self.next_uri_metadata = ""
            self._accumulated_time = 0.0
            self._play_start_time = 0.0
            self._track_duration = 0.0
            self._user_stopped = False
            self._stuck_paused_since = 0.0
            self._volume_initialized = False
            self._media_kind = "empty"
            self.transport_status = TRANSPORT_STATUS_OK
            if self._play_check_task:
                self._play_check_task.cancel()
                self._play_check_task = None
            if self._duration_probe_task:
                self._duration_probe_task.cancel()
                self._duration_probe_task = None
            log.info(f"[{self.friendly_name}] 控制端断开，重置为空闲 ({old_state})")
        await self.notify_state_change()

    async def seek(self, unit: str, target: str) -> bool:
        """Seek - 生成格式正确的 seeked 音频并重新播放
        
        耗时的 seek_url_func 调用在锁外执行，避免长时间持有锁导致
        轮询任务阻塞和位置计算混乱。
        """
        if self._media_kind == "video":
            return await self._va_seek(unit, target)
        if unit == "REL_TIME":
            seconds = self._parse_time(target)
            generation = self._va_generation
            current_uri = self.current_uri

            def still_current() -> bool:
                return (
                    self._media_kind != "video"
                    and self._va_generation == generation
                    and self.current_uri == current_uri
                )

            # 先在锁外生成 seek URL（耗时操作：等待缓冲+ffmpeg）
            seek_url = None
            duration = 0.0
            if self.seek_url_func and self.speaker and current_uri:
                async with self._lock:
                    if not still_current():
                        return False
                    duration = self._track_duration
                if duration <= 0 and self.probe_duration_func:
                    # 元数据缺失时长: 从缓冲数据嗅探兜底, 避免静默降级软 Seek
                    duration = await self.probe_duration_func(current_uri)
                    async with self._lock:
                        if not still_current():
                            return False
                        if duration > 0 and self._track_duration <= 0:
                            self._track_duration = duration
                    if duration > 0:
                        log.info(
                            f"[{self.friendly_name}] Seek: 元数据缺失时长, "
                            f"已从音频数据嗅探: {duration:.1f}s"
                        )
                if duration > 0:
                    seek_url = await self.seek_url_func(
                        current_uri, seconds, duration, self.udn
                    )

            # 然后在锁内修改状态
            async with self._lock:
                # 过期的音频结果不能在持锁时触发视频接管回调，也不能覆盖新曲目的进度。
                if not still_current():
                    return False
                if seek_url:
                    log.info(
                        f"[{self.friendly_name}] Seek to {target} "
                        f"({seconds:.1f}s/{self._track_duration:.1f}s)"
                    )
                    
                    # 保存当前状态，以便在暂停状态下恢复
                    was_playing = self.transport_state == TRANSPORT_STATE_PLAYING
                    was_paused = self.transport_state == TRANSPORT_STATE_PAUSED
                    
                    self.transport_state = TRANSPORT_STATE_TRANSITIONING
                    
                    # 如果当前正在播放，先停止
                    if was_playing:
                        await self.speaker.stop()
                        if not still_current():
                            return False
                    
                    success = await self.speaker.play_url(seek_url, self._track_audio_id)
                    if not still_current():
                        return False
                    if success:
                        self._accumulated_time = seconds

                        # 如果之前是暂停状态，seek后暂停在当前位置
                        if was_paused:
                            await self.speaker.pause()
                            self._play_start_time = 0.0
                            self.transport_state = TRANSPORT_STATE_PAUSED
                            log.info(f"[{self.friendly_name}] Seek 成功（保持暂停）")
                        else:
                            self._play_start_time = time.time()
                            self.transport_state = TRANSPORT_STATE_PLAYING
                            # 重启播放状态检查: 轮询任务在上面的 TRANSITIONING
                            # 阶段已自行退出, 不重启则 seek 后无法自动切歌
                            if self._play_check_task:
                                self._play_check_task.cancel()
                            self._play_check_task = asyncio.create_task(
                                self._check_play_status()
                            )
                            log.info(f"[{self.friendly_name}] Seek 成功")
                    else:
                        self.transport_state = TRANSPORT_STATE_STOPPED
                        log.error(f"[{self.friendly_name}] Seek 播放失败")
                    # 在锁外发送通知
                    asyncio.get_running_loop().create_task(self.notify_state_change())
                    return success

                # 回退: 软 Seek（仅更新内部位置追踪，音箱播放位置不变）
                self._accumulated_time = seconds
                if self.transport_state == TRANSPORT_STATE_PLAYING:
                    self._play_start_time = time.time()
                log.warning(
                    f"[{self.friendly_name}] Seek to {target} (soft): 无法生成 seek 音频"
                    f"({'元数据与嗅探均未获得曲长' if self._track_duration <= 0 else '缓冲/转码失败'})，"
                    "仅更新控制端位置, 音箱不会跳转"
                )
                return True
        elif unit == "TRACK_NR":
            log.info(f"[{self.friendly_name}] Seek TRACK_NR={target} (ignored)")
            return True
        return False

    async def next_track(self, *, automatic: bool = False):
        """播放下一曲"""
        if automatic and self.play_mode == PLAY_MODE_REPEAT_ONE and self.current_uri:
            if self._media_kind == "video":
                await self._va_start_play(0.0)
                return
            # 到曲尾时重放当前 URI；手动 Next 仍遵循 SetNextAVTransportURI。
            self._accumulated_time = 0.0
            self._play_start_time = 0.0
            log.info(f"[{self.friendly_name}] 单曲循环: 从头重播当前曲目")
            await self.play()
            return

        if self._media_kind == "video" or (
            self.next_uri and self._va_next_source is not None
        ):
            await self._va_next()
            return

        if self.next_uri:
            # 先停止当前播放
            if self.abort_proxy_func:
                self.abort_proxy_func(self.udn)
            if self.speaker:
                await self.speaker.stop()
                log.info(f"[{self.friendly_name}] 已停止当前播放，准备切换到下一曲")
                # 增加延迟到 1.0s，确保音箱完全停止播放并清空硬件缓存
                await asyncio.sleep(1.0)
            
            # 更新播放信息
            self.current_uri = self.next_uri
            self.current_uri_metadata = self.next_uri_metadata
            self.next_uri = ""
            self.next_uri_metadata = ""
            self._accumulated_time = 0.0
            self._track_duration = self._parse_duration_from_metadata(
                self.current_uri_metadata
            )
            # 新歌重新解析元数据并重置 audioID 缓存
            self._track_title, self._track_artist = self._parse_track_info(
                self.current_uri_metadata
            )
            self._track_audio_id = None

            # 新曲元数据缺失时长时同样嗅探回填
            if self._track_duration <= 0 and self.probe_duration_func:
                if self._duration_probe_task:
                    self._duration_probe_task.cancel()
                    self._duration_probe_task = None
                self._duration_probe_task = asyncio.get_running_loop().create_task(
                    self._probe_track_duration(self.current_uri)
                )

            if self.speaker:
                play_url = self.current_uri
                if self.proxy_url_func:
                    play_url = self.proxy_url_func(self.current_uri, self.udn)
                audio_id = await self._resolve_audio_id()
                async with self._lock:
                    self.transport_state = TRANSPORT_STATE_TRANSITIONING
                # abort_proxy_func 会屏蔽该 UDN 的新代理请求。音箱收到播放命令
                # 后可能立即拉流，因此必须在发送命令前解除屏蔽。
                if self.resume_proxy_func:
                    self.resume_proxy_func(self.udn)
                success = await self.speaker.play_url(play_url, audio_id)
                async with self._lock:
                    if success:
                        self.transport_state = TRANSPORT_STATE_PLAYING
                        self._play_start_time = time.time()
                        # 启动播放状态检查任务
                        if self._play_check_task:
                            self._play_check_task.cancel()
                            self._play_check_task = None
                        self._play_check_task = asyncio.create_task(self._check_play_status())
                    else:
                        self.transport_state = TRANSPORT_STATE_STOPPED
        else:
            # 没有预设下一首 — 模拟"自然播完"信号
            # 将位置设到曲末，让控制端判定为自然结束并自动推进播放列表
            # 先停止当前播放，确保不会卡在最后三秒
            if self.speaker:
                await self.speaker.stop()
                log.info(f"[{self.friendly_name}] 已停止当前播放，模拟自然播完")
                # 添加短暂延迟，确保音箱完全停止播放
                await asyncio.sleep(0.5)
            
            async with self._lock:
                if self._track_duration > 0:
                    self._accumulated_time = self._track_duration
                self._play_start_time = 0.0
                self.transport_state = TRANSPORT_STATE_STOPPED
                # 取消播放状态检查任务
                if self._play_check_task:
                    self._play_check_task.cancel()
                    self._play_check_task = None
            log.info(
                f"[{self.friendly_name}] 切歌: 无 next_uri，"
                f"模拟自然播完 (位置={self._format_time(self._accumulated_time)})"
            )
        await self.notify_state_change()

    async def previous_track(self):
        """上一曲 (重新播放当前曲)"""
        if self._media_kind == "video":
            if self.transport_state == TRANSPORT_STATE_PAUSED:
                async with self._lock:
                    self._va_clock.set_frozen(0.0)
                    self._accumulated_time = 0.0
                    self._va_seek_pending = True
                await self.notify_state_change()
                return
            try:
                await self._va_start_play(0.0)
            except VideoFault as err:
                log.warning(f"[{self.friendly_name}] 视频上一曲失败: {err.reason}")
            return
        async with self._lock:
            self._accumulated_time = 0.0
            self._play_start_time = time.time()
        if self.speaker and self.current_uri:
            play_url = self.current_uri
            if self.proxy_url_func:
                play_url = self.proxy_url_func(self.current_uri, self.udn)
            await self.speaker.play_url(play_url, await self._resolve_audio_id())
        await self.notify_state_change()

    async def set_next_av_transport_uri(self, uri: str, metadata: str = "") -> bool:
        """设置下一首的 URI"""
        uri = uri or ""
        if not uri.strip():
            self.next_uri = ""
            self.next_uri_metadata = ""
            self._va_next_source = None
            self._va_next_class = None
            self._va_next_revision += 1
            return True
        cls = self._va_classify(uri, metadata)
        legacy_video = self._is_video_uri(uri)
        if cls.kind == "manifest" or (
            cls.kind == "invalid" and cls.reason == "INCOMPLETE_SEGMENT"
        ):
            if self._va_enabled:
                raise VideoFault(cls.reason or "UNSUPPORTED_INPUT", stage="set")
            log.warning(f"[{self.friendly_name}] 拒绝下一项视频清单/分段资源: {cls.reason}")
            return False
        if cls.kind == "invalid":
            if self._va_enabled:
                raise VideoFault(cls.reason or "URL_INVALID", stage="set")
            log.warning(f"[{self.friendly_name}] 拒绝非法下一项地址: {cls.reason}")
            return False
        video_like = cls.kind == "video_candidate" or (
            cls.kind == "ambiguous" and self._va_enabled
        )
        if not self._va_enabled:
            if video_like or legacy_video:
                log.warning(
                    f"[{self.friendly_name}] 拒绝视频下一项: {safe_uri_summary(uri)}"
                )
                return False
        else:
            if video_like:
                self.next_uri = uri
                self.next_uri_metadata = metadata
                self._va_next_source = SourceSpec.create(uri, hint=cls.hint)
                self._va_next_class = cls
                self._va_next_revision += 1
                log.info(
                    f"[{self.friendly_name}] SetNextAVTransportURI(视频候选): "
                    f"{safe_uri_summary(uri)}"
                )
                return True
        self.next_uri = uri
        self.next_uri_metadata = metadata
        self._va_next_source = None
        self._va_next_class = None
        self._va_next_revision += 1
        if uri and self.pre_buffer_func:
            self.pre_buffer_func(uri)
        log.info(
            f"[{self.friendly_name}] SetNextAVTransportURI: {safe_uri_summary(uri)}"
        )
        return True

    def get_current_transport_actions(self) -> str:
        """根据当前状态返回可用动作列表"""
        if self._media_kind == "video":
            seek = ",Seek" if self._va_seekable else ""
            can_pause = self._va_seekable or (
                self._va_phase == "PREPARING" and self._va_probe is None
            )
            pause = "Pause," if can_pause else ""
            if self.transport_state == TRANSPORT_STATE_PLAYING:
                return f"{pause}Stop{seek},Next"
            if self.transport_state == TRANSPORT_STATE_PAUSED:
                if self._va_device_active:
                    return f"Play,Pause,Stop{seek},Next"
                return f"Play,Stop{seek},Next"
            if self.transport_state == TRANSPORT_STATE_STOPPED:
                if self._va_phase == "STOPPED" and self.transport_status == TRANSPORT_STATUS_ERROR:
                    return f"Play,Stop{seek}"
                return f"Play{seek}"
            if self.transport_state == TRANSPORT_STATE_NO_MEDIA:
                return ""
            return f"{pause}Stop{seek},Next"
        if self.transport_state == TRANSPORT_STATE_PLAYING:
            return "Pause,Stop,Seek,Next"
        elif self.transport_state == TRANSPORT_STATE_PAUSED:
            return "Play,Stop,Seek,Next"
        elif self.transport_state == TRANSPORT_STATE_STOPPED:
            return "Play,Seek"
        elif self.transport_state == TRANSPORT_STATE_NO_MEDIA:
            return ""
        return "Play,Pause,Stop,Seek,Next"

    def get_transport_info(self) -> dict:
        """获取传输信息 (DLNA GetTransportInfo)"""
        return {
            "CurrentTransportState": self.transport_state,
            "CurrentTransportStatus": self.transport_status,
            "CurrentSpeed": self.play_speed,
        }

    def get_position_info(self) -> dict:
        """获取位置信息 (DLNA GetPositionInfo)"""
        rel_time = self._get_elapsed_time()
        duration = self._track_duration

        return {
            "Track": "1" if self.current_uri else "0",
            "TrackDuration": self._format_time(duration),
            "TrackMetaData": self.current_uri_metadata,
            "TrackURI": self.current_uri,
            "RelTime": self._format_time(rel_time),
            "AbsTime": self._format_time(rel_time),
            "RelCount": "0",
            "AbsCount": "0",
        }

    def get_media_info(self) -> dict:
        """获取媒体信息 (DLNA GetMediaInfo)"""
        return {
            "NrTracks": "1" if self.current_uri else "0",
            "MediaDuration": self._format_time(self._track_duration),
            "CurrentURI": self.current_uri,
            "CurrentURIMetaData": self.current_uri_metadata,
            "NextURI": self.next_uri,
            "NextURIMetaData": self.next_uri_metadata,
            "PlayMedium": "NETWORK",
            "RecordMedium": "NOT_IMPLEMENTED",
            "WriteStatus": "NOT_IMPLEMENTED",
        }

    def get_transport_settings(self) -> dict:
        """获取传输设置 (DLNA GetTransportSettings)"""
        return {
            "PlayMode": self.play_mode,
            "RecQualityMode": "NOT_IMPLEMENTED",
        }

    def set_play_mode(self, play_mode: str) -> bool:
        """设置支持的播放模式。当前无完整队列，只支持正常与单曲循环。"""
        normalized = play_mode.strip().upper()
        if normalized not in (PLAY_MODE_NORMAL, PLAY_MODE_REPEAT_ONE):
            return False
        self.play_mode = normalized
        log.info(f"[{self.friendly_name}] 播放模式: {normalized}")
        return True

    async def set_volume(self, volume: int) -> bool:
        """设置音量"""
        volume = max(0, min(100, volume))
        if not self.speaker:
            self.volume = volume
            return True
        success = await self.speaker.set_volume(volume)
        if success:
            self.volume = volume
            if volume > 0:
                self.mute = False
        return success

    async def get_volume(self) -> int:
        """获取音量"""
        if not self.speaker:
            return self.volume
        vol = await self.speaker.get_volume()
        self.volume = vol
        return vol

    async def set_mute(self, mute: bool) -> bool:
        """设置静音"""
        if mute and not self.mute:
            self._pre_mute_volume = self.volume
            if self.speaker:
                success = await self.speaker.set_volume(0)
            else:
                success = True
        elif not mute and self.mute:
            if self.speaker:
                success = await self.speaker.set_volume(self._pre_mute_volume)
            else:
                success = True
        else:
            success = True
        if success:
            self.mute = mute
        return success

    def get_mute(self) -> bool:
        """获取静音状态"""
        return self.mute

    async def notify_state_change(self):
        """发送状态变更事件通知"""
        if not self.event_manager:
            return
        try:
            from app.engine.dlna.eventing import (
                build_last_change_event,
                build_rendering_control_event,
            )

            event_xml = build_last_change_event(
                transport_state=self.transport_state,
                volume=-1,
                transport_status=self.transport_status,
                duration_s=self._track_duration if self._track_duration > 0 else None,
                actions=self.get_current_transport_actions(),
            )
            await self.event_manager.notify_all(event_xml, service="AVTransport")
            rcs_xml = build_rendering_control_event(self.volume)
            await self.event_manager.notify_all(rcs_xml, service="RenderingControl")
        except Exception as e:
            log.error(f"[{self.friendly_name}] 事件通知失败: {e}")

    def _get_elapsed_time(self) -> float:
        """获取当前播放已经过的秒数"""
        if self._media_kind == "video":
            return self._va_clock.position(
                duration=self._track_duration if self._track_duration > 0 else None
            )
        if self.transport_state == TRANSPORT_STATE_PLAYING and self._play_start_time > 0:
            elapsed = self._accumulated_time + (time.time() - self._play_start_time)
        else:
            elapsed = self._accumulated_time
        # 以曲长为上限截断, 防止计时越界 (软 Seek/切歌间隙等场景)
        if self._track_duration > 0 and elapsed > self._track_duration:
            return self._track_duration
        return elapsed

    @staticmethod
    def _format_time(seconds: float) -> str:
        """将秒数转换为 HH:MM:SS 格式"""
        if seconds <= 0:
            return "00:00:00"
        total = int(seconds)
        h = total // 3600
        m = (total % 3600) // 60
        s = total % 60
        return f"{h:02d}:{m:02d}:{s:02d}"

    @staticmethod
    def _parse_time(time_str: str) -> float:
        """解析 HH:MM:SS 格式为秒数"""
        try:
            parts = time_str.split(":")
            if len(parts) == 3:
                h, m, s = parts
                return int(h) * 3600 + int(m) * 60 + float(s)
            elif len(parts) == 2:
                m, s = parts
                return int(m) * 60 + float(s)
        except (ValueError, IndexError):
            pass
        return 0.0

    @staticmethod
    def _parse_duration_from_metadata(metadata: str) -> float:
        """从 DIDL-Lite 元数据中解析 duration"""
        if not metadata:
            return 0.0
        try:
            # 查找 duration 属性: duration="HH:MM:SS" 或 duration="H:MM:SS.xxx"
            match = re.search(r'duration="([^"]+)"', metadata)
            if match:
                duration_str = match.group(1)
                # 去掉毫秒部分
                if "." in duration_str:
                    duration_str = duration_str.split(".")[0]
                return DLNARenderer._parse_time(duration_str)

            # 备选: 尝试解析 XML
            root = safe_fromstring(metadata)
            for elem in root.iter():
                duration = elem.get("duration")
                if duration:
                    if "." in duration:
                        duration = duration.split(".")[0]
                    return DLNARenderer._parse_time(duration)
        except Exception:
            pass
        return 0.0
