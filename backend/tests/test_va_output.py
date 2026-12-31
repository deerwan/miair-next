"""探测解析、选轨、时间轴换算与输出参数单元测试。"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from app.engine.dlna.video_audio import probe as PR
from app.engine.dlna.video_audio import profiles as P
from app.engine.dlna.video_audio.models import (
    INVALID_TRACK,
    NO_AUDIO_TRACK,
    NO_PLAYABLE_AUDIO,
    PROTECTED_CONTENT,
    PlaybackPlan,
    ProbeResult,
    SourceSpec,
    TrackInfo,
    VideoFault,
)
from tests.va_lab.fixtures import ensure_fixtures
from tests.va_lab.origin import FixtureOrigin

FFPROBE = "ffprobe"


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory):
    return ensure_fixtures(tmp_path_factory.mktemp("fixtures"))


def _track(index, *, codec="aac", lang=None, default=False, channels=2, sr=44100, start=0.0, dur=12.0, media_type="audio", protected=False):
    return TrackInfo(
        index=index, codec=codec, profile="LC", channels=channels, sample_rate=sr,
        language=lang, start_s=start, duration_s=dur, is_default=default,
        media_type=media_type, protected=protected,
    )


def _probe(tracks=(), *, duration=12.0, start=0.0, protected=False, declared=None, size=None):
    tracks = tuple(tracks)
    return ProbeResult(
        format_name="mov,mp4,m4a,3gp,3g2,mj2",
        format_start_s=start,
        duration_s=duration,
        size=size,
        tracks=tracks,
        video_count=1,
        audio_count=sum(1 for t in tracks if t.media_type == "audio"),
        protected=protected,
        declared_duration_s=declared,
    )


class TestParseProbeJson:
    def test_fields_and_protected(self):
        raw = json.dumps({
            "format": {"format_name": "mov,mp4", "start_time": "0.0", "duration": "12.042", "size": "202713"},
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "mpeg4", "disposition": {"default": 0}},
                {"index": 1, "codec_type": "audio", "codec_name": "aac", "profile": "LC",
                 "sample_rate": "44100", "channels": 2, "start_time": "0.0", "duration": "12.0",
                 "tags": {"language": "ZHO"}, "disposition": {"default": 1}},
                {"index": 2, "codec_type": "audio", "codec_name": "aac", "profile": "LC",
                 "sample_rate": "44100", "channels": 2, "start_time": "0.0",
                 "tags": {"language": "eng"}},
                {"index": 3, "codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
            ],
        }).encode()
        probe = PR.parse_probe_json(raw, declared_duration=20.0)
        assert probe.format_start_s == 0.0
        assert probe.duration_s == pytest.approx(12.042)
        assert probe.video_count == 1  # 封面不计入视频流
        assert probe.audio_count == 2
        tracks = probe.audio_tracks()
        assert [t.index for t in tracks] == [1, 2]
        assert tracks[0].language == "zho"
        assert tracks[0].is_default is True
        assert tracks[1].start_s == 0.0
        assert tracks[1].channels == 2
        assert probe.protected is False

    def test_duration_fallbacks(self):
        raw = json.dumps({"format": {}, "streams": [
            {"index": 0, "codec_type": "audio", "codec_name": "aac", "duration": "8.5"},
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "duration": "9.75"},
        ]}).encode()
        assert PR.parse_probe_json(raw).duration_s == pytest.approx(9.75)
        # 声明时长作为最后回退
        raw2 = json.dumps({"format": {}, "streams": [
            {"index": 0, "codec_type": "audio", "codec_name": "aac"},
        ]}).encode()
        probe = PR.parse_probe_json(raw2, declared_duration=33.0)
        assert probe.duration_s == 33.0
        assert PR.parse_probe_json(raw2).duration_s is None

    def test_protected_flags(self):
        raw = json.dumps({"format": {}, "streams": [
            {"index": 0, "codec_type": "audio", "codec_name": "aac", "tags": {"encrypted": "1"}},
        ]}).encode()
        assert PR.parse_probe_json(raw).protected is True
        raw = json.dumps({"format": {}, "streams": [
            {"index": 0, "codec_type": "audio", "codec_name": "None"},
        ]}).encode()
        assert PR.parse_probe_json(raw).protected is True
        raw = json.dumps({"format": {}, "streams": [
            {"index": 0, "codec_type": "audio", "codec_name": "aac"},
        ]}).encode()
        assert PR.parse_probe_json(raw).protected is False

    @pytest.mark.parametrize("payload", [
        b"not json", b"[]", b'{"streams": 5}', b'{"streams": [1]}',
        b'{"streams": [{"index": -1, "codec_type": "audio"}]}',
        b'{"streams": [{"index": 0, "codec_type": "audio"}, {"index": 0, "codec_type": "audio"}]}',
        json.dumps({"streams": [{"index": i, "codec_type": "audio"} for i in range(65)]}).encode(),
    ])
    def test_invalid_payload(self, payload):
        with pytest.raises(VideoFault):
            PR.parse_probe_json(payload)

    def test_bad_utf8(self):
        with pytest.raises(VideoFault):
            PR.parse_probe_json(b"\xff\xfe{")


class TestSelectTrack:
    def test_no_audio(self):
        with pytest.raises(VideoFault) as exc:
            PR.select_track(_probe([]))
        assert exc.value.reason == NO_AUDIO_TRACK

    def test_protected_rejected(self):
        probe = _probe([_track(1)], protected=True)
        with pytest.raises(VideoFault) as exc:
            PR.select_track(probe)
        assert exc.value.reason == PROTECTED_CONTENT

    def test_protected_track_rejected(self):
        probe = _probe([_track(1, protected=True)])
        with pytest.raises(VideoFault) as exc:
            PR.select_track(probe)
        assert exc.value.reason == NO_PLAYABLE_AUDIO

    def test_default_preferred_then_language_then_channels(self):
        zh_default = _track(2, lang="zho", default=True)
        zh_plain = _track(3, lang="zho")
        en_67 = _track(4, lang="eng", channels=6)
        probe = _probe([en_67, zh_plain, zh_default])
        assert PR.select_track(probe).index == 2
        # 无 default 时按语言组
        probe2 = _probe([en_67, zh_plain])
        assert PR.select_track(probe2, "zh-CN").index == 3
        assert PR.select_track(probe2, "eng").index == 4
        # 声道数优先于索引 (同语言/默认档次)
        probe3 = _probe([_track(5, lang="zho", channels=6), _track(6, lang="zho", channels=2)])
        assert PR.select_track(probe3).index == 6

    @pytest.mark.parametrize("pref", ["zh", "zho", "chi", "cmn", "zh-cn"])
    def test_chinese_language_aliases(self, pref):
        probe = _probe([_track(1, lang="eng", default=True), _track(2, lang="zho")])
        assert PR.select_track(probe, pref).index == 2

    def test_explicit_index(self):
        probe = _probe([_track(1, lang="eng"), _track(4, lang="zho")])
        assert PR.select_track(probe, explicit_index=1).index == 1
        with pytest.raises(VideoFault) as exc:
            PR.select_track(probe, explicit_index=9)
        assert exc.value.reason == INVALID_TRACK

    def test_resolve_duration_order(self):
        probe = _probe([_track(1, dur=10.0)], duration=12.0)
        track = probe.tracks[0]
        assert PR.resolve_duration(probe, track, 99.0) == 10.0
        probe2 = _probe([_track(1, dur=None)], duration=12.0)
        assert PR.resolve_duration(probe2, probe2.tracks[0], 99.0) == 12.0
        probe3 = _probe([_track(1, dur=None)], duration=None, declared=55.0)
        assert PR.resolve_duration(probe3, probe3.tracks[0], None) == 55.0
        probe4 = _probe([_track(1, dur=None)], duration=None)
        assert PR.resolve_duration(probe4, probe4.tracks[0]) is None


class TestProfiles:
    def test_choose_output_modes(self):
        aac_lc = _track(1, codec="aac")
        aac_he = TrackInfo(1, "aac", "HE-AAC", 2, 44100, None, 0.0, 12.0)
        mp3 = _track(1, codec="mp3")
        deps = P.detect_dependencies()
        expected_adts = "aac_adts" if deps.get("adts_muxer") else "mp3"
        assert P.choose_output(_probe([aac_lc]), aac_lc, "aac_adts") == expected_adts
        assert P.choose_output(_probe([aac_he]), aac_he, "aac_adts") == "mp3"
        assert P.choose_output(_probe([mp3]), mp3, "mp3_copy") == (
            "mp3_copy" if deps.get("mp3_muxer") else "mp3"
        )
        assert P.choose_output(_probe([aac_lc]), aac_lc, "mp3_copy") == "mp3"
        assert P.choose_output(_probe([aac_lc]), aac_lc, "wav_file") == "wav_file"
        assert P.choose_output(_probe([aac_lc]), aac_lc, "auto") == "mp3"
        assert P.choose_output(_probe([aac_lc]), aac_lc, "bogus") == "mp3"

    def test_allowed_modes(self):
        assert P.ALLOWED_MODES == ("mp3", "auto", "aac_adts", "mp3_copy", "wav_file")
        assert P.OUTPUT_SPECS["mp3"] == ("audio/mpeg", ".mp3")
        assert P.OUTPUT_SPECS["aac_adts"] == ("audio/aac", ".aac")
        assert P.OUTPUT_SPECS["wav_file"] == ("audio/wav", ".wav")

    def test_build_plan_delivery_and_mime(self):
        source = SourceSpec.create("http://x/a.mp4", hint="mp4")
        aac = _track(1)
        probe = _probe([aac])
        plan = P.build_plan(source, probe, aac, mode="mp3", offset_s=7.0, seekable=True, duration_s=12.0)
        assert plan.output == "mp3" and plan.delivery == "live_http"
        assert plan.mime == "audio/mpeg" and plan.ext == ".mp3"
        assert plan.offset_s == 7.0 and plan.seekable is True
        wav = P.build_plan(source, probe, aac, mode="wav_file")
        assert wav.output == "wav_file" and wav.delivery == "complete_file"
        assert wav.mime == "audio/wav" and wav.ext == ".wav"

    def test_to_input_time(self):
        track = _track(1, start=1.5)
        probe = _probe([track], start=0.4)
        assert PR.resolve_duration(probe, track) is not None
        assert P.to_input_time(probe, track, 7.0) == pytest.approx(8.1)
        assert P.to_input_time(probe, track, 0.0) == pytest.approx(1.1)
        # 缺失起点按 0 处理
        probe2 = _probe([_track(1, start=None)], start=None)
        assert P.to_input_time(probe2, probe2.tracks[0], 3.0) == pytest.approx(3.0)

    def test_build_ffmpeg_argv(self, fixtures):
        source = SourceSpec.create("http://x/a.mp4", hint="mp4")
        track = _track(1)
        probe = _probe([track])
        plan = P.build_plan(source, probe, track, mode="mp3", offset_s=7.0, seekable=True, duration_s=12.0)
        argv = P.build_ffmpeg_argv("ffmpeg", "http://127.0.0.1:1/in/t", plan, input_offset=7.0)
        assert argv[0] == "ffmpeg"
        assert "-protocol_whitelist" in argv and argv[argv.index("-protocol_whitelist") + 1] == "http,tcp"
        assert argv[argv.index("-f") + 1] == "mov"
        assert argv[argv.index("-ss") + 1] == "7.000000"
        assert argv[argv.index("-map") + 1] == "0:1"
        assert "libmp3lame" in argv
        assert "pipe:1" in argv
        with pytest.raises(ValueError):
            P.build_ffmpeg_argv("ffmpeg", "http://x", plan)
        with pytest.raises(ValueError):
            P.build_ffmpeg_argv("ffmpeg", "http://x", plan, input_offset=-1)

        # offset 0 时不带 -ss
        plan0 = P.build_plan(source, probe, track, mode="mp3", offset_s=0.0)
        argv0 = P.build_ffmpeg_argv("ffmpeg", "http://x", plan0)
        assert "-ss" not in argv0

        # 非法索引
        bad = PlaybackPlan(source=source, track=TrackInfo(-1, "aac", None, 2, 44100, None, 0.0, 1.0),
                           output="mp3", delivery="live_http", offset_s=0.0, duration_s=1.0,
                           seekable=True, mime="audio/mpeg", ext=".mp3")
        with pytest.raises(ValueError):
            P.build_ffmpeg_argv("ffmpeg", "http://x", bad)

        # wav_file 必须给输出路径
        wav_plan = P.build_plan(source, probe, track, mode="wav_file")
        with pytest.raises(ValueError):
            P.build_ffmpeg_argv("ffmpeg", "http://x", wav_plan)
        wav_argv = P.build_ffmpeg_argv("ffmpeg", "http://x", wav_plan, out_path="/tmp/out.wav")
        assert wav_argv[wav_argv.index("-fs") + 1] == str(64 * 1024 * 1024)
        assert wav_argv[-1] == "/tmp/out.wav"

    def test_dependencies(self):
        deps = P.detect_dependencies()
        assert deps["ready"] is True, deps
        assert deps["libmp3lame"] and deps["mov_demuxer"] and deps["mp3_muxer"]
        assert P.dependencies_ready() is True
        assert P.is_output_supported("mp3") is True
        assert P.is_output_supported("unknown") is False


class TestRealProbe:
    def test_probe_fast_and_multi(self, fixtures):
        probe_dirs_before = set(Path(tempfile.gettempdir()).glob("va-probe-*"))

        async def go():
            origin = FixtureOrigin(port=0)
            origin.add_file("fast", fixtures / "fast.mp4")
            origin.add_file("multi", fixtures / "multi.mp4")
            origin.add_file("video-only", fixtures / "video-only.mp4")
            origin.add_file("tail", fixtures / "tail.mp4")
            await origin.start()
            try:
                # 前置索引 MP4
                raw = await PR.run_ffprobe(
                    FFPROBE, f"{origin.base_url}/cases/fast/x.mp4", timeout=8, format_name="mov"
                )
                probe = PR.parse_probe_json(raw)
                assert probe.format_name.startswith("mov")
                assert probe.video_count == 1 and probe.audio_count == 1
                track = PR.select_track(probe)
                assert track.codec == "aac"
                assert probe.duration_s == pytest.approx(12.0, abs=0.5)

                # 双轨: 语言/默认标记
                raw = await PR.run_ffprobe(
                    FFPROBE, f"{origin.base_url}/cases/multi/x.mp4", timeout=8, format_name="mov"
                )
                probe = PR.parse_probe_json(raw)
                assert probe.audio_count == 2
                picked = PR.select_track(probe, "zh")
                assert picked.language == "zho"
                english = PR.select_track(probe, "eng")
                assert english.language == "eng"

                # 纯视频: 无音轨
                raw = await PR.run_ffprobe(
                    FFPROBE, f"{origin.base_url}/cases/video-only/x.mp4", timeout=8, format_name="mov"
                )
                probe = PR.parse_probe_json(raw)
                assert probe.audio_count == 0
                with pytest.raises(VideoFault) as exc:
                    PR.select_track(probe)
                assert exc.value.reason == NO_AUDIO_TRACK

                # 尾索引 MP4: 需 Range 跳转读取 moov
                raw = await PR.run_ffprobe(
                    FFPROBE, f"{origin.base_url}/cases/tail/x.mp4", timeout=8, format_name="mov"
                )
                probe = PR.parse_probe_json(raw)
                assert probe.audio_count == 1
            finally:
                await origin.stop()

        asyncio.run(go())
        assert set(Path(tempfile.gettempdir()).glob("va-probe-*")) == probe_dirs_before

    def test_probe_missing_binary(self, fixtures):
        with pytest.raises(VideoFault) as exc:
            asyncio.run(PR.run_ffprobe("/nonexistent/ffprobe", "http://127.0.0.1:1/x", timeout=2))
        assert exc.value.reason == "DEPENDENCY_MISSING"
