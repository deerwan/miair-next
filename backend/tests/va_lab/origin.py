"""断网容器内的本地合成媒体源站与测试传输适配。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from app.engine.net_guard import UnsafeURLError

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


class FixtureOrigin:
    """127.0.0.1 上的只读文件夹具源站, 仅响应登记的 case。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 18080):
        self.host = host
        self.port = port
        self.cases: dict[str, dict] = {}
        self.records: list[dict] = []
        self.app = web.Application()
        self.app.router.add_route("*", "/cases/{case}/{tail:.*}", self._handle)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def add_file(
        self,
        case_id: str,
        path: str | Path,
        *,
        support_range: bool = True,
        etag: str | None = None,
        content_type: str = "video/mp4",
        status: int = 200,
        head_status: int | None = None,
        delay: float = 0.0,
        drop_after: int | None = None,
        bad_content_range: bool = False,
        etag_after: str | None = None,
        etag_change_at: int | None = None,
    ) -> None:
        self.cases[case_id] = {
            "kind": "file",
            "path": str(path),
            "support_range": support_range,
            "etag": etag,
            "content_type": content_type,
            "status": status,
            "head_status": head_status,
            "delay": delay,
            "drop_after": drop_after,
            "bad_content_range": bad_content_range,
            "etag_after": etag_after,
            "etag_change_at": etag_change_at,
            "hits": 0,
        }

    def add_response(
        self,
        case_id: str,
        body: bytes,
        *,
        status: int = 200,
        content_type: str = "text/plain",
        headers: dict | None = None,
    ) -> None:
        self.cases[case_id] = {
            "kind": "static",
            "body": body,
            "status": status,
            "content_type": content_type,
            "headers": headers or {},
            "hits": 0,
        }

    def add_handler(self, case_id: str, handler) -> None:
        self.cases[case_id] = {"kind": "handler", "handler": handler, "hits": 0}

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        case_id = request.match_info["case"]
        case = self.cases.get(case_id)
        if case is None:
            return web.Response(status=404, text="not found")
        case["hits"] += 1
        hit = case["hits"]
        record = {
            "method": request.method,
            "case": case_id,
            "tail": request.match_info.get("tail", ""),
            "query": request.rel_url.raw_query_string,
            "range": request.headers.get("Range"),
            "headers": dict(request.headers),
            "path": request.raw_path,
        }
        self.records.append(record)
        kind = case["kind"]
        if kind == "handler":
            return await case["handler"](request, case, record)
        if kind == "static":
            return web.Response(
                status=case["status"],
                body=case["body"],
                headers={
                    "Content-Type": case["content_type"],
                    **case["headers"],
                },
            )
        return await self._serve_file(request, case, hit)

    async def _serve_file(
        self, request: web.Request, case: dict, hit: int
    ) -> web.StreamResponse:
        head = request.method == "HEAD"
        if head and case["head_status"] is not None:
            return web.Response(status=case["head_status"])
        if case["delay"]:
            await asyncio.sleep(case["delay"])
        status = case["status"]
        if status != 200:
            return web.Response(status=status, text="error")
        path = Path(case["path"])
        total = path.stat().st_size
        etag = case["etag"]
        if case["etag_change_at"] is not None and hit >= case["etag_change_at"]:
            etag = case["etag_after"]
        headers = {
            "Content-Type": case["content_type"],
            "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT",
        }
        if etag:
            headers["ETag"] = etag
        range_header = request.headers.get("Range")
        use_range = False
        start, end = 0, total - 1
        if (
            case["support_range"]
            and range_header
            and request.method in ("GET", "HEAD")
        ):
            match = _RANGE_RE.fullmatch(range_header.strip())
            if match:
                s_text, e_text = match.groups()
                if s_text:
                    start = int(s_text)
                    end = int(e_text) if e_text else total - 1
                elif e_text:
                    suffix = int(e_text)
                    start = max(total - suffix, 0)
                    end = total - 1
                if start > end or start >= total:
                    return web.Response(
                        status=416,
                        headers={"Content-Range": f"bytes */{total}"},
                        text="range",
                    )
                end = min(end, total - 1)
                use_range = True
            elif range_header.startswith("bytes="):
                return web.Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{total}"},
                    text="range",
                )
        if use_range:
            length = end - start + 1
            if case["bad_content_range"]:
                headers["Content-Range"] = f"bytes {start}-{end}/{total + 5}"
            else:
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            headers["Content-Length"] = str(length)
            headers["Accept-Ranges"] = "bytes"
            response = web.StreamResponse(status=206, headers=headers)
        else:
            length = total
            headers["Content-Length"] = str(length)
            if case["support_range"]:
                headers["Accept-Ranges"] = "bytes"
            response = web.StreamResponse(status=200, headers=headers)
        if head:
            # HEAD 不启动正文, 也不触发 drop
            response = web.Response(status=response.status, headers=headers)
            return response
        await response.prepare(request)
        remaining = length
        pos = start
        dropped = False
        try:
            with path.open("rb") as fp:
                if not head:
                    fp.seek(start)
                while remaining > 0:
                    chunk = fp.read(min(65536, remaining))
                    if not chunk:
                        break
                    if case["drop_after"] is not None:
                        allowed = case["drop_after"]
                        if allowed <= 0:
                            dropped = True
                            break
                        chunk = chunk[:allowed]
                        case["drop_after"] -= len(chunk)
                    await response.write(chunk)
                    pos += len(chunk)
                    remaining -= len(chunk)
                    if case["drop_after"] == 0:
                        dropped = True
                        break
            if dropped:
                request.transport.close()
                return response
            await response.write_eof()
        except (ConnectionError, asyncio.CancelledError, RuntimeError):
            pass
        return response

    async def start(self) -> "FixtureOrigin":
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        server = getattr(self._site, "_server", None)
        sockets = getattr(server, "sockets", None) or []
        if sockets and self.port == 0:
            self.port = sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None


class FixtureTransport:
    """将精确登记的测试 URL 映射到本地源站, 拒绝任何未登记目标。"""

    def __init__(
        self,
        origin: FixtureOrigin | None = None,
        base_url: str | None = None,
    ):
        self.origin = origin
        self.base_url = base_url or (origin.base_url if origin is not None else "")
        self.mapping: dict[str, str] = {}
        self.requests: list[dict] = []
        self._session: aiohttp.ClientSession | None = None

    def register(self, source_url: str, case_id: str) -> None:
        self.mapping[source_url] = case_id

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                trust_env=False,
                auto_decompress=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=None, connect=3, sock_read=8),
            )
        return self._session

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        allow_redirects: bool = False,
    ):
        case_id = self.mapping.get(url)
        if case_id is None:
            raise UnsafeURLError("unregistered fixture url")
        parts = urlsplit(url)
        tail = parts.path
        local = f"{self.base_url}/cases/{case_id}{tail}"
        if parts.query:
            local += "?" + parts.query
        self.requests.append(
            {
                "method": method,
                "url": url,
                "local": local,
                "headers": dict(headers or {}),
            }
        )
        session = self._get_session()
        return await session.request(
            method,
            local,
            headers=headers,
            allow_redirects=False,
        )

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
