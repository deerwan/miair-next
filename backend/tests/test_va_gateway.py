"""受控源网关测试: IP 策略、逐跳重定向、版本一致性与回环票据。"""

from __future__ import annotations

import asyncio
import socket
import threading
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from app.engine.dlna.video_audio import gateway as G
from app.engine.dlna.video_audio.gateway import (
    SourceGateway,
    SourcePolicy,
    SourceVersion,
    VideoResolver,
    validate_host_resolved,
)
from app.engine.dlna.video_audio.models import (
    ACCESS_DENIED,
    NOT_FOUND,
    SOURCE_CHANGED,
    SOURCE_FORBIDDEN,
    UPSTREAM_ERROR,
    URL_INVALID,
    URL_TOO_LONG,
    SourceSpec,
    VideoFault,
)
from tests.va_lab.origin import FixtureOrigin, FixtureTransport

SRC = "http://fixture.invalid/upgcxcode/00/00/100/100-1-16.mp4?part=1&lab=1"


def _run(coro):
    return asyncio.run(coro)


class TestSourcePolicy:
    def test_loopback_and_special_always_blocked_even_if_listed(self):
        policy = SourcePolicy(["127.0.0.1", "169.254.169.254", "0.0.0.0", "::1", "239.1.1.1"])
        for ip in ("127.0.0.1", "::1", "169.254.169.254", "0.0.0.0", "239.1.1.1", "224.0.0.1"):
            assert policy.ip_blocked(ip, "127.0.0.1", 80) is True, ip

    def test_public_address_allowed(self):
        policy = SourcePolicy([])
        assert policy.ip_blocked("93.184.216.34", "cdn.example", 80) is False
        assert policy.ip_blocked("2606:2800:220:1:248:1893:25c8:1946", "cdn.example", 443) is False

    def test_private_allowed_only_with_explicit_host(self):
        policy = SourcePolicy([])
        assert policy.ip_blocked("192.168.1.5", "192.168.1.5", 8090) is True
        policy = SourcePolicy(["192.168.1.5"])
        assert policy.ip_blocked("192.168.1.5", "192.168.1.5", 8090) is False
        assert policy.ip_blocked("192.168.1.6", "192.168.1.6", 8090) is True
        # 按登记的主机名匹配
        named = SourcePolicy(["nas.local"])
        assert named.ip_blocked("192.168.1.5", "nas.local", 8090) is False
        assert named.ip_blocked("192.168.1.5", "other.local", 8090) is True
        # 端口限定: 只放行登记端口
        policy = SourcePolicy(["192.168.1.5:8090"])
        assert policy.ip_blocked("192.168.1.5", "192.168.1.5", 8090) is False
        assert policy.ip_blocked("192.168.1.5", "192.168.1.5", 8091) is True

    def test_ipv4_mapped_private_blocked(self):
        policy = SourcePolicy([])
        assert policy.ip_blocked("::ffff:192.168.1.5", "nas.local", 80) is True
        assert policy.ip_blocked("::ffff:127.0.0.1", "x", 80) is True

    def test_lan_sources_normalization(self):
        parsed = G._parse_lan_sources([
            " 192.168.1.5:8090 ", "nas.local", "*.local", "http://1.2.3.4", "1.2.3.4/path",
            "[fd00::1]:9000", "bad:port", "1.2.3.4:70000", "",
        ])
        assert parsed == [
            ("192.168.1.5", 8090), ("nas.local", None), ("fd00::1", 9000),
        ]

    def test_structure_errors(self):
        policy = SourcePolicy([])
        with pytest.raises(VideoFault) as exc:
            policy.check_structure("ftp://x/y.mp4")
        assert exc.value.reason == URL_INVALID
        with pytest.raises(VideoFault) as exc:
            policy.check_structure("http://x/" + "a" * 3000)
        assert exc.value.reason == URL_TOO_LONG


