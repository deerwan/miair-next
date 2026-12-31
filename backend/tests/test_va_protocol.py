"""DLNA 协商与事件测试: 能力声明、SOAP Fault、事件分派与动作列表。"""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.engine.const import (
    AVTRANSPORT_URN,
    CONNECTION_MANAGER_URN,
    RENDERING_CONTROL_URN,
    SUPPORTED_PROTOCOLS,
    UPNP_ERROR_ACTION_FAILED,
    UPNP_ERROR_INVALID_ACTION,
    UPNP_ERROR_INVALID_ARGS,
)
from app.engine.dlna.device_server import DeviceServer
from app.engine.dlna.eventing import (
    EventManager,
    build_connection_manager_event,
    build_last_change_event,
    build_rendering_control_event,
)
from app.engine.dlna.renderer import DLNARenderer
from app.engine.dlna.soap_handler import get_sink_protocols, handle_soap_request
from app.engine.dlna.video_audio.profiles import dependencies_ready
from app.engine.dlna.video_audio.service import VideoAudioService
from app.engine.speaker import SpeakerController

UPNP_NS = "urn:schemas-upnp-org:control-1-0"
CTRL_NS = "urn:schemas-upnp-org:control-1-0"


class _FakeSpeaker:
    did = "did-fake"

    def __init__(self):
        self.calls = []

    async def play_url(self, url, audio_id=None):
        self.calls.append(("play", url))
        return True

    async def pause(self):
        self.calls.append(("pause",))
        return True

    async def stop(self):
        self.calls.append(("stop",))
        return True

    async def get_status(self):
        return {"status": 0, "volume": 50}

    async def set_volume(self, volume):
        return True

    async def get_volume(self):
        return 50

    def set_pre_buffer(self, func):
        pass


class _Conf:
    def __init__(self, **kw):
        self.hostname = "127.0.0.1"
        self.dlna_port = 18200
        self.default_cover_url = ""
        self.dlna_video_audio_mode = "mp3"
        self.dlna_video_language = ""
        self.dlna_video_max_sessions = 1
        self.dlna_video_lan_sources = []
        self.dlna_video_audio_enabled = True
        self.dlna_video_advertise = False
        for k, v in kw.items():
            setattr(self, k, v)


def _video_renderer(enabled=True, advertise=False, *, conf=None, speaker=None):
    conf = conf or _Conf(dlna_video_audio_enabled=enabled, dlna_video_advertise=advertise)
    speaker = speaker or _FakeSpeaker()
    renderer = DLNARenderer("udn-lab", "LAB-SILENT", speaker, default_volume=0, config=conf)
    renderer.video_service = VideoAudioService(conf, "127.0.0.1", 18200)
    return renderer


def _fault_code(xml: str) -> int | None:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    node = root.find(f".//{{{UPNP_NS}}}errorCode")
    return int(node.text) if node is not None and node.text else None


async def _call(renderer, urn, action, params):
    return await handle_soap_request(renderer, urn, action, params)


