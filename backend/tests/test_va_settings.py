"""配置、设置 API 与前端可见摘要测试。"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks

from app.api.v1.settings import get_settings_api, save_settings_api
from app.api.v1.speakers import list_speakers
from app.api.v1.ws import _collect_status
from app.engine.config import Config
from app.engine.dlna.video_audio.classify import safe_uri_summary
from app.models.schemas import SettingsPayload


def _config(tmp_path):
    return Config(conf_path=str(tmp_path), hostname="192.168.100.10")


class TestConfigDefaults:
    @pytest.mark.parametrize("bad", ["false", "bad", [], {}, None, 0.5])
    def test_invalid_manual_values_fail_closed(self, tmp_path, bad):
        (tmp_path / "config.json").write_text(json.dumps({
            "dlna_video_audio_enabled": bad, "dlna_video_advertise": bad,
            "dlna_video_max_sessions": bad, "dlna_video_language": {},
        }), encoding="utf-8")
        cfg = Config.load(str(tmp_path))
        assert cfg.dlna_video_audio_enabled is cfg.dlna_video_advertise is False
        assert cfg.dlna_video_max_sessions == 1 and cfg.dlna_video_language == ""

    def test_defaults_off(self, tmp_path):
        cfg = _config(tmp_path)
        assert cfg.dlna_video_audio_enabled is False
        assert cfg.dlna_video_advertise is False
        assert cfg.dlna_video_audio_mode == "mp3"
        assert cfg.dlna_video_language == ""
        assert cfg.dlna_video_max_sessions == 1
        assert cfg.dlna_video_lan_sources == []

    def test_normalization(self, tmp_path):
        cfg = _config(tmp_path)
        cfg.dlna_video_audio_mode = "bogus"
        cfg.dlna_video_max_sessions = 9
        cfg.dlna_video_language = " ZH-CN "
        cfg.dlna_video_lan_sources = [
            "192.168.1.5:8090", "*.local", "http://1.2.3.4/path", "nas.local",
            "[fd00::1]:9000", "bad-port:xx", "nas:²", "1.2.3.4:70000", "", 123,
        ]
        cfg.__post_init__()
        assert cfg.dlna_video_audio_mode == "mp3"
        assert cfg.dlna_video_max_sessions == 4
        assert cfg.dlna_video_language == "zh-cn"
        assert cfg.dlna_video_lan_sources == [
            "192.168.1.5:8090", "nas.local", "[fd00::1]:9000",
        ]
        cfg.dlna_video_max_sessions = 0
        cfg.__post_init__()
        assert cfg.dlna_video_max_sessions == 1

    def test_old_config_loads_with_defaults(self, tmp_path):
        (tmp_path / "config.json").write_text(
            json.dumps({"dlna_port": 8201, "default_volume": 55, "hostname": ""}),
            encoding="utf-8",
        )
        cfg = Config.load(str(tmp_path))
        assert cfg.dlna_port == 8201 and cfg.default_volume == 55
        assert cfg.dlna_video_audio_enabled is False
        assert cfg.dlna_video_advertise is False
        assert cfg.dlna_video_audio_mode == "mp3"
        assert cfg.dlna_video_max_sessions == 1
        assert cfg.dlna_video_lan_sources == []


class TestSchemaValidation:
    @pytest.mark.parametrize("mode", ["mp3", "auto", "aac_adts", "mp3_copy", "wav_file"])
    def test_valid_modes(self, mode):
        p = SettingsPayload(dlna_video_audio_mode=mode)
        assert p.dlna_video_audio_mode == mode

    def test_invalid_mode_rejected(self):
        with pytest.raises(ValueError):
            SettingsPayload(dlna_video_audio_mode="flac")

    @pytest.mark.parametrize("value", [0, 5, -1])
    def test_max_sessions_bounds(self, value):
        with pytest.raises(ValueError):
            SettingsPayload(dlna_video_max_sessions=value)

    def test_language_length(self):
        assert SettingsPayload(dlna_video_language="zh").dlna_video_language == "zh"
        with pytest.raises(ValueError):
            SettingsPayload(dlna_video_language="x" * 17)

    @pytest.mark.parametrize("entries", [
        ["*.local"], ["http://192.168.1.5"], ["192.168.1.5/path"],
        ["192.168.1.5:abc"], ["192.168.1.5:70000"], ["[fd00::1"],
        ["a@b"], [""], ["bad host"], ["192.168.1.5:80@x"],
    ])
    def test_lan_source_invalid(self, entries):
        with pytest.raises(ValueError):
            SettingsPayload(dlna_video_lan_sources=entries)

    def test_lan_source_valid(self):
        p = SettingsPayload(
            dlna_video_lan_sources=["192.168.1.5", "192.168.1.5:8090", "[fd00::1]:9000", "nas.local"]
        )
        assert len(p.dlna_video_lan_sources) == 4

    def test_too_many_lan_sources(self):
        with pytest.raises(ValueError):
            SettingsPayload(dlna_video_lan_sources=[f"10.0.0.{i}" for i in range(17)])


class TestSettingsApi:
    def test_dependency_refresh_replaces_negative_result(self, monkeypatch):
        from app.engine.dlna.video_audio import profiles

        results = iter([{"ready": False}, {"ready": True}])
        monkeypatch.setattr(profiles, "_dependency_cache", None)
        monkeypatch.setattr(profiles, "_probe_dependencies", lambda: next(results))
        assert not profiles.dependencies_ready()
        assert profiles.detect_dependencies(refresh=True)["ready"]
        assert profiles.dependencies_ready()

    def test_dependency_detection_runs_off_event_loop(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        orch = SimpleNamespace(
            airplay_manager=None, airplay2_available=False, airplay2_running=False,
            airplay2_error="", dlna_running=False, renderers=[],
        )
        caller = threading.get_ident()

        def detect(*, refresh):
            assert refresh is True
            assert threading.get_ident() != caller
            return {"ready": True}

        monkeypatch.setattr("app.api.v1.settings.detect_dependencies", detect)
        data = asyncio.run(get_settings_api(orch=orch, config=cfg, refresh_video_dependencies=True))
        assert data["dlna_video_dependencies"]["ready"]

    def test_save_and_reload(self, tmp_path):
        cfg = _config(tmp_path)
        cfg.dlna_port = 8201
        cfg.default_volume = 60
        background = BackgroundTasks()
        restart = AsyncMock()
        result = asyncio.run(save_settings_api(
            SettingsPayload(
                dlna_video_audio_enabled=True,
                dlna_video_advertise=True,
                dlna_video_audio_mode="mp3_copy",
                dlna_video_language="ZHO",
                dlna_video_max_sessions=2,
                dlna_video_lan_sources=["192.168.1.5:8090"],
            ),
            background,
            orch=SimpleNamespace(restart_dlna_services=restart),
            config=cfg,
        ))
        assert result["ok"]
        loaded = Config.load(str(tmp_path))
        assert loaded.dlna_video_audio_enabled is True
        assert loaded.dlna_video_advertise is True
        assert loaded.dlna_video_audio_mode == "mp3_copy"
        assert loaded.dlna_video_language == "zho"
        assert loaded.dlna_video_max_sessions == 2
        assert loaded.dlna_video_lan_sources == ["192.168.1.5:8090"]
        assert loaded.dlna_port == 8201
        assert len(background.tasks) == 1
        assert background.tasks[0].func is restart
        restart.assert_not_awaited()

    def test_explicit_false_can_be_saved(self, tmp_path):
        cfg = _config(tmp_path)
        cfg.dlna_video_audio_enabled = True
        cfg.dlna_video_advertise = True
        background = BackgroundTasks()
        asyncio.run(save_settings_api(
            SettingsPayload(dlna_video_audio_enabled=False, dlna_video_advertise=False),
            background,
            orch=SimpleNamespace(restart_dlna_services=AsyncMock()),
            config=cfg,
        ))
        loaded = Config.load(str(tmp_path))
        assert loaded.dlna_video_audio_enabled is False
        assert loaded.dlna_video_advertise is False

    def test_unspecified_fields_preserved(self, tmp_path):
        cfg = _config(tmp_path)
        cfg.dlna_video_audio_enabled = True
        cfg.dlna_video_audio_mode = "aac_adts"
        asyncio.run(save_settings_api(
            SettingsPayload(default_volume=42),
            BackgroundTasks(),
            orch=SimpleNamespace(restart_dlna_services=AsyncMock()),
            config=cfg,
        ))
        loaded = Config.load(str(tmp_path))
        assert loaded.dlna_video_audio_enabled is True
        assert loaded.dlna_video_audio_mode == "aac_adts"
        assert loaded.default_volume == 42

    def test_get_settings_returns_video_fields_and_deps(self, tmp_path):
        cfg = _config(tmp_path)
        cfg.dlna_video_audio_enabled = True
        orch = SimpleNamespace(
            airplay_manager=None,
            airplay2_available=False,
            airplay2_running=False,
            airplay2_error="",
            dlna_running=False,
            renderers=[],
        )
        data = asyncio.run(get_settings_api(need_device_list=False, orch=orch, config=cfg))
        assert data["dlna_video_audio_enabled"] is True
        assert data["dlna_video_advertise"] is False
        assert data["dlna_video_audio_mode"] == "mp3"
        assert data["dlna_video_language"] == ""
        assert data["dlna_video_max_sessions"] == 1
        assert data["dlna_video_lan_sources"] == []
        deps = data["dlna_video_dependencies"]
        assert set(deps) == {
            "ready", "error", "libmp3lame", "mov_demuxer", "adts_muxer",
            "mp3_muxer", "wav_muxer",
        }
        assert deps["ready"] is True


SECRET_URI = "https://cdn.example/upgcxcode/00/00/secret-media-id.mp4?sign=TOPSECRET&token=abc"


class _VideoStatusMixin:
    transport_state = "PLAYING"
    _track_title = "title"
    _track_artist = "artist"

    def __init__(self, active=True, uri=SECRET_URI):
        self.current_uri = uri
        self._active = active

    def video_audio_status(self):
        return {
            "active": self._active,
            "phase": "STREAMING" if self._active else "EMPTY",
            "format": "mp3" if self._active else "",
            "reason": "",
        }


class _Speaker:
    did = "did-1"
    name = "LAB-SILENT"
    hardware = "L07A"
    enabled = True
    udn = "uuid:1"

    def get_dlna_name(self):
        return "LAB-SILENT"

    def is_compatibility_mode(self):
        return False


def _orch(tmp_path, renderer, speaker=None):
    speaker = speaker or _Speaker()
    cfg = _config(tmp_path)
    return SimpleNamespace(
        speaker_manager=SimpleNamespace(controllers={"did-1": SimpleNamespace(speaker=speaker)}),
        get_renderer_by_did=lambda did: renderer,
        airplay_manager=None,
        config=cfg,
        dlna_running=True,
        renderers=[renderer] if renderer else [],
        get_spotify_receiver=lambda: None,
    )


class TestStatusSanitization:
    def test_speakers_api_masks_video_uri(self, tmp_path):
        renderer = _VideoStatusMixin(active=True)
        info = asyncio.run(list_speakers(orch=_orch(tmp_path, renderer)))
        assert len(info) == 1
        item = info[0]
        assert item["current_uri"] == safe_uri_summary(SECRET_URI)
        assert "TOPSECRET" not in item["current_uri"]
        assert "secret-media-id" not in item["current_uri"]
        assert item["video_audio"] == {
            "active": True, "phase": "STREAMING", "format": "mp3", "reason": "",
        }
        assert "TOPSECRET" not in json.dumps(info)

    def test_speakers_api_keeps_audio_uri(self, tmp_path):
        uri = "http://192.168.1.5:8090/music/song.mp3?sig=abc"
        renderer = _VideoStatusMixin(active=False, uri=uri)
        info = asyncio.run(list_speakers(orch=_orch(tmp_path, renderer)))
        assert info[0]["current_uri"] == uri
        assert info[0]["video_audio"]["active"] is False

    def test_ws_status_masks_video_uri_only(self, tmp_path):
        renderer = _VideoStatusMixin(active=True)
        status = _collect_status(_orch(tmp_path, renderer))
        speaker = status["speakers"][0]
        assert speaker["current_uri"] == safe_uri_summary(SECRET_URI)
        assert "TOPSECRET" not in json.dumps(status)
        assert speaker["video_audio"]["active"] is True
        assert speaker["transport_state"] == "PLAYING"

        audio_uri = "http://192.168.1.5:8090/a.mp3"
        renderer2 = _VideoStatusMixin(active=False, uri=audio_uri)
        status2 = _collect_status(_orch(tmp_path, renderer2))
        assert status2["speakers"][0]["current_uri"] == audio_uri