class TestDnsGuard:
    @pytest.mark.parametrize("cancel", [False, True])
    def test_resolution_keeps_slot_until_thread_returns(self, monkeypatch, cancel):
        started, release = threading.Event(), threading.Event()
        slots = threading.BoundedSemaphore(1)

        def slow(host, port, *args):
            assert threading.current_thread().name.startswith("video-dns")
            started.set()
            release.wait(3)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        monkeypatch.setattr(G, "_DNS_SLOTS", slots)
        monkeypatch.setattr(G, "_DNS_TIMEOUT_S", 0.1)
        monkeypatch.setattr(socket, "getaddrinfo", slow)

        async def run():
            policy = SourcePolicy([])
            task = asyncio.create_task(validate_host_resolved(policy, "https://fixture.invalid/clip.mp4"))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                if cancel:
                    task.cancel()
                with pytest.raises(asyncio.CancelledError if cancel else VideoFault):
                    await task
                with pytest.raises(OSError, match="busy"):
                    await VideoResolver(policy).resolve("fixture.invalid", 443)
            finally:
                release.set()
            assert await asyncio.to_thread(slots.acquire, True, 2)
            slots.release()
            assert await VideoResolver(policy).resolve("fixture.invalid", 443)
        _run(run())

    @pytest.mark.parametrize("scheme,default", [("http", 80), ("https", 443)])
    def test_implicit_port_must_match_lan_entry(self, scheme, default, monkeypatch):
        host = "192.168.1.5"

        def resolve(name, port, *args):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]

        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        policy = SourcePolicy([f"{host}:8090"])
        for suffix in ("", f":{default}"):
            with pytest.raises(VideoFault) as fault:
                _run(validate_host_resolved(policy, f"{scheme}://{host}{suffix}/video.mp4"))
            assert fault.value.reason == SOURCE_FORBIDDEN
        _run(validate_host_resolved(policy, f"{scheme}://{host}:8090/video.mp4"))
        for allowed in (host, f"{host}:{default}"):
            _run(validate_host_resolved(SourcePolicy([allowed]), f"{scheme}://{host}/video.mp4"))

    def test_long_strong_etag_changes_in_suffix(self):
        def version(suffix):
            etag = '"' + "a" * 140 + suffix + '"'
            response = SimpleNamespace(headers={"ETag": etag, "Content-Length": "100"})
            return SourceGateway._version_from_response(response, status=200)

        ticket = SimpleNamespace(version=None, expected=version("1"))
        SourceGateway._check_version(ticket, version("1"))
        with pytest.raises(VideoFault) as fault:
            SourceGateway._check_version(ticket, version("2"))
        assert fault.value.reason == SOURCE_CHANGED

    def test_resolver_blocks_loopback(self):
        async def go():
            resolver = VideoResolver(SourcePolicy([]))
            with pytest.raises(OSError):
                await resolver.resolve("localhost", 80)
            await resolver.close()

        _run(go())

    def test_resolver_rejects_mixed_dns_results(self, monkeypatch):
        async def go():
            def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
                ]

            monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
            resolver = VideoResolver(SourcePolicy([]))
            with pytest.raises(OSError):
                await resolver.resolve("cdn.example", 80)
            await resolver.close()

        _run(go())

    def test_validate_host_resolved_blocks_mixed(self, monkeypatch):
        def fake_getaddrinfo(host, port, *args, **kwargs):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port)),
            ]

        monkeypatch.setattr(G.socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(VideoFault) as exc:
            _run(validate_host_resolved(SourcePolicy([]), "http://cdn.example/a.mp4"))
        assert exc.value.reason == SOURCE_FORBIDDEN

    def test_validate_host_resolved_accepts_public_only(self, monkeypatch):
        def fake_getaddrinfo(host, port, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        monkeypatch.setattr(G.socket, "getaddrinfo", fake_getaddrinfo)
        _run(validate_host_resolved(SourcePolicy([]), "http://cdn.example/a.mp4"))


class _Harness:
    def __init__(self, origin: FixtureOrigin, transport: FixtureTransport, gw: SourceGateway):
        self.origin = origin
        self.transport = transport
        self.gw = gw

    async def aclose(self):
        await self.gw.shutdown()
        await self.transport.close()
        await self.origin.stop()


async def _harness(tmp_path, registrations, files=None, responses=None, handlers=None):
    origin = FixtureOrigin(port=0)
    for case_id, spec in (files or {}).items():
        origin.add_file(case_id, spec["path"], **{k: v for k, v in spec.items() if k != "path"})
    for case_id, spec in (responses or {}).items():
        origin.add_response(case_id, spec["body"], **{k: v for k, v in spec.items() if k != "body"})
    for case_id, handler in (handlers or {}).items():
        origin.add_handler(case_id, handler)
    await origin.start()
    transport = FixtureTransport(origin)
    for url, case_id in registrations.items():
        transport.register(url, case_id)
    gw = SourceGateway(transport=transport)
    return _Harness(origin, transport, gw)


def _file(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    return p


DATA = bytes(range(256)) * 400  # 102400 字节, 大于首块 64 KiB 预算


class TestGatewayTransport:
    def test_unregistered_url_forbidden(self, tmp_path):
        async def run():
            h = await _harness(tmp_path, {}, files={})
            try:
                with pytest.raises(VideoFault) as exc:
                    await h.gw.peek(
                        SourceSpec.create(SRC),
                        deadline=__import__("time").monotonic() + 5,
                    )
                assert exc.value.reason == SOURCE_FORBIDDEN
            finally:
                await h.aclose()

        _run(run())

    def test_peek_range_and_version(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA)
            h = await _harness(
                tmp_path,
                {SRC: "file"},
                files={"file": {"path": p, "etag": '"v1"', "content_type": "video/mp4"}},
            )
            try:
                deadline = __import__("time").monotonic() + 5
                peek = await h.gw.peek(SourceSpec.create(SRC), deadline=deadline)
                assert peek.status == 206
                assert peek.total == len(DATA)
                assert peek.etag == '"v1"'
                assert len(peek.data) == 64 * 1024
                # 请求应带 0 起始单段 Range 与 identity
                req = h.origin.records[-1]
                assert req["range"] == "bytes=0-65535"
                assert req["headers"].get("Accept-Encoding") == "identity"
                # 读完后上游连接释放, 记录无重复请求
                assert len(h.origin.records) == 1
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_peek_no_range_origin(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA[:1000])
            h = await _harness(
                tmp_path,
                {SRC: "nr"},
                files={"nr": {"path": p, "support_range": False, "etag": '"nr"'}},
            )
            try:
                peek = await h.gw.peek(
                    SourceSpec.create(SRC), deadline=__import__("time").monotonic() + 5
                )
                assert peek.status == 200
                assert peek.total == 1000
                assert peek.data == DATA[:1000]
            finally:
                await h.aclose()

        _run(run(tmp_path))

    @pytest.mark.parametrize("status,reason", [(403, ACCESS_DENIED), (401, ACCESS_DENIED), (410, NOT_FOUND), (404, NOT_FOUND), (500, UPSTREAM_ERROR)])
    def test_peek_status_mapping(self, tmp_path, status, reason):
        async def run():
            h = await _harness(
                tmp_path,
                {SRC: "resp"},
                responses={"resp": {"body": b"error", "status": status, "content_type": "text/plain"}},
            )
            try:
                with pytest.raises(VideoFault) as exc:
                    await h.gw.peek(
                        SourceSpec.create(SRC), deadline=__import__("time").monotonic() + 5
                    )
                assert exc.value.reason == reason
            finally:
                await h.aclose()

        _run(run())

    def test_redirect_followed_and_secured(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA[:2000])
            next_url = "http://fixture.invalid/next.mp4?k=1"

            async def redir(request, case, record):
                return web.Response(status=302, headers={"Location": next_url})

            h = await _harness(
                tmp_path,
                {SRC: "redir", next_url: "file"},
                files={"file": {"path": p, "etag": '"v1"'}},
                handlers={"redir": redir},
            )
            try:
                peek = await h.gw.peek(
                    SourceSpec.create(SRC), deadline=__import__("time").monotonic() + 5
                )
                assert len(peek.data) == 2000
                assert [r["case"] for r in h.origin.records] == ["redir", "file"]
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_https_downgrade_rejected(self, tmp_path):
        async def run(tmp_path):
            https_src = SRC.replace("http://", "https://")
            http_next = "http://fixture.invalid/next.mp4"

            async def redir(request, case, record):
                return web.Response(status=302, headers={"Location": http_next})

            h = await _harness(
                tmp_path,
                {https_src: "redir", http_next: "file"},
                files={"file": {"path": _file(tmp_path, "a.mp4", DATA[:100])}},
                handlers={"redir": redir},
            )
            try:
                with pytest.raises(VideoFault) as exc:
                    await h.gw.peek(
                        SourceSpec.create(https_src), deadline=__import__("time").monotonic() + 5
                    )
                assert exc.value.reason == SOURCE_FORBIDDEN
                # 降级目标未被请求
                assert [r["case"] for r in h.origin.records] == ["redir"]
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_redirect_loop_capped(self, tmp_path):
        async def run(tmp_path):
            async def loop(request, case, record):
                return web.Response(status=302, headers={"Location": SRC})

            h = await _harness(tmp_path, {SRC: "loop"}, handlers={"loop": loop})
            try:
                with pytest.raises(VideoFault) as exc:
                    await h.gw.peek(
                        SourceSpec.create(SRC), deadline=__import__("time").monotonic() + 5
                    )
                assert exc.value.reason == UPSTREAM_ERROR
                assert len(h.origin.records) == G.MAX_REDIRECTS + 1
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_redirect_without_location_rejected(self, tmp_path):
        async def run(tmp_path):
            async def bad(request, case, record):
                return web.Response(status=302)

            h = await _harness(tmp_path, {SRC: "bad"}, handlers={"bad": bad})
            try:
                with pytest.raises(VideoFault) as exc:
                    await h.gw.peek(
                        SourceSpec.create(SRC), deadline=__import__("time").monotonic() + 5
                    )
                assert exc.value.reason == UPSTREAM_ERROR
            finally:
                await h.aclose()

        _run(run(tmp_path))


async def _get(session: aiohttp.ClientSession, method: str, url: str, **kwargs):
    async with session.request(method, url, **kwargs) as resp:
        body = await resp.read()
        return resp.status, dict(resp.headers), body


class TestTickets:
    def _setup(self, tmp_path, files, **ticket_kwargs):
        return _harness(tmp_path, {SRC: "file"}, files=files)

    def test_ticket_get_head_range_and_limits(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA)
            h = await self._setup(
                tmp_path, {"file": {"path": p, "etag": '"v1"', "content_type": "video/mp4"}}
            )
            try:
                now = __import__("time").monotonic()
                tid = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=100,
                        expected=SourceVersion(etag='"v1"', total=len(DATA)),
                    )
                )
                base = f"http://127.0.0.1:{h.gw._port}/in/{tid}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, headers, body = await _get(s, "GET", base)
                    assert status == 200
                    assert body == DATA
                    assert headers.get("Content-Type") == "video/mp4"
                    assert headers.get("Accept-Ranges") == "bytes"
                    # HEAD
                    status, headers, body = await _get(s, "HEAD", base)
                    assert status == 200 and body == b""
                    assert headers.get("Content-Length") == str(len(DATA))
                    # 单段 Range
                    status, headers, body = await _get(s, "GET", base, headers={"Range": "bytes=100-199"})
                    assert status == 206
                    assert headers.get("Content-Range") == f"bytes 100-199/{len(DATA)}"
                    assert body == DATA[100:200]
                    # 后缀 Range
                    status, headers, body = await _get(s, "GET", base, headers={"Range": "bytes=-10"})
                    assert status == 206
                    assert body == DATA[-10:]
                    # 非法/多段 Range
                    for bad in ("bytes=abc", "bytes=5-1", "bytes=0-1,3-4", "items=0-1"):
                        status, _, _ = await _get(s, "GET", base, headers={"Range": bad})
                        assert status == 416, bad
                stats = h.gw.stats(tid)
                assert stats["requests"] >= 6
                assert stats["bytes_read"] >= len(DATA)
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_ticket_range_against_ignore_range_origin(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA[:512])
            h = await self._setup(tmp_path, {"file": {"path": p, "support_range": False}})
            try:
                now = __import__("time").monotonic()
                tid = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=10,
                    )
                )
                base = f"http://127.0.0.1:{h.gw._port}/in/{tid}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, headers, body = await _get(s, "GET", base)
                    assert status == 200 and body == DATA[:512]
                    status, _, _ = await _get(s, "GET", base, headers={"Range": "bytes=200-300"})
                    assert status == 416
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_ticket_version_mismatch_and_midstream_change(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA[:1024])
            h = await self._setup(
                tmp_path, {"file": {"path": p, "etag": '"v2"', "etag_after": '"v3"', "etag_change_at": 2}}
            )
            try:
                now = __import__("time").monotonic()
                # expected etag 不匹配 -> 409
                tid = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=10,
                        expected=SourceVersion(etag='"v1"', total=len(DATA)),
                    )
                )
                base = f"http://127.0.0.1:{h.gw._port}/in/{tid}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, _, _ = await _get(s, "GET", base)
                    assert status == 409
                assert h.gw.ticket(tid) is None

                # 第一次成功, 第二次源变化 -> 409
                h.origin.cases["file"]["etag"] = '"v1"'
                h.origin.cases["file"]["hits"] = 0
                h.origin.cases["file"]["etag_after"] = '"v2"'
                h.origin.cases["file"]["etag_change_at"] = 2
                tid2 = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=10,
                    )
                )
                base2 = f"http://127.0.0.1:{h.gw._port}/in/{tid2}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, _, body = await _get(s, "GET", base2)
                    assert status == 200 and body == DATA[:1024]
                    status, _, _ = await _get(s, "GET", base2)
                    assert status == 409
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_ticket_bad_content_range_total_rejected(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA[:1024])
            h = await self._setup(
                tmp_path, {"file": {"path": p, "bad_content_range": True}}
            )
            try:
                now = __import__("time").monotonic()
                tid = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=10,
                        expected=SourceVersion(total=1024),
                    )
                )
                base = f"http://127.0.0.1:{h.gw._port}/in/{tid}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, _, _ = await _get(s, "GET", base, headers={"Range": "bytes=0-99"})
                    assert status == 409
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_ticket_expiry_request_and_byte_limits(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA[:1024])
            h = await self._setup(tmp_path, {"file": {"path": p}})
            try:
                now = __import__("time").monotonic()
                # 单次请求上限
                tid = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=1,
                    )
                )
                base = f"http://127.0.0.1:{h.gw._port}/in/{tid}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, _, body = await _get(s, "GET", base)
                    assert status == 200 and body == DATA[:1024]
                    status, _, _ = await _get(s, "GET", base)
                    assert status == 404
                # TTL 过期
                tid2 = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=10, ttl=0.05,
                    )
                )
                await asyncio.sleep(0.12)
                base2 = f"http://127.0.0.1:{h.gw._port}/in/{tid2}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, _, _ = await _get(s, "GET", base2)
                    assert status == 404
                # 字节预算: 只读出有限字节后连接中止
                tid3 = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=100, max_requests=10,
                    )
                )
                base3 = f"http://127.0.0.1:{h.gw._port}/in/{tid3}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    async with s.get(base3) as resp:
                        assert resp.status == 200
                        try:
                            got = await resp.read()
                        except (aiohttp.ClientError, asyncio.TimeoutError):
                            got = b""
                        assert len(got) < 1024
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_ticket_close_invalidates(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA[:256])
            h = await self._setup(tmp_path, {"file": {"path": p}})
            try:
                now = __import__("time").monotonic()
                tid = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=10,
                    )
                )
                base = f"http://127.0.0.1:{h.gw._port}/in/{tid}"
                h.gw.close_ticket(tid)
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, _, _ = await _get(s, "GET", base)
                    assert status == 404
                assert h.gw.stats(tid) == {"closed": True}
            finally:
                await h.aclose()

        _run(run(tmp_path))

    def test_ticket_head_upstream_405_is_passed_through(self, tmp_path):
        async def run(tmp_path):
            p = _file(tmp_path, "a.mp4", DATA[:256])
            h = await self._setup(tmp_path, {"file": {"path": p, "head_status": 405}})
            try:
                now = __import__("time").monotonic()
                tid = h.gw.ticket_id_from_url(
                    await h.gw.issue_ticket(
                        SourceSpec.create(SRC), None, deadline=now + 30,
                        max_bytes=10**6, max_requests=10,
                    )
                )
                base = f"http://127.0.0.1:{h.gw._port}/in/{tid}"
                async with aiohttp.ClientSession(trust_env=False) as s:
                    status, _, _ = await _get(s, "HEAD", base)
                    assert status == 405
            finally:
                await h.aclose()

        _run(run(tmp_path))
