"""视频投放分类、DIDL 弱提示与请求体嗅探单元测试。"""

from __future__ import annotations

import pytest

from app.engine.dlna.video_audio import classify as C
from app.engine.dlna.video_audio.models import (
    INCOMPLETE_SEGMENT,
    MANIFEST_UNSUPPORTED,
    URL_INVALID,
    URL_TOO_LONG,
)


def _didl(uri: str, *, mime: str = "video/mp4", duration: str = "", upnp_class: str = "object.item.videoItem", extra: str = "") -> str:
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        f'<item id="1" parentID="0" restricted="1"><dc:title>t</dc:title>'
        f'<upnp:class>{upnp_class}</upnp:class>'
        f'<res protocolInfo="http-get:*:{mime}:*" duration="{duration}">{uri}</res>'
        f"{extra}</item></DIDL-Lite>"
    )


class TestClassifyUri:
    def test_mp4_is_video_candidate(self):
        cls = C.classify_uri("http://media.example/a/b.mp4?x=1")
        assert cls.kind == "video_candidate"
        assert cls.hint == "mp4"
        assert cls.ext == ".mp4"

    def test_audio_ext_is_audio(self):
        for ext in ("mp3", "flac", "wav", "m4a", "aac"):
            cls = C.classify_uri(f"http://media.example/song.{ext}")
            assert cls.kind == "audio", ext
            assert cls.hint == "audio"

    def test_video_metadata_on_audio_ext_is_ambiguous(self):
        uri = "http://media.example/song.m4a"
        cls = C.classify_uri(uri, _didl(uri, mime="video/mp4"))
        assert cls.kind == "ambiguous"
        assert cls.has_video_metadata

    def test_audio_declared_on_mp4_stays_video_candidate(self):
        uri = "http://media.example/a.mp4"
        cls = C.classify_uri(uri, _didl(uri, mime="audio/mpeg", upnp_class="object.item.audioItem"))
        assert cls.kind == "video_candidate"

    @pytest.mark.parametrize("uri", [
        "http://media.example/live.m3u8",
        "http://media.example/live.mpd",
    ])
    def test_manifests_rejected(self, uri):
        cls = C.classify_uri(uri)
        assert cls.kind == "manifest"
        assert cls.reason == MANIFEST_UNSUPPORTED

    def test_manifest_mime_rejected(self):
        uri = "http://media.example/stream"
        cls = C.classify_uri(uri, _didl(uri, mime="application/vnd.apple.mpegurl"))
        assert cls.kind == "manifest"

    def test_m4s_segment_rejected(self):
        cls = C.classify_uri("http://media.example/seg-1.m4s")
        assert cls.kind == "invalid"
        assert cls.reason == INCOMPLETE_SEGMENT

    def test_unknown_ext_is_ambiguous(self):
        cls = C.classify_uri("http://media.example/play?id=1")
        assert cls.kind == "ambiguous"
        assert cls.hint == "unknown"

    def test_video_metadata_on_unknown_ext_is_candidate(self):
        uri = "http://media.example/play?id=1"
        cls = C.classify_uri(uri, _didl(uri))
        assert cls.kind == "video_candidate"

    @pytest.mark.parametrize("uri", [
        "",
        "ftp://media.example/a.mp4",
        "file:///etc/passwd",
        "http://user:pw@media.example/a.mp4",
        "http://media.example/a.mp4#frag",
        "http://media.example/a b.mp4",
        "http://media.example/a\\b.mp4",
        "http://media.example/a.mp4\r\nX: 1",
        "http:///nohost.mp4",
        "http://media.example:99999/a.mp4",
    ])
    def test_malformed_uri_rejected(self, uri):
        cls = C.classify_uri(uri)
        assert cls.kind == "invalid"
        assert cls.hint == "blocked"
        assert cls.reason == URL_INVALID

    def test_too_long_uri_rejected(self):
        uri = "http://media.example/" + "a" * 3000 + ".mp4"
        cls = C.classify_uri(uri)
        assert cls.kind == "invalid"
        assert cls.reason == URL_TOO_LONG