class TestSinkProtocols:
    def test_no_renderer_or_service(self):
        assert "video/mp4" not in get_sink_protocols(None)
        renderer = DLNARenderer("udn-a", "a", _FakeSpeaker())
        assert get_sink_protocols(renderer) == SUPPORTED_PROTOCOLS

    @pytest.mark.skipif(not dependencies_ready(), reason="ffmpeg deps missing")
    def test_switch_combinations(self):
        combos = [
            (False, False, False),
            (False, True, False),
            (True, False, False),
            (True, True, True),
        ]
        for enabled, advertise, expect_video in combos:
            renderer = _video_renderer(enabled=enabled, advertise=advertise)
            sink = get_sink_protocols(renderer)
            assert "audio/mpeg" in sink
            assert ("video/mp4" in sink) is expect_video, (enabled, advertise)
            if expect_video:
                assert sink == SUPPORTED_PROTOCOLS + ",http-get:*:video/mp4:*"

    def test_soap_get_protocol_info_uses_renderer(self):
        renderer = _video_renderer(enabled=False, advertise=True)
        xml, status = asyncio.run(
            _call(renderer, CONNECTION_MANAGER_URN, "GetProtocolInfo", {})
        )
        assert status == 200
        root = ET.fromstring(xml)
        sink = root.find(".//{*}Sink").text
        assert "video/mp4" not in sink
        assert "audio/mpeg" in sink

    @pytest.mark.skipif(not dependencies_ready(), reason="ffmpeg deps missing")
    def test_soap_get_protocol_info_advertises(self):
        renderer = _video_renderer(enabled=True, advertise=True)
        xml, status = asyncio.run(
            _call(renderer, CONNECTION_MANAGER_URN, "GetProtocolInfo", {})
        )
        assert status == 200
        sink = ET.fromstring(xml).find(".//{*}Sink").text
        assert sink.endswith(",http-get:*:video/mp4:*")

    def test_connection_manager_initial_event(self):
        xml = build_connection_manager_event("http-get:*:audio/mpeg:*,http-get:*:video/mp4:*")
        root = ET.fromstring(xml)
        sink = root.find(".//{*}SinkProtocolInfo")
        assert sink.text == "http-get:*:audio/mpeg:*,http-get:*:video/mp4:*"
        assert root.find(".//{*}CurrentConnectionIDs").text == "0"
        assert (root.find(".//{*}SourceProtocolInfo").text or "") == ""


class TestEvents:
    def test_last_change_event_fields(self):
        xml = build_last_change_event(
            transport_state="PLAYING",
            transport_status="OK",
            duration_s=12.0,
            actions="Pause,Stop,Seek,Next",
        )
        root = ET.fromstring(xml)
        inner = root.find(".//{*}LastChange").text
        assert inner.startswith('<Event xmlns="urn:schemas-upnp-org:metadata-1-0/AVT/">')
        assert '<TransportState val="PLAYING"/>' in inner
        assert '<TransportStatus val="OK"/>' in inner
        assert '<CurrentTrackDuration val="00:00:12"/>' in inner
        assert '<CurrentTransportActions val="Pause,Stop,Seek,Next"/>' in inner
        # 转义: LastChange 内层不应成为外层 DOM 元素
        assert root.find(".//{*}TransportState") is None

    def test_last_change_escapes_values(self):
        xml = build_last_change_event(transport_state='A"B', actions="Play<>&")
        root = ET.fromstring(xml)
        inner = root.find(".//{*}LastChange").text
        assert "Play&lt;&gt;&amp;" in inner
        assert 'val="A&quot;B"' in inner
        event = ET.fromstring(inner)
        assert event.find(".//{*}TransportState").get("val") == 'A"B'
        assert event.find(".//{*}CurrentTransportActions").get("val") == "Play<>&"

    def test_rendering_control_event(self):
        xml = build_rendering_control_event(135)
        root = ET.fromstring(xml)
        inner = root.find(".//{*}LastChange").text
        assert "urn:schemas-upnp-org:metadata-1-0/RCS/" in inner
        assert '<Volume channel="Master" val="100"/>' in inner
        inner42 = ET.fromstring(build_rendering_control_event(42)).find(".//{*}LastChange").text
        assert '<Volume channel="Master" val="42"/>' in inner42

    def test_service_dispatch(self):
        class Recording(EventManager):
            def __init__(self):
                super().__init__()
                self.sent = []

            async def _send_notify(self, sub, event_xml):
                self.sent.append((sub.service, sub.sid, event_xml))

        async def go():
            em = Recording()
            av = await em.subscribe("http://192.168.1.5:30000/cb", service="AVTransport")
            rc = await em.subscribe("http://192.168.1.5:30000/cb", service="RenderingControl")
            await em.notify_all("<av/>", service="AVTransport")
            await asyncio.sleep(0.05)
            assert [(s, sid) for s, sid, _ in em.sent] == [("AVTransport", av)]
            await em.notify_all("<rc/>", service="RenderingControl")
            await asyncio.sleep(0.05)
            assert em.sent[-1][0] == "RenderingControl" and em.sent[-1][1] == rc
            assert len(em.sent) == 2
            await em.stop()

        asyncio.run(go())

    def test_notify_state_change_dispatches_both_services(self):
        class Recording(EventManager):
            def __init__(self):
                super().__init__()
                self.sent = []

            async def _send_notify(self, sub, event_xml):
                self.sent.append((sub.service, event_xml))

        async def go():
            renderer = _video_renderer(enabled=False)
            em = Recording()
            await em.subscribe("http://192.168.1.5:30000/cb", service="AVTransport")
            await em.subscribe("http://192.168.1.5:30000/cb", service="RenderingControl")
            renderer.event_manager = em
            renderer.volume = 33
            renderer.transport_state = "PLAYING"
            renderer.transport_status = "OK"
            renderer._media_kind = "video"
            renderer._va_seekable = True
            await renderer.notify_state_change()
            await asyncio.sleep(0.05)
            services = [s for s, _ in em.sent]
            assert sorted(services) == ["AVTransport", "RenderingControl"]
            av_xml = next(x for s, x in em.sent if s == "AVTransport")
            rc_xml = next(x for s, x in em.sent if s == "RenderingControl")
            assert "TransportState" in av_xml and "PLAYING" in av_xml
            assert "CurrentTransportActions" in av_xml and "Seek" in av_xml
            assert "RCS" in rc_xml and 'val="33"' in rc_xml
            await em.stop()

        asyncio.run(go())


