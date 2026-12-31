"""受控源访问网关: 逐跳校验、重定向、Range 转发与回环输入票据。

生产环境只用 ``aiohttp`` + 视频路径专用 IP 策略; 测试可注入
``FixtureTransport`` (仅在 tests 中存在) 把精确匹配的测试源映射到本机
源站, 生产代码不会加载它。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import secrets
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver
from yarl import URL

from app.engine.net_guard import UnsafeURLError

from .classify import MAX_URI_LEN, _split_uri
from .models import (
    ACCESS_DENIED,
    NOT_FOUND,
    RANGE_UNSUPPORTED,
    SOURCE_CHANGED,
    SourceVersion,
    SOURCE_FORBIDDEN,
    UPSTREAM_ERROR,
    URL_INVALID,
    URL_TOO_LONG,
    VideoFault,
)

log = logging.getLogger("miair")

MEDIA_UA = "MiAirNext/1.0 (media-gateway)"
MAX_REDIRECTS = 5
_DNS_TIMEOUT_S = 3.0
_DNS_WORKERS = 4
_DNS_POOL = ThreadPoolExecutor(max_workers=_DNS_WORKERS, thread_name_prefix="video-dns")
_DNS_SLOTS = threading.BoundedSemaphore(_DNS_WORKERS)
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_ALLOWED_MIME_PREFIXES = ("audio/", "video/", "application/octet-stream", "application/mp4")
_MAX_RANGE_LEN = 64


def _parse_lan_sources(entries) -> list[tuple[str, int | None]]:
    parsed: list[tuple[str, int | None]] = []
    if not entries:
        return parsed
    if isinstance(entries, str):
        entries = [entries]
    for raw in entries:
        if not isinstance(raw, str):
            continue
        item = raw.strip().lower()
        if not item or any(ch in item for ch in "*? \t\r\n/"):
            continue
        host = item
        port: int | None = None
        if item.startswith("["):
            end = item.find("]")
            if end < 0:
                continue
            host = item[1:end]
            rest = item[end + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                port = int(rest[1:])
            elif rest:
                continue
        elif item.count(":") == 1:
            host, port_text = item.split(":", 1)
            if not port_text.isdigit():
                continue
            port = int(port_text)
        if not host or (port is not None and not 1 <= port <= 65535):
            continue
        parsed.append((host, port))
    return parsed


def _strip_ipv4_mapped(ip: ipaddress._BaseAddress):
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


class SourcePolicy:
    """视频路径目标策略。

    固定禁止回环、链路本地(含云 metadata)、未指定、多播、保留/文档等
    非公网地址; 私网与共享地址仅当管理员在 ``dlna_video_lan_sources``
    中显式登记 host[:port] 时放行。
    """

    def __init__(self, lan_sources=None):
        self.lan_sources = _parse_lan_sources(lan_sources)

    def lan_allowed(self, host: str, port: int | None) -> bool:
        if not host:
            return False
        host_l = host.lower().rstrip(".")
        for allowed_host, allowed_port in self.lan_sources:
            if host_l != allowed_host:
                continue
            if allowed_port is None or allowed_port == port:
                return True
        return False

    def ip_blocked(self, ip_str: str, host: str = "", port: int | None = None) -> bool:
        try:
            ip = _strip_ipv4_mapped(ipaddress.ip_address(ip_str))
        except ValueError:
            return True
        if (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_unspecified
            or ip.is_multicast
            or ip.is_reserved
        ):
            return True
        if getattr(ip, "is_site_local", False):
            return True
        if ip.is_global and not ip.is_private:
            return False
        # 私网/共享/CGNAT/IPv6 ULA 等只允许显式登记的局域网源
        return not self.lan_allowed(host, port)

    def check_structure(self, url: str) -> tuple[str, str, int | None, str]:
        try:
            scheme, host, port, path = _split_uri(url)
        except ValueError as exc:
            reason = str(exc)
            if reason == URL_TOO_LONG:
                raise VideoFault(URL_TOO_LONG) from None
            raise VideoFault(URL_INVALID) from None
        return scheme, host, port, path


async def _resolve_addresses(host: str, port: int, family=socket.AF_UNSPEC):
    # 超时只能取消等待，无法终止 libc 解析。由工作线程的 Future 释放名额，
    # 不让慢 DNS 占满 asyncio 默认线程池，也不积压待执行的解析请求。
    slots = _DNS_SLOTS
    if not slots.acquire(blocking=False):
        raise OSError("video DNS busy")
    try:
        job = _DNS_POOL.submit(socket.getaddrinfo, host, port, family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    except BaseException:
        slots.release()
        raise
    job.add_done_callback(lambda _: slots.release())
    try:
        return await asyncio.wait_for(asyncio.wrap_future(job), timeout=_DNS_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise OSError("video DNS timeout") from None


class VideoResolver(AbstractResolver):
    """aiohttp connector 解析器: 连接时对全部解析结果套用视频 IP 策略。"""

    def __init__(self, policy: SourcePolicy):
        self._policy = policy

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        try:
            infos = await _resolve_addresses(host, port, family)
        except (socket.gaierror, UnicodeError) as exc:
            raise OSError(f"resolve failed: {host}") from exc
        if not infos:
            raise OSError(f"resolve failed: {host}")
        results = []
        for af, socktype, proto, _canon, sockaddr in infos:
            address = sockaddr[0]
            if self._policy.ip_blocked(address, host, port):
                raise OSError(f"blocked target address: {address}")
            results.append(
                {
                    "hostname": host,
                    "host": address,
                    "port": port,
                    "family": af,
                    "proto": proto,
                    "flags": 0,
                }
            )
        return results

    async def close(self) -> None:
        return None


async def validate_host_resolved(policy: SourcePolicy, url: str) -> None:
    """DNS 解析全部结果并按策略校验 (在线程池执行 getaddrinfo)。"""
    scheme, host, port, _path = policy.check_structure(url)
    url_port = port if port is not None else (443 if scheme == "https" else 80)
    try:
        infos = await _resolve_addresses(host, url_port)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise VideoFault(UPSTREAM_ERROR) from exc
    if not infos:
        raise VideoFault(UPSTREAM_ERROR)
    for info in infos:
        address = info[4][0]
        if policy.ip_blocked(address, host, url_port):
            raise VideoFault(SOURCE_FORBIDDEN)


@dataclass
class PeekResult:
    status: int
    content_type: str
    data: bytes
    total: int | None
    etag: str | None
    last_modified: str | None
    content_range: str | None = None


def _strong_etag(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if value.startswith("W/"):
        return None
    return value


def _parse_total_from_content_range(value: str | None) -> int | None:
    if not value:
        return None
    match = re.match(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", value.strip(), re.IGNORECASE)
    if not match:
        return None
    start, end, total = match.groups()
    if total == "*":
        return None
    return int(total)


def _parse_content_range(value: str | None) -> tuple[int, int, int | None] | None:
    if not value:
        return None
    match = re.match(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", value.strip(), re.IGNORECASE)
    if not match:
        return None
    start, end, total = int(match.group(1)), int(match.group(2)), match.group(3)
    if end < start:
        return None
    return start, end, (None if total == "*" else int(total))


@dataclass
class _Ticket:
    ticket_id: str
    source: object
    key: object
    deadline: float
    ttl: float
    max_bytes: int
    max_requests: int
    expected: SourceVersion | None = None
    requests: int = 0
    bytes_read: int = 0
    version: SourceVersion | None = None
    closed: bool = False
    claimed: bool = False
    error: str = ""
    active_responses: set = field(default_factory=set)

    @property
    def expired(self) -> bool:
        return self.closed or time.monotonic() >= self.deadline


class SourceGateway:
    """负责受控源请求与回环输入路由。"""

    def __init__(self, *, config=None, transport=None, hostname: str = "127.0.0.1"):
        self._policy = SourcePolicy(getattr(config, "dlna_video_lan_sources", None))
        self._transport = transport
        self._hostname = hostname
        self._session: aiohttp.ClientSession | None = None
        self._socket_timeout = aiohttp.ClientTimeout(total=None, connect=3.0, sock_connect=3.0, sock_read=8.0)
        self._tickets: dict[str, _Ticket] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._port: int | None = None
        self._closed = False
        self._server_lock = asyncio.Lock()

    # ---- 会话与请求 ----

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._transport is not None:
            raise RuntimeError("transport mode does not use aiohttp session")
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                resolver=VideoResolver(self._policy),
                limit=8,
                ttl_dns_cache=0,
                enable_cleanup_closed=True,
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=self._socket_timeout,
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                headers={},
            )
        return self._session

    async def _open_upstream(
        self, method: str, url: str, headers: dict[str, str], *, deadline: float | None = None
    ):
        """手动逐跳校验并跟随重定向, 返回最终非重定向响应。"""
        current = url
        cur_method = method
        cur_headers = dict(headers)
        for hop in range(MAX_REDIRECTS + 1):
            self._policy.check_structure(current)
            if self._transport is not None:
                try:
                    resp = await self._transport.request(
                        cur_method, current, headers=cur_headers, allow_redirects=False
                    )
                except UnsafeURLError as exc:
                    raise VideoFault(SOURCE_FORBIDDEN) from exc
            else:
                await validate_host_resolved(self._policy, current)
                session = self._ensure_session()
                try:
                    # 签名地址中的转义字符（如 %2F）不能被客户端重新编码。
                    target = URL(current, encoded=current.isascii() and " " not in current)
                    resp = await session.request(
                        cur_method, target, headers=cur_headers, allow_redirects=False
                    )
                except aiohttp.ClientError as exc:
                    raise VideoFault(UPSTREAM_ERROR) from exc
                except asyncio.TimeoutError as exc:
                    raise VideoFault(UPSTREAM_ERROR) from exc
            if deadline is not None and time.monotonic() > deadline:
                resp.release()
                raise VideoFault("PROBE_LIMIT")
            if resp.status in _REDIRECT_CODES:
                location = resp.headers.get("Location")
                resp.release()
                if not location or len(location) > MAX_URI_LEN:
                    raise VideoFault(UPSTREAM_ERROR)
                nxt = urljoin(current, location)
                try:
                    nxt_parts = urlsplit(nxt)
                    cur_parts = urlsplit(current)
                except ValueError:
                    raise VideoFault(URL_INVALID) from None
                if cur_parts.scheme == "https" and nxt_parts.scheme != "https":
                    raise VideoFault(SOURCE_FORBIDDEN)
                if resp.status == 303:
                    cur_method = "GET"
                # 跨源重定向不携带任何认证/自定义头; 本项目只发基础媒体头
                cur_headers = {
                    k: v
                    for k, v in cur_headers.items()
                    if k.lower() not in ("authorization", "cookie", "referer")
                }
                current = nxt
                continue
            return resp
        raise VideoFault(UPSTREAM_ERROR)

    @staticmethod
    def _raise_for_status(status: int) -> None:
        if status in (200, 206):
            return
        if status in (401, 403):
            raise VideoFault(ACCESS_DENIED)
        if status in (404, 410):
            raise VideoFault(NOT_FOUND)
        if status == 416:
            raise VideoFault(RANGE_UNSUPPORTED)
        if 300 <= status < 400:
            raise VideoFault(UPSTREAM_ERROR)
        raise VideoFault(UPSTREAM_ERROR)

    @staticmethod
    def _version_from_response(resp, *, status: int) -> SourceVersion:
        headers = resp.headers
        ctype = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        encoding = (headers.get("Content-Encoding") or "identity").strip().lower()
        total: int | None = None
        if encoding in ("", "identity"):
            if status == 206:
                parsed = _parse_content_range(headers.get("Content-Range"))
                if parsed:
                    total = parsed[2]
            else:
                length = headers.get("Content-Length")
                if length and length.isdigit():
                    total = int(length)
        return SourceVersion(
            etag=_strong_etag(headers.get("ETag")),
            total=total,
            last_modified=(headers.get("Last-Modified") or "")[:64] or None,
        )

    @staticmethod
    def _safe_content_type(value: str | None) -> str:
        ctype = (value or "").split(";", 1)[0].strip().lower()
        if ctype.startswith(_ALLOWED_MIME_PREFIXES):
            return ctype
        return "application/octet-stream"

    # ---- 首块探测 ----

    async def peek(self, source, *, deadline: float, max_bytes: int = 64 * 1024) -> PeekResult:
        url = source.url
        headers = {
            "User-Agent": MEDIA_UA,
            "Accept-Encoding": "identity",
            "Range": f"bytes=0-{max_bytes - 1}",
        }
        resp = await self._open_upstream("GET", url, headers, deadline=deadline)
        try:
            status = resp.status
            self._raise_for_status(status)
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            version = self._version_from_response(resp, status=status)
            data = bytearray()
            try:
                async for chunk in resp.content.iter_chunked(8192):
                    if time.monotonic() > deadline:
                        raise VideoFault("PROBE_LIMIT")
                    remaining = max_bytes - len(data)
                    if remaining <= 0:
                        break
                    data.extend(chunk[:remaining])
            except VideoFault:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise VideoFault(UPSTREAM_ERROR) from exc
            return PeekResult(
                status=status,
                content_type=ctype,
                data=bytes(data),
                total=version.total,
                etag=version.etag,
                last_modified=version.last_modified,
                content_range=resp.headers.get("Content-Range"),
            )
        finally:
            resp.close()

    # ---- 回环输入票据 ----

    async def ensure_server(self) -> int:
        if self._transport is not None and self._port is not None:
            return self._port
        async with self._server_lock:
            if self._port is not None:
                return self._port
            app = web.Application()
            app.router.add_route("*", "/in/{ticket}", self._handle_ticket)
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            server = getattr(site, "_server", None)
            sockets = getattr(server, "sockets", None) or []
            if not sockets:
                await runner.cleanup()
                raise VideoFault(UPSTREAM_ERROR)
            self._runner = runner
            self._site = site
            self._port = sockets[0].getsockname()[1]
            return self._port

    async def issue_ticket(
        self,
        source,
        key,
        *,
        deadline: float,
        max_bytes: int,
        max_requests: int,
        ttl: float | None = None,
        expected: SourceVersion | None = None,
    ) -> str:
        port = await self.ensure_server()
        ticket_id = secrets.token_urlsafe(24)
        now = time.monotonic()
        expires = deadline
        if ttl is not None:
            expires = min(expires, now + ttl)
        self._tickets[ticket_id] = _Ticket(
            ticket_id=ticket_id,
            source=source,
            key=key,
            deadline=expires,
            ttl=expires - now,
            max_bytes=max_bytes,
            max_requests=max_requests,
            expected=expected,
        )
        return f"http://127.0.0.1:{port}/in/{ticket_id}"

    def ticket(self, ticket_id: str) -> _Ticket | None:
        return self._tickets.get(ticket_id)

    def ticket_id_from_url(self, url: str) -> str:
        marker = "/in/"
        idx = url.find(marker)
        return url[idx + len(marker) :] if idx >= 0 else ""

    def close_ticket(self, ticket_id: str, reason: str = "closed") -> None:
        ticket = self._tickets.pop(ticket_id, None)
        if ticket is None:
            return
        ticket.closed = True
        ticket.error = ticket.error or reason
        for resp in list(ticket.active_responses):
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def stats(self, ticket_id: str) -> dict:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            return {"closed": True}
        return {
            "requests": ticket.requests,
            "bytes_read": ticket.bytes_read,
            "max_requests": ticket.max_requests,
            "max_bytes": ticket.max_bytes,
            "error": ticket.error,
        }

    def _ticket_error_status(self, fault: VideoFault) -> int:
        reason = fault.reason
        if reason == NOT_FOUND:
            return 404
        if reason == ACCESS_DENIED:
            return 403
        if reason in (RANGE_UNSUPPORTED, URL_TOO_LONG, URL_INVALID, SOURCE_FORBIDDEN):
            return 416
        if reason == SOURCE_CHANGED:
            return 409
        return 502

    async def _handle_ticket(self, request: web.Request) -> web.StreamResponse:
        ticket_id = request.match_info.get("ticket", "")
        ticket = self._tickets.get(ticket_id)
        if ticket is None or ticket.expired:
            return web.Response(status=404, text="Not Found")
        if request.method not in ("GET", "HEAD"):
            return web.Response(status=405, text="Method Not Allowed")
        try:
            ticket.requests += 1
            if ticket.requests > ticket.max_requests:
                ticket.error = ticket.error or "too_many_requests"
                return web.Response(status=404, text="Not Found")
            if ticket.bytes_read >= ticket.max_bytes and request.method == "GET":
                ticket.error = ticket.error or "budget_exhausted"
                return web.Response(status=416, text="Range Not Satisfiable")
            if request.method == "HEAD":
                return await self._handle_ticket_head(request, ticket)
            return await self._handle_ticket_get(request, ticket)
        except VideoFault as fault:
            ticket.error = ticket.error or fault.reason
            status = self._ticket_error_status(fault)
            if fault.reason in (SOURCE_CHANGED,):
                self.close_ticket(ticket_id, fault.reason)
            headers = {}
            if fault.reason == RANGE_UNSUPPORTED and ticket.version and ticket.version.total:
                headers["Content-Range"] = f"bytes */{ticket.version.total}"
            return web.Response(status=status, headers=headers, text="Unavailable")
        except (ConnectionResetError, asyncio.CancelledError):
            ticket.error = ticket.error or "downstream_closed"
            raise
        except Exception:  # noqa: BLE001
            ticket.error = ticket.error or "gateway_error"
            log.warning("视频音频输入网关处理失败", exc_info=False)
            return web.Response(status=502, text="Bad Gateway")

    async def _handle_ticket_head(self, request: web.Request, ticket: _Ticket) -> web.StreamResponse:
        headers = {"User-Agent": MEDIA_UA, "Accept-Encoding": "identity"}
        resp = await self._open_upstream("HEAD", ticket.source.url, headers, deadline=ticket.deadline)
        try:
            status = resp.status
            if status in (405, 501):
                return web.Response(status=status, text="Unavailable")
            self._raise_for_status(status)
            version = self._version_from_response(resp, status=status)
            self._check_version(ticket, version)
            out = {"Content-Type": self._safe_content_type(resp.headers.get("Content-Type"))}
            if version.total is not None:
                out["Content-Length"] = str(version.total)
            if (resp.headers.get("Accept-Ranges") or "").lower() == "bytes":
                out["Accept-Ranges"] = "bytes"
            response = web.StreamResponse(status=status, headers=out)
            await response.prepare(request)
            return response
        finally:
            resp.release()

    @staticmethod
    def _check_version(ticket: _Ticket, version: SourceVersion) -> None:
        if ticket.version is None:
            ticket.version = version
        elif not ticket.version.matches(version):
            raise VideoFault(SOURCE_CHANGED)
        if ticket.expected is not None and not ticket.expected.matches(version):
            raise VideoFault(SOURCE_CHANGED)

    async def _handle_ticket_get(self, request: web.Request, ticket: _Ticket) -> web.StreamResponse:
        raw_range = request.headers.get("Range")
        rng = None
        if raw_range is not None:
            if len(raw_range) > _MAX_RANGE_LEN:
                return web.Response(status=416, text="Range Not Satisfiable")
            rng = self._parse_range(raw_range)
            if rng is False:
                return web.Response(status=416, text="Range Not Satisfiable")
        headers = {"User-Agent": MEDIA_UA, "Accept-Encoding": "identity"}
        if raw_range:
            headers["Range"] = raw_range
        resp = await self._open_upstream("GET", ticket.source.url, headers, deadline=ticket.deadline)
        upstream_ok = False
        try:
            ticket.active_responses.add(resp)
            status = resp.status
            if status == 416:
                raise VideoFault(RANGE_UNSUPPORTED)
            self._raise_for_status(status)
            version = self._version_from_response(resp, status=status)
            self._check_version(ticket, version)

            content_range = resp.headers.get("Content-Range")
            out_status = 200
            out_headers: dict[str, str] = {
                "Content-Type": self._safe_content_type(resp.headers.get("Content-Type")),
                "Cache-Control": "no-store",
            }
            if status == 206:
                parsed_cr = _parse_content_range(content_range)
                if parsed_cr is None:
                    raise VideoFault(RANGE_UNSUPPORTED)
                c_start, c_end, c_total = parsed_cr
                if version.total is not None and version.total != c_total and c_total is not None:
                    raise VideoFault(SOURCE_CHANGED)
                if rng and rng is not True:
                    r_start, r_end = rng
                    if c_start != r_start:
                        raise VideoFault(RANGE_UNSUPPORTED)
                    if r_end is not None and c_end != r_end:
                        # 服务端可能按文件尾截断, 只允许 c_end <= r_end
                        if c_end > r_end:
                            raise VideoFault(RANGE_UNSUPPORTED)
                if c_total is not None and c_end >= c_total:
                    raise VideoFault(RANGE_UNSUPPORTED)
                out_status = 206
                out_headers["Content-Range"] = f"bytes {c_start}-{c_end}/{c_total if c_total is not None else '*'}"
                out_headers["Content-Length"] = str(c_end - c_start + 1)
                out_headers["Accept-Ranges"] = "bytes"
            else:
                # 200: 只允许从 0 开始的读取, 非零起点/后缀不得冒充偏移
                if rng is True or (isinstance(rng, tuple) and rng[0] > 0):
                    raise VideoFault(RANGE_UNSUPPORTED)
                length = resp.headers.get("Content-Length")
                if length and length.isdigit() and (resp.headers.get("Content-Encoding") or "identity") in ("", "identity"):
                    out_headers["Content-Length"] = length
                if (resp.headers.get("Accept-Ranges") or "").lower() == "bytes":
                    out_headers["Accept-Ranges"] = "bytes"

            response = web.StreamResponse(status=out_status, headers=out_headers)
            await response.prepare(request)
            upstream_ok = True
            try:
                async for chunk in resp.content.iter_chunked(65536):
                    if ticket.closed or ticket.expired:
                        raise asyncio.CancelledError()
                    if time.monotonic() > ticket.deadline:
                        ticket.error = ticket.error or "deadline"
                        raise asyncio.CancelledError()
                    if ticket.bytes_read + len(chunk) > ticket.max_bytes:
                        ticket.error = ticket.error or "budget_exhausted"
                        raise asyncio.CancelledError()
                    ticket.bytes_read += len(chunk)
                    await response.write(chunk)
                await response.write_eof()
                return response
            except (ConnectionError, aiohttp.ClientError, asyncio.TimeoutError):
                ticket.error = ticket.error or "stream_error"
                response.force_close()
                return response
            except asyncio.CancelledError:
                # 下游断开、预算/期限中止: 关闭连接避免客户端等待未写完的 Content-Length
                response.force_close()
                return response
        finally:
            ticket.active_responses.discard(resp)
            try:
                if not upstream_ok:
                    resp.release()
                else:
                    resp.close()
            except Exception:  # noqa: BLE001
                pass
            if ticket.closed or ticket.requests > ticket.max_requests:
                pass

    @staticmethod
    def _parse_range(value: str):
        """解析单段 Range。返回 (start, end|None) / True(后缀或无效按非法) / False(语法非法)。"""
        value = value.strip()
        if not value.lower().startswith("bytes="):
            return False
        spec = value[6:].strip()
        if not spec or "," in spec:
            return False
        match = re.fullmatch(r"(\d*)-(\d*)", spec)
        if not match:
            return False
        start_s, end_s = match.groups()
        if not start_s and not end_s:
            return False
        try:
            if start_s:
                start = int(start_s)
                if start < 0:
                    return False
                if end_s:
                    end = int(end_s)
                    if end < start:
                        return False
                    return (start, end)
                return (start, None)
            suffix = int(end_s)
            if suffix <= 0:
                return False
            return True
        except ValueError:
            return False

    # ---- 关闭 ----

    async def shutdown(self) -> None:
        self._closed = True
        for ticket_id in list(self._tickets):
            self.close_ticket(ticket_id, "shutdown")
        if self._site is not None:
            try:
                await self._site.stop()
            except Exception:  # noqa: BLE001
                pass
            self._site = None
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:  # noqa: BLE001
                pass
            self._runner = None
        self._port = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