class TestDidlHints:
    def test_matching_res_mime_and_duration(self):
        uri = "http://media.example/v.mp4?part=1&lab=1"
        xml = _didl("http://media.example/v.mp4?part=1&amp;lab=1", duration="0:01:30.500")
        hints = C.parse_didl_hints(uri, xml)
        assert hints["declared_mime"] == "video/mp4"
        assert hints["declared_duration_s"] == 90.5
        assert hints["upnp_class"] == "object.item.videoitem"
        assert hints["has_video_metadata"] is True

    def test_nonmatching_res_ignores_mime(self):
        uri = "http://media.example/other.mp4"
        xml = _didl("http://media.example/v.mp4", mime="video/mp4")
        hints = C.parse_didl_hints(uri, xml)
        assert hints["declared_mime"] == ""
        assert hints["declared_duration_s"] is None

    def test_invalid_xml_returns_empty_hints(self):
        hints = C.parse_didl_hints("http://x/y.mp4", "<not xml")
        assert hints == {
            "declared_mime": "",
            "upnp_class": "",
            "declared_duration_s": None,
            "has_video_metadata": False,
        }

    def test_oversize_metadata_ignored(self):
        uri = "http://x/y.mp4"
        huge = "<DIDL-Lite>" + (" " * (65 * 1024)) + "</DIDL-Lite>"
        assert C.parse_didl_hints(uri, huge)["has_video_metadata"] is False

    def test_bad_duration_ignored(self):
        uri = "http://x/y.mp4"
        for dur in ("0:99:00", "1:60:00", "abc", "-1:00", "NaN:00"):
            xml = _didl(uri, duration=dur)
            assert C.parse_didl_hints(uri, xml)["declared_duration_s"] is None, dur


class TestSniff:
    def test_kinds(self):
        assert C.sniff_body_kind(b"") == "empty"
        assert C.sniff_body_kind(b"#EXTM3U\n#EXT-X-VERSION:3\n") == "manifest"
        assert C.sniff_body_kind(b'<?xml version="1.0"?><MPD>') == "manifest"
        assert C.sniff_body_kind(b"<!DOCTYPE html><html>login</html>") == "html"
        assert C.sniff_body_kind(b'{"error":"expired"}') == "json"
        assert C.sniff_body_kind(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32) == "mp4"
        assert C.sniff_body_kind(b"RIFF\x24\x00\x00\x00WAVEfmt ") == "wav"
        assert C.sniff_body_kind(b"ID3\x03\x00") == "mp3"
        assert C.sniff_body_kind(b"\xff\xfb\x90\x00") == "mp3"
        assert C.sniff_body_kind(b"\xff\xf1\x50\x80") == "aac"
        assert C.sniff_body_kind(b"fLaC\x00\x00") == "audio"
        assert C.sniff_body_kind(b"\x1a\x45\xdf\xa3") == "mkv"
        assert C.sniff_body_kind(b"random bytes") == "unknown"

    def test_is_iso_bmff(self):
        good = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 16
        assert C.is_iso_bmff(good) is True
        assert C.is_iso_bmff(b"not a video file at all") is False
        assert C.is_iso_bmff(b"\x00\x00\x00\x04free") is False
        assert C.is_iso_bmff(b"") is False


class TestSafeUriSummary:
    def test_does_not_log_unknown_suffix(self):
        assert "private" not in C.safe_uri_summary("https://cdn.example/file.private")
        assert len(C.safe_uri_summary("https://cdn.example/file." + "a" * 1500)) < 50

    def test_hides_query_and_path_ids(self):
        summary = C.safe_uri_summary(
            "https://cdn.example/upgcxcode/00/00/secret-id.mp4?sign=abcdef&token=xyz"
        )
        assert "secret-id" not in summary
        assert "sign" not in summary and "token" not in summary
        assert "cdn.example" in summary
        assert summary.endswith(".mp4")

    def test_keeps_port_and_handles_garbage(self):
        assert "cdn.example:8443" in C.safe_uri_summary("https://cdn.example:8443/a.m3u8")
        assert C.safe_uri_summary("http://[bad") == "invalid-uri"
