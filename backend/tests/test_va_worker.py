"""FFmpeg worker 单元测试: 帧头校验、首帧就绪、队列、wav 文件与进程回收。"""

from __future__ import annotations

import asyncio
import os

import pytest

from app.engine.dlna.video_audio import profiles as P
from app.engine.dlna.video_audio.models import (
    ENCODE_FAILED,
    FIRST_FRAME_TIMEOUT,
    NO_OUTPUT,
    ProbeResult,
    SourceSpec,
    TrackInfo,
)
from app.engine.dlna.video_audio.worker import (
    AudioWorker,
    WorkerError,
    adts_frame_length,
    has_two_adts_frames,
    has_two_mp3_frames,
    mp3_frame_length,
    worker_error_to_fault,
)
from tests.va_lab.fixtures import ensure_fixtures
from tests.va_lab.origin import FixtureOrigin


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory):
    return ensure_fixtures(tmp_path_factory.mktemp("fixtures"))


def _mp3_header(padding: int = 0, bitrate_idx: int = 9, sr_idx: int = 0) -> bytes:
    # MPEG1, Layer III, 无 CRC
    return bytes([0xFF, 0xFB, (bitrate_idx << 4) | (sr_idx << 2) | (padding << 1), 0x00])


def _adts_frame(payload_len: int = 100, *, crc: bool = False) -> bytes:
    header_len = 9 if crc else 7
    frame_len = header_len + payload_len
    profile, sr_idx, channels = 1, 4, 2
    b0 = 0xFF
    b1 = 0xF0 if crc else 0xF1
    b2 = (profile << 6) | (sr_idx << 2) | (channels >> 2)
    b3 = ((channels & 3) << 6) | ((frame_len >> 11) & 0x03)
    b4 = (frame_len >> 3) & 0xFF
    b5 = ((frame_len & 0x07) << 5) | 0x1F
    b6 = 0xFC
    head = bytes([b0, b1, b2, b3, b4, b5, b6])
    if crc:
        head += b"\x00\x00"
    return head + b"\x00" * payload_len


class TestFrameValidation:
    def test_mp3_frame_length(self):
        assert mp3_frame_length(_mp3_header()) == 417
        assert mp3_frame_length(_mp3_header(padding=1)) == 418
        # MPEG2 Layer III: 64kbps, 22050Hz -> 208
        mpeg2 = bytes([0xFF, 0xF3, 0x80, 0x00])
        assert mp3_frame_length(mpeg2) == 208
        assert mp3_frame_length(b"") is None
        assert mp3_frame_length(_mp3_header()[:3]) is None
        assert mp3_frame_length(bytes([0xFF, 0xFC, 0x90, 0x00])) is None  # Layer II
        assert mp3_frame_length(bytes([0xFF, 0xEB, 0x90, 0x00])) is None  # 保留版本
        assert mp3_frame_length(_mp3_header(bitrate_idx=0)) is None  # free
        assert mp3_frame_length(_mp3_header(bitrate_idx=15)) is None  # bad
        assert mp3_frame_length(_mp3_header(sr_idx=3)) is None  # bad rate
        assert mp3_frame_length(_mp3_header(bitrate_idx=14)) == 1044  # 320kbps 合法
        assert mp3_frame_length(b"\x00\x00\x00\x00\x00", offset=1) is None

    def test_mp3_two_frames(self):
        frame = _mp3_header() + b"\x00" * 413
        assert has_two_mp3_frames(frame + frame) is True
        assert has_two_mp3_frames(frame) is False
        assert has_two_mp3_frames(frame + frame[:3]) is False
        assert has_two_mp3_frames(b"\x00\x00\x00\x00" + frame) is False
        buf = bytearray(b"\x00" * 4 + frame + frame)
        assert has_two_mp3_frames(buf, 4) is True

    def test_adts_frame_length_and_two_frames(self):
        frame = _adts_frame(100)
        assert adts_frame_length(frame) == 107
        crc_frame = _adts_frame(100, crc=True)
        assert adts_frame_length(crc_frame) == 109
        assert has_two_adts_frames(frame + frame) is True
        assert has_two_adts_frames(frame) is False
        assert has_two_adts_frames(crc_frame + crc_frame) is True
        assert adts_frame_length(b"") is None
        assert adts_frame_length(bytes([0xFF, 0xF9, 0, 0, 0, 0, 0])) is None  # layer != 0
        tiny = bytearray(frame)
        tiny[3] = tiny[4] = tiny[5] = 0
        assert adts_frame_length(bytes(tiny)) is None  # 长度不足

    def test_error_mapping(self):
        assert worker_error_to_fault(WorkerError(FIRST_FRAME_TIMEOUT)).reason == FIRST_FRAME_TIMEOUT
        assert worker_error_to_fault(WorkerError(NO_OUTPUT)).reason == NO_OUTPUT
        assert worker_error_to_fault(WorkerError("QUEUE_STALLED")).reason == ENCODE_FAILED