class TestSoapFaults:
    def test_instance_id_nonzero(self):
        renderer = DLNARenderer("udn-x", "lab", _FakeSpeaker())
        for service, action in (
            (AVTRANSPORT_URN, "GetTransportInfo"),
            (RENDERING_CONTROL_URN, "GetVolume"),
            (CONNECTION_MANAGER_URN, "GetProtocolInfo"),
        ):
            xml, status = asyncio.run(_call(renderer, service, action, {"InstanceID": "1"}))
            assert status == 500
            assert _fault_code(xml) == 718

    @pytest.mark.parametrize("target", ["abc", "-1", "00:99:00", "1:60:00", "nan", "inf", "", "1.2.3", "1e999"])
    def test_seek_invalid_time_is_402(self, target):
        renderer = DLNARenderer("udn-x", "lab", _FakeSpeaker())
        xml, status = asyncio.run(
            _call(renderer, AVTRANSPORT_URN, "Seek",
                  {"InstanceID": "0", "Unit": "REL_TIME", "Target": target})
        )
        assert status == 500
        assert _fault_code(xml) == UPNP_ERROR_INVALID_ARGS, target

    def test_seek_unsupported_mode_is_402(self):
        renderer = DLNARenderer("udn-x", "lab", _FakeSpeaker())
        xml, status = asyncio.run(
            _call(renderer, AVTRANSPORT_URN, "Seek",
                  {"InstanceID": "0", "Unit": "X_DLNA_REL_TIME", "Target": "00:00:01"})
        )
        assert status == 500 and _fault_code(xml) == UPNP_ERROR_INVALID_ARGS

    def test_unknown_action(self):
        renderer = DLNARenderer("udn-x", "lab", _FakeSpeaker())
        xml, status = asyncio.run(
            _call(renderer, AVTRANSPORT_URN, "Bogus", {"InstanceID": "0"})
        )
        assert status == 500 and _fault_code(xml) == UPNP_ERROR_INVALID_ACTION

    def test_manifest_fault_when_enabled_disabled(self):
        uri = "http://fixture.invalid/live.m3u8"
        enabled = DLNARenderer("udn-x", "lab", _FakeSpeaker())
        enabled.video_service = VideoAudioService(_Conf(), "127.0.0.1", 18200)
        if not enabled.video_service.enabled:
            pytest.skip("ffmpeg deps missing")
        xml, status = asyncio.run(
            _call(enabled, AVTRANSPORT_URN, "SetAVTransportURI",
                  {"InstanceID": "0", "CurrentURI": uri, "CurrentURIMetaData": ""})
        )
        assert status == 500 and _fault_code(xml) == 714
        assert enabled.current_uri == ""

        disabled = DLNARenderer("udn-x", "lab", _FakeSpeaker())
        disabled.video_service = VideoAudioService(
            _Conf(dlna_video_audio_enabled=False), "127.0.0.1", 18200
        )
        xml, status = asyncio.run(
            _call(disabled, AVTRANSPORT_URN, "SetAVTransportURI",
                  {"InstanceID": "0", "CurrentURI": uri, "CurrentURIMetaData": ""})
        )
        assert status == 200 and disabled.current_uri == uri

    def test_legacy_video_set_rejected_without_feature(self):
        renderer = DLNARenderer("udn-x", "lab", _FakeSpeaker())
        renderer.video_service = VideoAudioService(
            _Conf(dlna_video_audio_enabled=False), "127.0.0.1", 18200
        )
        xml, status = asyncio.run(
            _call(renderer, AVTRANSPORT_URN, "SetAVTransportURI",
                  {"InstanceID": "0",
                   "CurrentURI": "http://fixture.invalid/a.mp4?part=1&lab=1",
                   "CurrentURIMetaData": ""})
        )
        assert status == 500 and _fault_code(xml) == UPNP_ERROR_ACTION_FAILED
        assert renderer.current_uri == ""

    def test_set_next_rejects_and_keeps_existing(self):
        calls = []
        renderer = DLNARenderer("udn-x", "lab", _FakeSpeaker())
        renderer.video_service = VideoAudioService(
            _Conf(dlna_video_audio_enabled=False), "127.0.0.1", 18200
        )
        renderer.pre_buffer_func = calls.append
        xml, status = asyncio.run(
            _call(renderer, AVTRANSPORT_URN, "SetNextAVTransportURI",
                  {"InstanceID": "0", "NextURI": "http://fixture.invalid/next.mp3",
                   "NextURIMetaData": ""})
        )
        assert status == 200 and renderer.next_uri.endswith("next.mp3")
        assert calls == ["http://fixture.invalid/next.mp3"]

        xml, status = asyncio.run(
            _call(renderer, AVTRANSPORT_URN, "SetNextAVTransportURI",
                  {"InstanceID": "0", "NextURI": "http://fixture.invalid/v.mp4",
                   "NextURIMetaData": ""})
        )
        assert status == 500 and _fault_code(xml) == UPNP_ERROR_ACTION_FAILED
        assert renderer.next_uri.endswith("next.mp3")
        assert len(calls) == 1

        xml, status = asyncio.run(
            _call(renderer, AVTRANSPORT_URN, "SetNextAVTransportURI",
                  {"InstanceID": "0", "NextURI": "http://fixture.invalid/live.m3u8",
                   "NextURIMetaData": ""})
        )
        assert status == 200
        assert renderer.next_uri.endswith("live.m3u8")
        assert calls[-1] == renderer.next_uri

    def test_seek_video_not_in_transition(self):
        renderer = _video_renderer(enabled=False)
        renderer._media_kind = "video"
        renderer._va_source = object()
        renderer.video_service = None
        renderer.transport_state = "STOPPED"
        xml, status = asyncio.run(
            _call(renderer, AVTRANSPORT_URN, "Pause", {"InstanceID": "0"})
        )
        assert status == 500 and _fault_code(xml) == 701


