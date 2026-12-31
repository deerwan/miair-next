"""音箱侧 HTTP 输出契约测试: 实时流与定长文件。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web

from app.engine.dlna.video_audio.http_output import handle_video_audio
from app.engine.dlna.video_audio.models import AttemptKey, PlaybackPlan, SourceSpec, TrackInfo
from app.engine.dlna.video_audio.service import StreamLease
from app.engine.dlna.video_audio.worker import WorkerError


class FakeWorker:
    def __init__(self, blocks=(), *, ok_eof=True, raise_after=None):
        self.blocks = list(blocks)
        self.ok_eof = ok_eof
        self.raise_after = raise_after
        self.reads = 0
        self.output_bytes = 0

    async def read_block(self, timeout: float = 10.0):
        if self.raise_after is not None and self.reads >= self.raise_after:
            raise WorkerError("QUEUE_STALLED")
        if not self.blocks:
            return None
        self.reads += 1
        return self.blocks.pop(0)

    def verify_successful_eof(self) -> bool:
        return bool(self.ok_eof)


class _Service:
    def __init__(self, token: str, lease):
        self.token = token
        self.lease = lease

    def lookup_token(self, token: str, filename: str):
        if token != self.token:
            return None
        lease = self.lease
        if lease.closed or lease.filename != filename:
            return None
        return lease


def _lease(*, delivery="live_http", blocks=(), ok_eof=True, raise_after=None,
           filename="stream.mp3", file_path=None, size=None, mime="audio/mpeg",
           ext=".mp3", output="mp3"):
    source = SourceSpec.create("http://fixture.invalid/a.mp4", hint="mp4")
    track = TrackInfo(1, "aac", "LC", 2, 44100, None, 0.0, 12.0)
    plan = PlaybackPlan(
        source=source, track=track, output=output, delivery=delivery,
        offset_s=0.0, duration_s=12.0, seekable=True, mime=mime, ext=ext,
    )
    worker = FakeWorker(blocks, ok_eof=ok_eof, raise_after=raise_after)
    lease = StreamLease(None, AttemptKey("udn-v", 1, 1), plan, worker, "ticket", source)
    lease.token = "tok"
    lease.filename = filename
    lease.file_path = str(file_path) if file_path else None
    lease.file_size = size
    return lease


async def _serve(lease, fn):
    app = web.Application()
    service = _Service("tok", lease)

    async def handler(request):
        return await handle_video_audio(request, service)

    app.router.add_route("*", "/media/video-audio/{token}/{filename}", handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}/media/video-audio/tok/{lease.filename}"
    try:
        async with aiohttp.ClientSession(trust_env=False, auto_decompress=False) as session:
            await fn(session, base)
    finally:
        await runner.cleanup()


class TestLiveStream:
    def test_head_and_get_contract(self):
        lease = _lease(blocks=[b"abc" * 100, b"def" * 50])

        async def fn(session, base):
            async with session.head(base) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == "audio/mpeg"
                assert resp.headers["Accept-Ranges"] == "none"
                assert resp.headers.get("Cache-Control") == "no-store"
                assert "Content-Length" not in resp.headers
                assert await resp.read() == b""
            # HEAD 不消费正文/首帧
            assert lease.first_body_written is False
            assert lease.worker.reads == 0
            async with session.get(base) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == "audio/mpeg"
                assert resp.headers["Accept-Ranges"] == "none"
                assert "Content-Length" not in resp.headers
                body = await resp.read()
            assert body == b"abc" * 100 + b"def" * 50
            assert lease.first_body_written is True
            assert lease.http_finished is True and lease.http_ok is True
            assert lease.bytes_written == len(body)
            assert lease.reader_claimed is False

        asyncio.run(_serve(lease, fn))

    def test_single_reader_conflict(self):
        lease = _lease(blocks=[b"first-block"])
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_block_read(timeout=10.0):
            started.set()
            await release.wait()
            if lease.worker.blocks:
                lease.worker.reads += 1
                return lease.worker.blocks.pop(0)
            return None

        lease.worker.read_block = slow_block_read

        async def fn(session, base):
            task = asyncio.create_task(session.get(base))
            try:
                resp = await task
                await asyncio.wait_for(started.wait(), timeout=2.0)
                async with session.get(base) as second:
                    assert second.status == 409
                release.set()
                body = await resp.read()
                resp.release()
                assert body == b"first-block"
            finally:
                if not task.done():
                    task.cancel()
            assert lease.http_ok is True

        asyncio.run(_serve(lease, fn))

    def test_unknown_token_and_wrong_filename_404(self):
        lease = _lease(blocks=[])

        async def fn(session, base):
            for url in (
                base.replace("/tok/", "/nope/"),
                base.replace("stream.mp3", "other.mp3"),
            ):
                async with session.get(url) as resp:
                    assert resp.status == 404

        asyncio.run(_serve(lease, fn))

    def test_worker_failure_marks_http_not_ok(self):
        lease = _lease(blocks=[b"head-bytes"], raise_after=1)

        async def fn(session, base):
            async with session.get(base) as resp:
                assert resp.status == 200
                try:
                    body = await resp.read()
                except aiohttp.ClientError:
                    body = b""
                assert b"head-bytes" in body or body == b""
            assert lease.http_finished is True
            assert lease.http_ok is False
            assert lease.first_body_written is True

        asyncio.run(_serve(lease, fn))

    def test_unverified_eof_not_ok(self):
        lease = _lease(blocks=[], ok_eof=False)

        async def fn(session, base):
            async with session.get(base) as resp:
                assert resp.status == 200
                try:
                    await resp.read()
                except aiohttp.ClientError:
                    pass
            assert lease.http_finished is True
            assert lease.http_ok is False

        asyncio.run(_serve(lease, fn))


WAV = b"RIFF" + (992).to_bytes(4, "little") + b"WAVE" + bytes(range(256)) * 4 + b"\x00" * 972


class TestCompleteFile:
    @pytest.mark.parametrize("failure", [ConnectionResetError, asyncio.TimeoutError])
    def test_retry_after_successful_prefix(self, tmp_path, monkeypatch, failure):
        lease = self._wav_lease(tmp_path)
        content = bytes(range(256)) * 512
        (tmp_path / "out.wav").write_bytes(content)
        lease.file_size = len(content)

        async def run():
            response = SimpleNamespace(
                prepare=AsyncMock(), write=AsyncMock(side_effect=[None, failure()]),
                write_eof=AsyncMock(), force_close=lambda: None,
            )
            with monkeypatch.context() as patch:
                patch.setattr(web, "StreamResponse", lambda **kwargs: response)
                req = SimpleNamespace(method="GET", headers={}, match_info={"token": "tok", "filename": lease.filename})
                await handle_video_audio(req, _Service("tok", lease))
            assert lease.bytes_written == 65536 and not lease.http_finished

            async def resume(session, url):
                async with session.get(url, headers={"Range": "bytes=65536-"}) as resp:
                    assert resp.status == 206 and await resp.read() == content[65536:]
                assert lease.http_finished and lease.http_ok
                assert lease.bytes_written == len(content)

            await _serve(lease, resume)
        asyncio.run(run())

    def _wav_lease(self, tmp_path):
        path = tmp_path / "out.wav"
        path.write_bytes(WAV)
        return _lease(
            delivery="complete_file", blocks=[], filename="stream.wav",
            file_path=path, size=len(WAV), mime="audio/wav", ext=".wav", output="wav_file",
        )

    def test_ranges_complete_only_after_last_gap_and_reader(self, tmp_path):
        lease = self._wav_lease(tmp_path)
        finished = []
        lease.on_http_finished = lambda item: finished.append((item.http_ok, item.file_readers))

        async def fn(session, base):
            async def read(start, stop):
                headers = {"Range": f"bytes={start}-{stop - 1}"}
                async with session.get(base, headers=headers) as resp:
                    assert resp.status == 206
                    assert await resp.read() == WAV[start:stop]

            await read(0, 1)
            assert not lease.http_finished
            await read(101, len(WAV))
            await read(200, len(WAV))
            await read(0, 100)
            assert lease.bytes_written > len(WAV)
            assert not finished and not lease.http_finished
            assert lease.claim_reader()
            await read(98, 104)
            assert not finished and not lease.http_finished
            lease.release_reader()
            assert finished == [(True, 0)]
            await read(0, 1)
            assert finished == [(True, 0)]

        asyncio.run(_serve(lease, fn))

    def test_unsatisfiable_range_leaves_lease_readable(self, tmp_path):
        lease = self._wav_lease(tmp_path)
        callbacks = []
        lease.on_http_finished = callbacks.append
        lease.on_reader_closed = callbacks.append

        async def fn(session, base):
            async with session.get(base, headers={"Range": f"bytes={len(WAV)}-"}) as resp:
                assert resp.status == 416
                assert resp.headers["Content-Range"] == f"bytes */{len(WAV)}"
            assert not lease.http_finished and not lease.first_body_written
            assert not callbacks and lease.file_readers == 0
            async with session.get(base) as resp:
                assert resp.status == 200 and await resp.read() == WAV
            assert lease.http_finished and lease.http_ok

        asyncio.run(_serve(lease, fn))

    def test_head_and_full_get(self, tmp_path):
        lease = self._wav_lease(tmp_path)

        async def fn(session, base):
            async with session.head(base) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == "audio/wav"
                assert resp.headers["Content-Length"] == str(len(WAV))
                assert resp.headers["Accept-Ranges"] == "bytes"
                assert await resp.read() == b""
            assert lease.worker.reads == 0
            async with session.get(base) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Length"] == str(len(WAV))
                assert await resp.read() == WAV
            assert lease.http_finished and lease.http_ok

        asyncio.run(_serve(lease, fn))

    def test_ranges(self, tmp_path):
        lease = self._wav_lease(tmp_path)
        total = len(WAV)

        async def fn(session, base):
            cases = [
                ("bytes=10-19", 206, WAV[10:20], f"bytes 10-19/{total}"),
                ("bytes=0-0", 206, WAV[0:1], f"bytes 0-0/{total}"),
                (f"bytes={total - 10}-", 206, WAV[-10:], f"bytes {total - 10}-{total - 1}/{total}"),
                ("bytes=-10", 206, WAV[-10:], f"bytes {total - 10}-{total - 1}/{total}"),
            ]
            for header, status, body, cr in cases:
                async with session.get(base, headers={"Range": header}) as resp:
                    assert resp.status == status, header
                    assert resp.headers.get("Content-Range") == cr, header
                    assert int(resp.headers["Content-Length"]) == len(body)
                    assert await resp.read() == body
            # 多段整体忽略返回 200
            async with session.get(base, headers={"Range": "bytes=0-1,3-4"}) as resp:
                assert resp.status == 200
                assert await resp.read() == WAV
            # 越界与非法 -> 416
            for header in (f"bytes={total}-", f"bytes={total + 10}-{total + 20}", "bytes=50-10",
                           "bytes=abc", "items=0-1", "bytes=-0"):
                async with session.get(base, headers={"Range": header}) as resp:
                    assert resp.status == 416, header
                    assert resp.headers.get("Content-Range") == f"bytes */{total}"
                    await resp.read()

        asyncio.run(_serve(lease, fn))
