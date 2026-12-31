"""真实 FFmpeg + 回环源站的会话生命周期回归。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession

from app.engine.dlna import renderer as renderer_module
from app.engine.dlna.video_audio import service as video_service
from app.engine.dlna.video_audio.models import AttemptKey, SourceSpec, VideoFault
from app.engine.dlna.video_audio.worker import AudioWorker, WorkerError
from tests.test_va_integration import NEXT_SOURCE, SOURCE, _assemble, _Runner, _shutdown
from tests.test_va_integration import fixtures as fixtures
from tests.test_va_worker import _drain


def test_drain_deadline_with_reader_during_status_poll(monkeypatch):
    from tests.test_va_protocol import _video_renderer

    async def run():
        r = _video_renderer()
        r._media_kind = "video"
        r._va_source = object()
        lease = SimpleNamespace(closed=False, file_readers=0)
        r._va_lease = lease
        r._va_fail = AsyncMock()
        monkeypatch.setattr(renderer_module, "_VA_DRAIN_POLL_S", 0)
        monkeypatch.setattr(renderer_module, "_VA_DRAIN_TIMEOUT_S", 0)

        async def during_poll():
            lease.file_readers = 1
            asyncio.get_running_loop().call_later(0.02, setattr, lease, "file_readers", 0)
            return {"status": 0}

        r.speaker.get_status = AsyncMock(side_effect=during_poll)
        await asyncio.wait_for(r._va_drain_wait(lease, r._va_generation), 1)
        r.speaker.get_status.assert_awaited_once()
        r._va_fail.assert_awaited_once()
        assert r._va_fail.await_args.args[1].reason == "PULL_TIMEOUT"
    asyncio.run(run())


def test_short_stream_before_prefill():
    async def run():
        worker = AudioWorker([
            "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi",
            "-i", "sine=duration=0.1", "-c:a", "libmp3lame", "-b:a", "128k",
            "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "pipe:1",
        ], output="mp3")
        await worker.start()
        try:
            await worker.wait_ready()
            data, _ = await _drain(worker)
            assert 0 < len(data) < worker.prefill_bytes
            assert worker.verify_successful_eof()
            assert worker.output_bytes == len(data)
        finally:
            await worker.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("ext", ["mp3", "aac", "wav"])
def test_audio_without_suffix(fixtures, tmp_path, ext):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            url = "http://fixture.invalid/resource?id=123"
            ctx.origin.add_file("audio", fixtures / f"reference.{ext}")
            ctx.transport.register(url, "audio")
            await runner.ok("SetAVTransportURI", CurrentURI=url, CurrentURIMetaData="")
            await runner.ok("Play", Speed=1)
            await runner.wait("PLAYING", limit=5)
            assert len(ctx.fake.urls) == 1 and ctx.fake.urls[0] != url
            await runner.ok("Stop")
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())


@pytest.mark.parametrize("action", ["Stop", "Clear", "ReplaceNext"])
def test_interrupt_next(fixtures, tmp_path, action):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        renderer = ctx.renderer
        entered, release = asyncio.Event(), asyncio.Event()
        original = ctx.fake.stop

        async def hold():
            ctx.fake.stop = original
            entered.set()
            await release.wait()
            return await original()

        try:
            await renderer.set_av_transport_uri(SOURCE)
            await renderer.set_next_av_transport_uri(NEXT_SOURCE)
            ctx.fake.stop = hold
            pending = asyncio.create_task(renderer.next_track())
            await asyncio.wait_for(entered.wait(), timeout=2)
            # 新操作先使旧代次失效，设备锁在下一次让出事件循环时释放。
            asyncio.get_running_loop().call_soon(release.set)
            if action == "Stop":
                assert await renderer.stop()
            elif action == "Clear":
                await renderer.set_av_transport_uri("")
            else:
                await renderer.set_next_av_transport_uri(SOURCE)
            await asyncio.wait_for(pending, 3)
            assert renderer.current_uri == ("" if action == "Clear" else SOURCE)
            assert renderer.next_uri == {"Stop": NEXT_SOURCE, "Clear": "", "ReplaceNext": SOURCE}[action]
            assert renderer.transport_state in ("STOPPED", "NO_MEDIA_PRESENT")
            assert not ctx.fake.urls
        finally:
            release.set()
            await _shutdown(ctx)
    asyncio.run(run())


def test_unregister_during_probe(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        entered = asyncio.Event()

        async def blocked(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        try:
            ctx.server.video_service.inspect = blocked
            r = ctx.renderer
            await r.set_av_transport_uri(SOURCE)
            await r.play()
            await asyncio.wait_for(entered.wait(), timeout=2)
            tasks = [r._va_probe_task, r._va_start_task]
            await ctx.server.unregister_renderer(r.udn)
            assert all(t.done() for t in tasks)
            assert not ctx.fake.urls
        finally:
            await _shutdown(ctx)
    asyncio.run(run())


def test_two_encode_slots(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path, dlna_video_max_sessions=2)
        svc = ctx.server.video_service
        try:
            source = SourceSpec.create(SOURCE, hint="mp4")
            probe = await svc.inspect(source)
            for udn in ("one", "two"):
                await svc.prepare(AttemptKey(udn, 1, 1), source, probe)
            with pytest.raises(VideoFault) as fault:
                await svc.prepare(AttemptKey("three", 1, 1), source, probe)
            assert fault.value.reason == "SERVER_BUSY"
        finally:
            await _shutdown(ctx)
    asyncio.run(run())


def test_non_seekable_source_rejects_pause(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            url = "http://fixture.invalid/linear.mp4"
            ctx.transport.register(url, "fast-norange")
            await runner.ok("SetAVTransportURI", CurrentURI=url, CurrentURIMetaData="")
            await runner.ok("Play", Speed=1)
            await runner.wait("PLAYING")
            assert ctx.renderer.get_current_transport_actions() == "Stop,Next"
            assert await runner.fault("Pause") == (500, "701")
            assert await runner.transport() == ("PLAYING", "OK")
            await runner.ok("Stop")
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["range0", "slow", "drop", "retry", "needs_length"])
def test_reader_lifecycle(fixtures, tmp_path, mode):
    async def run():
        ctx = await _assemble(fixtures, tmp_path, mode=mode, rate=0.5 if mode == "slow" else 1.0)
        runner = _Runner(ctx)
        try:
            await runner.ok("SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData="")
            await runner.ok("Play", Speed=1)
            if mode in ("drop", "needs_length", "retry"):
                await runner.wait("STOPPED", status="ERROR_OCCURRED", limit=12)
                if mode == "retry":
                    await asyncio.sleep(0.3)
                    assert len(ctx.fake.requests) == 2
                    assert ctx.fake.requests[-1]["status"] in (404, 409)
                elif mode == "drop":
                    assert ctx.fake.disconnect_reason == "dropped"
                else:
                    assert ctx.fake.disconnect_reason == "needs_length"
            else:
                await runner.wait("PLAYING")
                await asyncio.sleep(1.0)
                assert ctx.fake.requests[0]["status"] == 200
                assert ctx.fake.first_audio_at is not None
                await runner.ok("Stop")
            await ctx.server.video_service.wait_idle()
            assert ctx.server.video_service.token_count() == 0
            assert ctx.server.video_service.active_lease_count() == 0
            assert len(ctx.fake.commands) == 1
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())


def test_web_stop_after_loading_video_without_play(fixtures, tmp_path):
    from app.api.v1.speakers import stop_speaker

    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        try:
            orch = SimpleNamespace(
                speaker_manager=SimpleNamespace(get_controller=lambda did: ctx.fake),
                get_renderer_by_did=lambda did: ctx.renderer,
            )
            ctx.fake.stop = AsyncMock(side_effect=[False, True])
            await ctx.renderer.set_av_transport_uri(SOURCE)
            assert not ctx.fake.commands
            assert await stop_speaker("lab-01", orch) == {"ok": False}
            assert await stop_speaker("lab-01", orch) == {"ok": True}
            assert ctx.fake.stop.await_count == 2
        finally:
            await _shutdown(ctx)
    asyncio.run(run())


def test_pause_disconnect_before_device_reply(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        r = ctx.renderer
        try:
            await r.set_av_transport_uri(SOURCE)
            assert await r.play()
            await runner.wait("PLAYING")
            lease = r._va_lease

            async def pause():
                # 设备先关闭 GET 连接，再返回 Pause 成功。
                lease.note_http_finished(False)
                await r._va_after_http(lease)
                return True

            ctx.fake.pause = pause
            assert await r.pause()
            assert lease.closed
            assert r.transport_state == "PAUSED_PLAYBACK" and r.transport_status == "OK"
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["wav_file", "mp3"])
def test_ready_deadline_depends_on_delivery(fixtures, tmp_path, monkeypatch, mode):
    async def run():
        ctx = await _assemble(fixtures, tmp_path, dlna_video_audio_mode=mode)
        svc = ctx.server.video_service
        original = AudioWorker.wait_ready
        deadlines = []

        async def capture(worker, timeout=None):
            deadlines.append(timeout)
            await original(worker, timeout)

        monkeypatch.setattr(AudioWorker, "wait_ready", capture)
        try:
            source = SourceSpec.create(SOURCE, hint="mp4")
            probe = await svc.inspect(source)
            lease = await svc.prepare(AttemptKey("one", 1, 1), source, probe)
            assert lease.plan.output == mode
            if mode == "wav_file":
                assert video_service.FIRST_FRAME_BUDGET_S < deadlines[0] < float("inf")
            else:
                assert deadlines == [video_service.FIRST_FRAME_BUDGET_S]
        finally:
            await _shutdown(ctx)
    asyncio.run(run())


@pytest.mark.parametrize("cancel_close", [False, True])
def test_failed_prepare_holds_slot_until_worker_cleanup(fixtures, tmp_path, monkeypatch, cancel_close):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        svc = ctx.server.video_service
        closing, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_close = AudioWorker.aclose

        async def close(worker):
            closing.set()
            await release.wait()
            await original_close(worker)
            closed.set()

        monkeypatch.setattr(AudioWorker, "start", AsyncMock())
        monkeypatch.setattr(AudioWorker, "wait_ready", AsyncMock(side_effect=WorkerError("NO_OUTPUT")))
        monkeypatch.setattr(AudioWorker, "aclose", close)
        try:
            source = SourceSpec.create(SOURCE, hint="mp4")
            probe = await svc.inspect(source)
            task = asyncio.create_task(svc.prepare(AttemptKey("one", 1, 1), source, probe))
            await asyncio.wait_for(closing.wait(), 3)
            held_during_close = svc._encode_sem.locked()
            if cancel_close:
                task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError if cancel_close else VideoFault):
                await task
            assert held_during_close
            assert closed.is_set()
            assert not svc._encode_sem.locked()
        finally:
            release.set()
            await _shutdown(ctx)
    asyncio.run(run())


@pytest.mark.parametrize("action", ["Stop", "Pause"])
def test_shutdown_waits_for_cancelled_preparation(fixtures, tmp_path, monkeypatch, action):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        svc = ctx.server.video_service
        r = ctx.renderer
        ready, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_close = AudioWorker.aclose
        exited = []

        async def hold_ready(worker, timeout):
            ready.set()
            await asyncio.Event().wait()

        async def slow_close(worker):
            closing.set()
            await release.wait()
            await original_close(worker)
            exited.append(worker._proc.returncode)

        monkeypatch.setattr(AudioWorker, "wait_ready", hold_ready)
        monkeypatch.setattr(AudioWorker, "aclose", slow_close)
        try:
            await r.set_av_transport_uri(SOURCE)
            assert await r.play()
            await asyncio.wait_for(ready.wait(), 6)
            if action == "Stop":
                assert await r.stop()
                await asyncio.wait_for(closing.wait(), 2)
                assert r._va_start_task is None
                await r.close_video_session()
                shutdown = asyncio.create_task(svc.shutdown())
                done, _ = await asyncio.wait([shutdown], timeout=0.1)
                assert svc._encode_sem.locked()
                release.set()
                await asyncio.wait_for(shutdown, 6)
                assert not done
            else:
                # 尚未下发时 Pause 无须等待设备，在取消任务进入 finally 前直接关闭。
                assert await r.pause()
                assert r._va_start_task is None
                await r.close_video_session()
                asyncio.get_running_loop().call_later(0.1, release.set)
                await svc.shutdown()
            assert len(exited) == 1 and exited[0] is not None
            assert not svc._encode_sem.locked()
        finally:
            release.set()
            await _shutdown(ctx)
    asyncio.run(asyncio.wait_for(run(), 15))


@pytest.mark.parametrize("finish", [True, False])
def test_wav_probe_does_not_finish_track(fixtures, tmp_path, monkeypatch, finish):
    async def run():
        ctx = await _assemble(fixtures, tmp_path, mode="accepted_no_get",
                              dlna_video_audio_mode="wav_file")
        runner = _Runner(ctx)
        r = ctx.renderer
        try:
            await r.set_av_transport_uri(SOURCE)
            assert await r.play()
            await asyncio.wait_for(r._va_start_task, 6)
            lease = r._va_lease
            ctx.fake.status_override = 0
            if not finish:
                # 缩短测试时钟，但让空闲音箱有足够的轮询次数触发旧版误判。
                r._va_duration = 0.8
                monkeypatch.setattr(renderer_module, "_VA_FILE_GRACE_S", 0.2, raising=False)
            async with ClientSession() as session:
                url = ctx.fake.urls[-1]
                async with session.get(url, headers={"Range": "bytes=0-0"}) as response:
                    assert response.status == 206 and await response.read() == b"R"
                await runner.wait("PLAYING", limit=2)
                if finish:
                    await asyncio.sleep(0.6)
                    assert r._va_phase == "STREAMING" and not lease.closed
                    async with session.get(url, headers={"Range": "bytes=1-"}) as response:
                        assert response.status == 206
                        assert len(await response.read()) == lease.file_size - 1
                    await runner.wait("STOPPED", limit=3)
                    assert lease.http_finished and lease.http_ok
                else:
                    await runner.wait("STOPPED", status="ERROR_OCCURRED", limit=3)
                    assert r.video_audio_status()["reason"] == "PULL_TIMEOUT"
                    assert not lease.http_finished
                assert lease.closed
                async with session.get(url) as response:
                    assert response.status == 404
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())


def test_web_stop_during_dispatch(fixtures, tmp_path):
    from app.api.v1.speakers import stop_speaker

    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        pending = asyncio.Event()

        async def delayed(url, audio_id):
            pending.set()
            await asyncio.Event().wait()

        try:
            ctx.fake.play_url = delayed
            orch = SimpleNamespace(
                speaker_manager=SimpleNamespace(get_controller=lambda did: ctx.fake),
                get_renderer_by_did=lambda did: ctx.renderer,
            )
            await ctx.renderer.set_av_transport_uri(SOURCE)
            await ctx.renderer.play()
            await asyncio.wait_for(pending.wait(), 6)
            assert await stop_speaker("lab-01", orch) == {"ok": True}
            assert ctx.renderer.transport_state == "STOPPED"
            assert ctx.server.video_service.token_count() == 0
            assert ctx.renderer._va_start_task is None
        finally:
            await _shutdown(ctx)
    asyncio.run(run())


def test_external_play_revokes_video(fixtures, tmp_path):
    from app.engine.speaker import SpeakerController

    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            await runner.ok("SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData="")
            await runner.ok("Play", Speed=1)
            await runner.wait("PLAYING")
            # 复用生产控制器入口，云调用替换为本地桩。
            auth = SimpleNamespace(ensure_login=AsyncMock(), call_api=AsyncMock(return_value=True))
            controller = SpeakerController(ctx.fake.speaker, auth)
            controller.before_play_url = ctx.fake.before_play_url
            assert await controller.play_url("http://fixture.invalid/takeover.mp3")
            assert not ctx.renderer.is_video_media()
            assert ctx.server.video_service.token_count() == 0
            assert len(ctx.fake.commands) == 1
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())


def test_failed_seek_preserves_position_and_invalid_soap_keeps_queue(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            await runner.ok("SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData="")
            await runner.ok("SetNextAVTransportURI", NextURI=NEXT_SOURCE, NextURIMetaData="")
            await runner.ok("Play", Speed=1)
            await runner.wait("PLAYING")
            assert await runner.fault("SetAVTransportURI") == (500, "402")
            assert await runner.fault("SetNextAVTransportURI") == (500, "402")
            assert ctx.renderer.current_uri == SOURCE and ctx.renderer.next_uri == NEXT_SOURCE
            assert await runner.fault("Seek", Unit="TRACK_NR", Target="1") == (500, "710")
            ctx.server.video_service.prepare = AsyncMock(side_effect=VideoFault("ENCODE_FAILED"))
            await runner.ok("Seek", Unit="REL_TIME", Target="00:00:09")
            await runner.wait("STOPPED", status="ERROR_OCCURRED")
            assert ctx.renderer._get_elapsed_time() < 9
            assert ctx.server.video_service.token_count() == 0
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())


def test_repeat_one_uses_new_stream(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            r = ctx.renderer
            r.play_mode = "REPEAT_ONE"
            await r.set_av_transport_uri(SOURCE)
            await asyncio.wait_for(r._va_probe_ready.wait(), timeout=6)
            await r.seek("REL_TIME", "00:00:11")
            await r.play()
            await runner.wait("PLAYING")
            async def wait_for_repeat():
                while len(ctx.fake.urls) < 2:
                    await asyncio.sleep(0.1)
            await asyncio.wait_for(wait_for_repeat(), timeout=12)
            await runner.wait("PLAYING")
            assert ctx.fake.urls[0] != ctx.fake.urls[1]
            assert r._get_elapsed_time() < 5
            await r.stop()
            assert ctx.server.video_service.token_count() == 0
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())


def test_audio_video_audio_queue(fixtures, tmp_path):
    async def run():
        ctx = await _assemble(fixtures, tmp_path)
        runner = _Runner(ctx)
        try:
            r = ctx.renderer
            # 普通音频只验证原有派发路径，视频走完整回环网关、转码和解码。
            url = "http://fixture.invalid/track.mp3"
            dispatch = ctx.fake.play_url
            audio_commands = []

            async def play_url(target, audio_id):
                if target == url:
                    audio_commands.append(target)
                    return True
                return await dispatch(target, audio_id)

            ctx.fake.play_url = play_url
            r.pre_buffer_func = r.probe_duration_func = r.proxy_url_func = None
            await r.set_av_transport_uri(url)
            assert await r.play()
            await r.set_next_av_transport_uri(SOURCE)
            await r.next_track()
            await runner.wait("PLAYING")
            assert r.is_video_media() and len(ctx.fake.urls) == 1
            await r.set_next_av_transport_uri(url)
            await r.next_track()
            assert not r.is_video_media() and r.current_uri == url
            assert audio_commands == [url, url]
            assert ctx.server.video_service.token_count() == 0
            await r.stop()
        finally:
            runner.close()
            await _shutdown(ctx)
    asyncio.run(run())