async def _drain(worker: AudioWorker, timeout: float = 20.0) -> tuple[bytes, list[int]]:
    chunks = []
    sizes = []
    async def collect():
        while True:
            block = await worker.read_block(timeout=10.0)
            if block is None:
                return
            chunks.append(block)
            sizes.append(len(block))
    await asyncio.wait_for(collect(), timeout=timeout)
    return b"".join(chunks), sizes


def _probe(track: TrackInfo) -> ProbeResult:
    return ProbeResult("mov", 0.0, 12.0, None, (track,), 1, 1)


class TestWorkerProcess:
    def test_transcode_mp4_to_mp3(self, fixtures):
        async def go():
            origin = FixtureOrigin(port=0)
            origin.add_file("fast", fixtures / "fast.mp4")
            await origin.start()
            try:
                source = SourceSpec.create("http://fixture.invalid/fast.mp4", hint="mp4")
                track = TrackInfo(1, "aac", "LC", 2, 44100, "zho", 0.0, 12.0)
                plan = P.build_plan(source, _probe(track), track, mode="mp3", duration_s=12.0)
                url = f"{origin.base_url}/cases/fast/x.mp4"
                argv = P.build_ffmpeg_argv("ffmpeg", url, plan)
                worker = AudioWorker(argv, output=plan.output)
                await worker.start()
                try:
                    await worker.wait_ready(timeout=12.0)
                    assert worker.valid_frames is True
                    data, sizes = await _drain(worker)
                    assert worker.verify_successful_eof() is True
                    assert has_two_mp3_frames(data) is True
                    assert data[:1] != b"ID3"  # 不输出 ID3 标签
                    assert len(data) > 200_000
                    assert worker.output_bytes > 0
                    assert max(sizes) <= 16384
                    assert sizes[0] <= 16384
                finally:
                    await worker.aclose()
            finally:
                await origin.stop()

        asyncio.run(go())

    def test_mp3_copy_from_mp3(self, fixtures):
        async def go():
            origin = FixtureOrigin(port=0)
            origin.add_file("ref", fixtures / "reference.mp3")
            await origin.start()
            try:
                source = SourceSpec.create("http://fixture.invalid/ref.mp3", hint="audio")
                track = TrackInfo(0, "mp3", None, 2, 44100, None, 0.0, 12.0)
                plan = P.build_plan(source, _probe(track), track, mode="mp3_copy", duration_s=12.0)
                assert plan.output == "mp3_copy"
                argv = [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-protocol_whitelist", "http,tcp", "-f", "mp3",
                    "-i", f"{origin.base_url}/cases/ref/x.mp3",
                    "-map", "0:0", "-vn", "-c:a", "copy", "-write_xing", "0",
                    "-id3v2_version", "0", "-f", "mp3", "-flush_packets", "1", "pipe:1",
                ]
                worker = AudioWorker(argv, output=plan.output)
                await worker.start()
                try:
                    await worker.wait_ready(timeout=12.0)
                    data, _ = await _drain(worker)
                    assert worker.verify_successful_eof() is True
                    assert has_two_mp3_frames(data) is True
                    assert len(data) > 200_000
                finally:
                    await worker.aclose()
            finally:
                await origin.stop()

        asyncio.run(go())

    def test_seek_offset_outputs_tail(self, fixtures):
        async def go():
            origin = FixtureOrigin(port=0)
            origin.add_file("fast", fixtures / "fast.mp4")
            await origin.start()
            try:
                source = SourceSpec.create("http://fixture.invalid/fast.mp4", hint="mp4")
                track = TrackInfo(1, "aac", "LC", 2, 44100, "zho", 0.0, 12.0)
                probe = _probe(track)
                plan = P.build_plan(source, probe, track, mode="mp3", offset_s=7.0, duration_s=12.0)
                argv = P.build_ffmpeg_argv(
                    "ffmpeg", f"{origin.base_url}/cases/fast/x.mp4", plan, input_offset=7.0
                )
                worker = AudioWorker(argv, output="mp3")
                await worker.start()
                try:
                    await worker.wait_ready(timeout=12.0)
                    data, _ = await _drain(worker)
                    assert worker.verify_successful_eof() is True
                    # 约 5 秒 (192kbps ≈ 24000 B/s), 允许编码器 padding
                    assert 110_000 < len(data) < 135_000
                finally:
                    await worker.aclose()
            finally:
                await origin.stop()

        asyncio.run(go())

    def test_no_audio_worker_fails(self, fixtures):
        async def go():
            origin = FixtureOrigin(port=0)
            origin.add_file("vo", fixtures / "video-only.mp4")
            await origin.start()
            try:
                argv = [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-protocol_whitelist", "http,tcp",
                    "-f", "mov", "-i", f"{origin.base_url}/cases/vo/x.mp4",
                    "-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-f", "mp3", "pipe:1",
                ]
                worker = AudioWorker(argv, output="mp3")
                await worker.start()
                try:
                    with pytest.raises(WorkerError) as exc:
                        await worker.wait_ready(timeout=8.0)
                    assert exc.value.reason in (ENCODE_FAILED, NO_OUTPUT)
                    assert worker.verify_successful_eof() is False
                finally:
                    await worker.aclose()
            finally:
                await origin.stop()

        asyncio.run(go())

    def test_wav_file_complete(self, tmp_path, fixtures):
        async def go():
            origin = FixtureOrigin(port=0)
            origin.add_file("fast", fixtures / "fast.mp4")
            await origin.start()
            try:
                source = SourceSpec.create("http://fixture.invalid/fast.mp4", hint="mp4")
                track = TrackInfo(1, "aac", "LC", 2, 44100, "zho", 0.0, 12.0)
                plan = P.build_plan(source, _probe(track), track, mode="wav_file", duration_s=12.0)
                out = os.path.join(str(tmp_path), "out.wav")
                argv = P.build_ffmpeg_argv(
                    "ffmpeg", f"{origin.base_url}/cases/fast/x.mp4", plan, out_path=out
                )
                worker = AudioWorker(
                    argv, output="wav_file", file_path=out, cwd=str(tmp_path)
                )
                await worker.start()
                try:
                    await worker.wait_ready(timeout=15.0)
                    assert worker.valid_frames is True
                    assert await worker.read_block(timeout=1.0) is None
                    assert worker.verify_successful_eof() is True
                    with open(out, "rb") as fp:
                        head = fp.read(12)
                    assert head[:4] == b"RIFF" and head[8:12] == b"WAVE"
                    assert os.path.getsize(out) == worker.output_bytes
                    assert worker.output_bytes > 44
                finally:
                    await worker.aclose()
            finally:
                await origin.stop()

        asyncio.run(go())

    def test_first_frame_timeout_and_cleanup(self):
        async def go():
            worker = AudioWorker(["sh", "-c", "sleep 30"], output="mp3", first_frame_timeout=0.3)
            await worker.start()
            try:
                with pytest.raises(WorkerError) as exc:
                    await worker.wait_ready()
                assert exc.value.reason == FIRST_FRAME_TIMEOUT
            finally:
                await worker.aclose()
                await worker.aclose()  # 幂等
            assert worker._proc is not None and worker._proc.returncode is not None

        asyncio.run(go())

    def test_close_before_ready_kills_process(self):
        async def go():
            worker = AudioWorker(["sh", "-c", "sleep 30"], output="mp3")
            await worker.start()
            await asyncio.sleep(0.1)
            await worker.aclose()
            assert worker._proc is not None and worker._proc.returncode is not None
            assert not worker.verify_successful_eof()

        asyncio.run(go())

    def test_missing_binary_maps_to_dependency_missing(self):
        async def go():
            worker = AudioWorker(["/nonexistent/ffmpeg"], output="mp3")
            with pytest.raises(WorkerError) as exc:
                await worker.start()
            assert exc.value.reason == "DEPENDENCY_MISSING"
            with pytest.raises(WorkerError):
                await worker.wait_ready(timeout=1.0)
            await worker.aclose()

        asyncio.run(go())