class TestTransportRaces:
    def test_shutdown_rejects_new_and_slow_control_requests(self):
        async def run():
            server = DeviceServer("127.0.0.1", 0, None)
            r = _video_renderer()
            server.renderers[r.udn] = r

            async def slow_body():
                await server.stop()
                return ""

            request = SimpleNamespace(match_info={"udn": r.udn}, headers={}, text=slow_body)
            assert (await server._handle_control(request)).status == 503
            request.text = AsyncMock()
            assert (await server._handle_control(request)).status == 503
            request.text.assert_not_awaited()
            assert (await server._handle_subscribe(request)).status == 503
        asyncio.run(run())

    @pytest.mark.parametrize("blocked", ["login", "rpc"])
    def test_speaker_takeover_orders_dispatch(self, blocked):
        async def run():
            started, release = asyncio.Event(), asyncio.Event()
            sent = []

            async def login():
                if blocked == "login" and not started.is_set():
                    started.set()
                    await release.wait()

            async def play(device, url):
                sent.append(url)
                if blocked == "rpc" and url == "old":
                    started.set()
                    await release.wait()
                return True

            auth = SimpleNamespace(ensure_login=login, call_api=lambda f, label: f(),
                                   mina_service=SimpleNamespace(play_by_url=play))
            speaker = SpeakerController(SimpleNamespace(device_id="fake", compatibility_mode=True), auth)
            old = asyncio.create_task(speaker.play_url("old"))
            await asyncio.wait_for(started.wait(), timeout=1)
            new = asyncio.create_task(speaker.play_url("new"))
            await asyncio.sleep(0)
            if blocked == "rpc":
                assert sent == ["old"]
            release.set()
            assert await new
            assert await old == (blocked == "rpc")
            assert sent == (["old", "new"] if blocked == "rpc" else ["new"])
        asyncio.run(run())

    @pytest.mark.parametrize("suffix", [
        "music.mp3?sig=" + "q" * 2200, "music.mp3#part", "index.m3u8",
        "dash.mpd", "clip.m4s", "audio.webm",
    ], ids=["signed", "fragment", "hls", "dash", "segment", "webm"])
    def test_disabled_keeps_legacy_uri_rules(self, suffix):
        async def run():
            r = _video_renderer(enabled=False)
            uri = f"https://fixture.invalid/{suffix}"
            assert await r.set_av_transport_uri(uri)
            assert await r.set_next_av_transport_uri(uri)
            assert not r.is_video_media() and r._va_next_source is None
            assert r.get_position_info()["TrackURI"] == r.get_media_info()["NextURI"] == uri
            assert not await r.set_av_transport_uri("https://fixture.invalid/clip.mp4")
            assert r.current_uri == uri
        asyncio.run(run())

    def test_soap_hides_video_sources_and_didl(self):
        async def run():
            r = _video_renderer()
            r._va_start_probe_locked = lambda: None
            url = "https://fixture.invalid/private.mp4?sig=secret-value"
            metadata = f"<item><res>{url}</res></item>"
            await r.set_av_transport_uri(url, metadata)
            await r.set_next_av_transport_uri(url, metadata)
            for action in ("GetPositionInfo", "GetMediaInfo"):
                xml, status = await _call(r, AVTRANSPORT_URN, action, {"InstanceID": "0"})
                assert status == 200 and "secret-value" not in xml and "private.mp4" not in xml
            assert r.current_uri == r.next_uri == url
            await r.set_av_transport_uri("https://fixture.invalid/song.mp3")
            assert r.get_media_info()["CurrentURI"].endswith("song.mp3")
            assert not r.get_media_info()["NextURI"] and not r.get_media_info()["NextURIMetaData"]
        asyncio.run(run())

    @pytest.mark.parametrize("queued", [True, False])
    @pytest.mark.parametrize("automatic", [True, False])
    def test_audio_next_does_not_overwrite_replacement(self, queued, automatic):
        async def run():
            r = _video_renderer()
            r._va_start_probe_locked = lambda: None
            await r.set_av_transport_uri("https://fixture.invalid/a.mp3")
            if queued:
                await r.set_next_av_transport_uri("https://fixture.invalid/b.mp3")
            entered, release = asyncio.Event(), asyncio.Event()

            async def hold_stop():
                entered.set()
                await release.wait()
                return True

            r.speaker.stop = hold_stop
            pending = asyncio.create_task(r.next_track(automatic=automatic))
            await asyncio.wait_for(entered.wait(), 2)
            await r.set_av_transport_uri("https://fixture.invalid/new.mp4")
            release.set()
            await asyncio.wait_for(pending, 2)
            assert r.current_uri.endswith("new.mp4") and r._va_phase == "LOADED"
            assert not r.speaker.calls
            assert bool(r.next_uri) == queued
        asyncio.run(run())

    def test_scheduled_auto_next_checks_media_and_queue(self):
        async def run():
            r = _video_renderer()
            await r.set_av_transport_uri("https://fixture.invalid/a.mp3")
            r.transport_state = "PLAYING"
            r.next_track = AsyncMock()
            delayed = r._auto_next_audio(r._va_generation, r._va_next_revision)
            await r.set_next_av_transport_uri("https://fixture.invalid/b.mp3")
            await delayed
            delayed = r._auto_next_audio(r._va_generation, r._va_next_revision)
            await r.set_av_transport_uri("https://fixture.invalid/c.mp3")
            r.transport_state = "PLAYING"
            await delayed
            r.next_track.assert_not_awaited()
        asyncio.run(run())

    @pytest.mark.parametrize("action", ["pause", "stop", "previous_track"])
    def test_queued_audio_control_cannot_touch_video(self, action):
        async def run():
            r = _video_renderer()
            r._va_start_probe_locked = lambda: None
            await r.set_av_transport_uri("https://fixture.invalid/a.mp3")
            async with r._lock:
                replace = asyncio.create_task(r.set_av_transport_uri("https://fixture.invalid/b.mp4"))
                await asyncio.sleep(0)
                pending = asyncio.create_task(getattr(r, action)())
                await asyncio.sleep(0)
            assert await replace
            assert not await pending
            assert not r.speaker.calls and r._va_phase == "LOADED"
        asyncio.run(run())

    @pytest.mark.parametrize("action", ["seek", "play"])
    def test_video_start_bound_to_original_generation(self, action):
        async def run():
            r = _video_renderer()
            r._va_start_probe_locked = lambda: None
            await r.set_av_transport_uri("https://fixture.invalid/a.mp4")
            r._va_probe = object()
            r._va_seekable = True
            r._va_duration = 120
            r.transport_state = "PLAYING" if action == "seek" else "PAUSED_PLAYBACK"
            r._va_clock.set_frozen(17)
            original = r._va_start_play

            async def replace(*args):
                r.transport_state = "STOPPED"
                await r.set_av_transport_uri("https://fixture.invalid/b.mp4")
                return await original(*args)

            r._va_start_play = replace
            result = await (r.play() if action == "play" else r.seek("REL_TIME", "00:00:23"))
            assert not result and r._va_start_task is None
            assert r.current_uri.endswith("b.mp4") and r._va_clock.committed == 0
        asyncio.run(run())

    @pytest.mark.parametrize("change", ["video", "user", "audio", "unchanged"])
    def test_resume_timer_checks_original_audio(self, change):
        async def run():
            r = _video_renderer()
            r._va_start_probe_locked = lambda: None
            await r.set_av_transport_uri("https://fixture.invalid/a.mp3")
            r.transport_state = "PAUSED_PLAYBACK"
            r.play = AsyncMock()
            server = SimpleNamespace(renderers={r.udn: r}, _resume_tasks={})
            timer = DeviceServer._auto_resume_after_delay(server, r.udn, 0, r, r._va_generation)
            if change == "user":
                r._user_stopped = True
            elif change != "unchanged":
                ext = "mp4" if change == "video" else "mp3"
                await r.set_av_transport_uri(f"https://fixture.invalid/b.{ext}")
                r.transport_state = "PAUSED_PLAYBACK"
            await timer
            assert r.play.await_count == int(change == "unchanged")
        asyncio.run(run())

    @pytest.mark.parametrize("pending", ["duration", "seek", "fallback"])
    def test_audio_seek_interrupted_by_video(self, pending):
        async def run():
            r = _video_renderer()
            await r.set_av_transport_uri("http://fixture.invalid/song.mp3")
            entered, release = asyncio.Event(), asyncio.Event()

            async def delayed(*args):
                entered.set()
                await release.wait()
                if pending == "duration":
                    return 30.0
                return "http://fixture.invalid/seek.mp3" if pending == "seek" else None

            async def send(url, audio_id):
                await r.before_speaker_play(url)
                return True

            r.speaker.play_url = AsyncMock(side_effect=send)
            r._track_duration = 0.0 if pending == "duration" else 30.0
            r.probe_duration_func = delayed
            r.seek_url_func = AsyncMock(side_effect=delayed)
            r._va_start_probe_locked = lambda: None
            task = asyncio.create_task(r.seek("REL_TIME", "00:00:06"))
            await asyncio.wait_for(entered.wait(), 2)
            video = "http://fixture.invalid/clip.mp4"
            await r.set_av_transport_uri(video)
            release.set()
            assert not await asyncio.wait_for(task, 1)
            assert r.is_video_media() and r.current_uri == video
            assert r._accumulated_time == 0 and r._track_duration == 0
            r.speaker.play_url.assert_not_awaited()
            if pending == "duration":
                r.seek_url_func.assert_not_awaited()
            assert await asyncio.wait_for(r.stop(), 1)

        asyncio.run(run())

    @pytest.mark.parametrize("action", ["Stop", "Pause"])
    @pytest.mark.parametrize("failure", [False, TimeoutError()])
    def test_failed_device_control_can_be_retried(self, action, failure):
        async def run():
            r = _video_renderer()
            r._media_kind = "video"
            r._va_source = object()
            r.transport_state = "PLAYING"
            r._va_phase = "STREAMING"
            r._va_device_active = True
            command = AsyncMock(side_effect=[failure, True])
            setattr(r.speaker, action.lower(), command)
            _, status = await _call(r, AVTRANSPORT_URN, action, {"InstanceID": "0"})
            assert status == 500
            assert r._va_device_active
            assert r.transport_status == "ERROR_OCCURRED"
            assert action in r.get_current_transport_actions().split(",")
            _, status = await _call(r, AVTRANSPORT_URN, action, {"InstanceID": "0"})
            assert status == 200 and command.await_count == 2
            assert not r._va_device_active
            assert r.transport_status == "OK"
            assert not r.video_audio_status()["reason"]

        asyncio.run(run())

    def test_repeat_audio_keeps_video_queued(self):
        async def run():
            r = _video_renderer()
            audio, video = "http://fixture.invalid/song.mp3", "http://fixture.invalid/next.mp4"
            await r.set_av_transport_uri(audio)
            await r.set_next_av_transport_uri(video)
            r.play_mode = "REPEAT_ONE"
            r._accumulated_time = 15.0
            r.play = AsyncMock(return_value=True)
            r._va_start_play = AsyncMock(return_value=True)
            r._va_start_probe_locked = lambda: None
            await r.next_track(automatic=True)
            r.play.assert_awaited_once()
            assert r.current_uri == audio and r.next_uri == video
            assert r._accumulated_time == 0
            await r.next_track(automatic=False)
            assert r.current_uri == video and r.is_video_media()
            r._va_start_play.assert_awaited_once_with(0.0, r._va_generation)
            assert not r.next_uri

        asyncio.run(run())


class TestTransportActions:
    def test_video_actions_depend_on_seekable(self):
        renderer = _video_renderer(enabled=False)
        renderer._media_kind = "video"
        renderer._va_seekable = True
        renderer.transport_state = "PLAYING"
        assert renderer.get_current_transport_actions() == "Pause,Stop,Seek,Next"
        renderer._va_seekable = False
        assert renderer.get_current_transport_actions() == "Stop,Next"
        renderer.transport_state = "STOPPED"
        assert renderer.get_current_transport_actions() == "Play"
        renderer._va_seekable = True
        assert renderer.get_current_transport_actions() == "Play,Seek"

    def test_video_scoped_video_state_summary(self):
        renderer = _video_renderer(enabled=False)
        assert renderer.video_audio_status() == {
            "active": False, "phase": "EMPTY", "format": "", "reason": "",
        }
