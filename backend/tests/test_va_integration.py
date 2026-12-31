"""视频投放音频提取端到端无声联调测试 (假源站 + 真实 SOAP 路由 + 假音箱)。"""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession

from app.engine.config import Speaker
from app.engine.dlna.device_server import DeviceServer
from app.engine.dlna.renderer import DLNARenderer
from app.engine.dlna.video_audio.classify import safe_uri_summary
from tests.va_lab import smoke
from tests.va_lab.fake_speaker import FakeSpeaker
from tests.va_lab.fixtures import ensure_fixtures
from tests.va_lab.origin import FixtureOrigin, FixtureTransport

SOURCE = smoke.SOURCE
NO_AUDIO_SOURCE = smoke.NO_AUDIO_SOURCE
NEXT_SOURCE = "http://fixture.invalid/upgcxcode/00/00/102/102-1-16.mp4?part=1&lab=1"
UDN = smoke.UDN


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory):
    return ensure_fixtures(tmp_path_factory.mktemp("va-fixtures"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _config(port: int, tmp_path, **overrides) -> SimpleNamespace:
    values = dict(
        hostname="127.0.0.1",
        dlna_port=port,
        conf_path=str(tmp_path),
        default_cover_url="",
        default_volume=0,
        follow_device_volume=True,
        touchscreen_lyrics=False,
        auto_resume_on_interrupt=False,
        resume_delay_seconds=3,
        dlna_video_audio_enabled=True,
        dlna_video_audio_mode="mp3",
        dlna_video_advertise=False,
        dlna_video_language="",
        dlna_video_max_sessions=1,
        dlna_video_lan_sources=[],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


async def _assemble(fixtures, tmp_path, *, mode="normal", rate=1.0, **config_overrides):
    origin = FixtureOrigin(port=0)
    origin.add_file("fast", fixtures / "fast.mp4", etag='"fast-v1"')
    origin.add_file("tail", fixtures / "tail.mp4", etag='"tail-v1"')
    origin.add_file("video-only", fixtures / "video-only.mp4", etag='"vo-v1"')
    origin.add_file("multi", fixtures / "multi.mp4", etag='"multi-v1"')
    origin.add_file("quiet", fixtures / "quiet.mp4", etag='"quiet-v1"')
    origin.add_file("only-audio", fixtures / "only-audio.mp4", etag='"oa-v1"')
    origin.add_file("padded", fixtures / "padded.mp4", etag='"pad-v1"')
    origin.add_file(
        "fast-norange", fixtures / "fast.mp4", support_range=False, etag='"fast-nr"'
    )
    origin.add_file(
        "tail-norange", fixtures / "tail.mp4", support_range=False, etag='"tail-nr"'
    )
    await origin.start()
    transport = FixtureTransport(origin)
    transport.register(SOURCE, "fast")
    transport.register(NO_AUDIO_SOURCE, "video-only")
    transport.register(NEXT_SOURCE, "multi")
    port = _free_port()
    conf = _config(port, tmp_path, **config_overrides)
    spec = Speaker(
        did="lab-01",
        device_id="fake-01",
        hardware="L07A",
        name="LAB-SILENT",
        udn=UDN,
    )
    fake = FakeSpeaker(
        spec,
        mode=mode,
        allowed_netloc=f"127.0.0.1:{port}",
        playback_rate=rate,
    )
    server = DeviceServer(conf.hostname, conf.dlna_port, conf)
    assert server.video_service is not None
    server.video_service._transport = transport
    renderer = DLNARenderer(
        spec.udn, spec.name, fake, default_volume=0, config=conf
    )
    server.register_renderer(renderer)
    await server.start()
    return SimpleNamespace(
        origin=origin,
        transport=transport,
        server=server,
        renderer=renderer,
        fake=fake,
        port=port,
        conf=conf,
        fixtures=fixtures,
        root=f"http://127.0.0.1:{port}/device/{UDN}",
    )


async def _shutdown(ctx) -> None:
    await ctx.fake.aclose()
    await ctx.server.stop()
    await ctx.transport.close()
    await ctx.origin.stop()


class _Runner:
    """在测试事件循环里以线程方式调用阻塞的 SOAP 客户端。"""

    def __init__(self, ctx):
        self.ctx = ctx
        self.old_root = smoke.ROOT
        smoke.ROOT = ctx.root

    async def soap(self, action, **kwargs):
        return await asyncio.to_thread(smoke.soap, action, **kwargs)

    async def ok(self, action, **kwargs):
        return await asyncio.to_thread(smoke.ok, action, **kwargs)

    async def fault(self, action, **kwargs):
        return await asyncio.to_thread(smoke.fault_code, action, **kwargs)

    async def transport(self):
        values = await self.ok("GetTransportInfo")
        return values["CurrentTransportState"], values["CurrentTransportStatus"]

    async def wait(self, state, *, status="OK", limit=15.0):
        loop = asyncio.get_running_loop()
        end = loop.time() + limit
        last = None
        while loop.time() < end:
            last = await self.transport()
            if last[0] == state and last[1] == status:
                return
            await asyncio.sleep(0.1)
        raise TimeoutError(f"{state}/{status} last={last}")

    def close(self):
        smoke.ROOT = self.old_root


async def _get_status(url: str) -> int:
    async with ClientSession(trust_env=False) as session:
        async with session.get(url) as resp:
            await resp.read()
            return resp.status


def test_smoke_flow_matches_guide(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            await asyncio.wait_for(
                asyncio.to_thread(smoke.run_smoke), timeout=40
            )
            assert ctx.renderer.transport_state == "STOPPED"
            # 首段 0-6s 为 440Hz, 跳到 7s 后为 880Hz
            tones = ctx.fake.tone_history
            assert any(abs(t - 440) <= 25 for t in tones), tones
            assert any(abs(t - 880) <= 25 for t in tones), tones
            assert ctx.fake.samples > 0
            assert len(ctx.fake.commands) >= 2
            # 每次重播/Seek 更换令牌, 旧地址立即失效
            assert len(ctx.fake.urls) == 2
            assert ctx.fake.urls[0] != ctx.fake.urls[1]
            for old in ctx.fake.urls:
                assert await _get_status(old) == 404
            assert ctx.renderer.transport_status == "OK"
        finally:
            runner.close()
            await _shutdown(ctx)

    asyncio.run(run())


def test_play_idempotent_and_stop_revokes(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            await runner.ok("SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData="")
            await runner.ok("Play", Speed=1)
            await runner.wait("PLAYING")
            actions = (await runner.ok("GetCurrentTransportActions"))["Actions"]
            assert "Pause" in actions and "Seek" in actions and "Stop" in actions
            # 重复 Play 幂等: 不重复下发, 不新建流
            await runner.ok("Play", Speed=1)
            await asyncio.sleep(0.3)
            assert len(ctx.fake.commands) == 1
            assert len(ctx.fake.urls) == 1
            url = ctx.fake.urls[0]
            await runner.ok("Stop")
            await runner.wait("STOPPED")
            assert await _get_status(url) == 404
            # Stop 幂等
            await runner.ok("Stop")
            assert ctx.renderer.transport_state == "STOPPED"
            info = await runner.ok("GetMediaInfo")
            assert ctx.renderer.current_uri == SOURCE and info["CurrentURI"] == ""
            pos = await runner.ok("GetPositionInfo")
            assert pos["TrackURI"] == "" and pos["TrackMetaData"] == ""
            assert pos["RelTime"] == "00:00:00"
        finally:
            runner.close()
            await _shutdown(ctx)

    asyncio.run(run())


def test_video_only_fails_then_resets_on_new_media(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            await runner.ok(
                "SetAVTransportURI", CurrentURI=NO_AUDIO_SOURCE, CurrentURIMetaData=""
            )
            await runner.ok("Play", Speed=1)
            await runner.wait("STOPPED", status="ERROR_OCCURRED", limit=10.0)
            status = ctx.renderer.video_audio_status()
            assert status["phase"] == "FAILED"
            assert status["reason"] == "NO_AUDIO_TRACK"
            # 重复 Play 返回同步 Fault 702, 不再下发设备
            code, err = await runner.fault("Play", Speed=1)
            assert code == 500 and err == "702"
            assert ctx.fake.commands == []

            # 重新加载有效媒体后错误被清除并可正常播放
            await runner.ok("SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData="")
            assert ctx.renderer.video_audio_status()["reason"] == ""
            await runner.ok("Play", Speed=1)
            await runner.wait("PLAYING")
            await asyncio.sleep(0.5)
            await runner.ok("Stop")
            await runner.wait("STOPPED")
            assert len(ctx.fake.commands) == 1
        finally:
            runner.close()
            await _shutdown(ctx)

    asyncio.run(run())


def test_natural_finish_keeps_end_position(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            await runner.ok("SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData="")
            await runner.ok("Play", Speed=1)
            await runner.wait("PLAYING")
            # 12 秒音频按 PCM 节拍消费, 自然结束保留末尾位置且只通知一次
            await runner.wait("STOPPED", status="OK", limit=25.0)
            pos = await runner.ok("GetPositionInfo")
            assert pos["RelTime"] == "00:00:12"
            tones = ctx.fake.tone_history
            assert any(abs(t - 440) <= 25 for t in tones), tones
            assert any(abs(t - 880) <= 25 for t in tones), tones
            assert ctx.fake.samples >= 16000 * 11
            assert len(ctx.fake.commands) == 1
            await asyncio.sleep(0.5)
            state, status = await runner.transport()
            assert (state, status) == ("STOPPED", "OK")
            assert ctx.renderer.video_audio_status()["phase"] == "STOPPED"
            # 结束后旧地址 404, 资源已回收
            assert await _get_status(ctx.fake.urls[0]) == 404
            assert ctx.server.video_service.active_lease_count() == 0
            assert ctx.server.video_service.token_count() == 0
        finally:
            runner.close()
            await _shutdown(ctx)

    asyncio.run(run())


def test_next_track_promotes_multi_track_default(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        buffered: list[str] = []
        ctx.renderer.pre_buffer_func = buffered.append
        try:
            await runner.ok("SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData="")
            await runner.ok("Play", Speed=1)
            await runner.wait("PLAYING")
            await asyncio.sleep(0.4)
            # 视频下一项不预缓冲
            await runner.ok(
                "SetNextAVTransportURI",
                NextURI=NEXT_SOURCE,
                NextURIMetaData="",
            )
            assert ctx.renderer.next_uri == NEXT_SOURCE
            assert buffered == []
            await runner.ok("Next")
            loop = asyncio.get_running_loop()
            end = loop.time() + 12.0
            while loop.time() < end:
                lease = ctx.renderer._va_lease
                if (
                    ctx.renderer.current_uri == NEXT_SOURCE
                    and ctx.renderer.transport_state == "PLAYING"
                    and lease is not None
                    and ctx.renderer._va_phase == "STREAMING"
                ):
                    break
                await asyncio.sleep(0.1)
            else:
                raise TimeoutError("next track did not start")
            lease = ctx.renderer._va_lease
            # 默认优先 zho 轨 (索引 2); 英语轨是 660Hz
            assert lease.plan.track.language == "zho"
            assert lease.plan.track.index == 2
            assert ctx.renderer.next_uri == ""
            await asyncio.sleep(1.2)
            assert ctx.fake.tones, "next track produced no tone"
            assert all(abs(t["tone_hz"] - 440) <= 25 for t in ctx.fake.tones), ctx.fake.tones
            info = await runner.ok("GetMediaInfo")
            assert ctx.renderer.current_uri == NEXT_SOURCE and info["CurrentURI"] == ""
            await runner.ok("Stop")
            await runner.wait("STOPPED")
            assert len(ctx.fake.commands) == 2
            assert len(set(ctx.fake.urls)) == 2
            assert buffered == []
        finally:
            ctx.renderer.pre_buffer_func = None
            runner.close()
            await _shutdown(ctx)

    asyncio.run(run())


def test_advertise_switch_exposes_video_sink(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(
            fixtures, tmp_path, dlna_video_advertise=True
        )
        runner = _Runner(ctx)
        try:
            values = await runner.ok("GetProtocolInfo", service="ConnectionManager")
            assert values["Sink"].endswith(",http-get:*:video/mp4:*")
            assert "http-get:*:audio/mpeg:*" in values["Sink"]
            await runner.ok("SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData="")
            status = ctx.renderer.video_audio_status()
            assert status["active"] is True
            assert safe_uri_summary(SOURCE).endswith(".mp4")
        finally:
            runner.close()
            await _shutdown(ctx)

    asyncio.run(run())
