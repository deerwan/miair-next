"""音箱侧 HTTP 输出: 实时音频流 (未知长度) 与已完成音频文件。"""

from __future__ import annotations

import asyncio
import re

from aiohttp import web

WRITE_TIMEOUT_S = 10.0


async def handle_video_audio(request: web.Request, service) -> web.StreamResponse:
    token = request.match_info.get("token", "")
    filename = request.match_info.get("filename", "")
    lease = service.lookup_token(token, filename)
    if lease is None:
        return web.Response(status=404, text="Not Found")
    if request.method == "HEAD":
        return await _head(request, lease)
    if lease.plan.delivery == "complete_file":
        return await _serve_file(request, lease)
    return await _serve_live(request, lease)


async def _head(request: web.Request, lease) -> web.StreamResponse:
    headers = {
        "Content-Type": lease.plan.mime,
        "Cache-Control": "no-store",
    }
    if lease.plan.delivery == "complete_file":
        headers["Content-Length"] = str(lease.file_size or 0)
        headers["Accept-Ranges"] = "bytes"
    else:
        # 实时流未知长度: 不假设 / 不声明 Content-Length
        headers["Accept-Ranges"] = "none"
    return web.Response(status=200, headers=headers)


def _parse_file_range(raw: str, total: int):
    """返回 (start, end) / None(忽略 Range) / False(416)。"""
    if not raw or len(raw) > 128:
        return None
    value = raw.strip()
    if not value.lower().startswith("bytes="):
        return False
    spec = value[6:].strip()
    if "," in spec:
        return None  # 多段整体忽略, 按 200 返回完整文件
    match = re.fullmatch(r"(\d*)-(\d*)", spec)
    if not match:
        return False
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return False
    try:
        if start_s:
            start = int(start_s)
            end = int(end_s) if end_s else total - 1
            if end < start:
                return False
        else:
            suffix = int(end_s)
            if suffix <= 0:
                return False
            start = max(total - suffix, 0)
            end = total - 1
    except ValueError:
        return False
    if start >= total:
        return False
    end = min(end, total - 1)
    return start, end


def _read_file_chunk(path: str, pos: int, size: int) -> bytes:
    with open(path, "rb") as fp:
        fp.seek(pos)
        return fp.read(size)


async def _serve_file(request: web.Request, lease) -> web.StreamResponse:
    # 仅在请求可实际读取文件时登记 reader。416 不应消耗播放会话的完成事件。
    size = lease.file_size
    if not size or not lease.file_path:
        return web.Response(status=404, text="Not Found")
    raw_range = request.headers.get("Range")
    parsed = _parse_file_range(raw_range, size) if raw_range else None
    if parsed is False:
        return web.Response(
            status=416,
            headers={"Content-Range": f"bytes */{size}"},
            text="Range Not Satisfiable",
        )
    if not lease.claim_reader():
        return web.Response(status=503, text="Busy")
    ok = False
    try:
        if parsed is None:
            start, end = 0, size - 1
            status = 200
        else:
            start, end = parsed
            status = 206
        length = end - start + 1
        headers = {
            "Content-Type": lease.plan.mime,
            "Cache-Control": "no-store",
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)
        pos = start
        remaining = length
        try:
            while remaining > 0 and not lease.closed:
                chunk = await asyncio.to_thread(
                    _read_file_chunk, lease.file_path, pos, min(65536, remaining)
                )
                if not chunk:
                    break
                await asyncio.wait_for(response.write(chunk), timeout=WRITE_TIMEOUT_S)
                lease.note_body_written(len(chunk))
                pos += len(chunk)
                remaining -= len(chunk)
            if remaining == 0:
                await response.write_eof()
                ok = True
        except (asyncio.CancelledError, asyncio.TimeoutError, ConnectionError):
            ok = False
        except Exception:  # noqa: BLE001
            ok = False
        lease.note_http_finished(ok)
        return response
    except asyncio.CancelledError:
        lease.note_http_finished(False)
        raise
    finally:
        if not lease.http_finished:
            lease.note_http_finished(False)
        lease.release_reader()
        cb = lease.on_reader_closed
        if cb is not None and not lease.closed:
            try:
                cb(lease)
            except Exception:  # noqa: BLE001
                pass


async def _serve_live(request: web.Request, lease) -> web.StreamResponse:
    if not lease.claim_reader():
        return web.Response(status=409, text="Conflict")
    ok = False
    try:
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": lease.plan.mime,
                "Cache-Control": "no-store",
                "Accept-Ranges": "none",
            },
        )
        await response.prepare(request)
        try:
            async for block in lease.blocks():
                if lease.closed:
                    break
                try:
                    await asyncio.wait_for(response.write(block), timeout=WRITE_TIMEOUT_S)
                except asyncio.TimeoutError:
                    break
                lease.note_body_written(len(block))
            else:
                if lease.worker.verify_successful_eof():
                    await response.write_eof()
                    ok = True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            ok = False
        lease.note_http_finished(ok)
        return response
    except asyncio.CancelledError:
        lease.note_http_finished(False)
        raise
    finally:
        if not lease.http_finished:
            lease.note_http_finished(False)
        lease.release_reader()
        cb = lease.on_reader_closed
        if cb is not None and not lease.closed:
            try:
                cb(lease)
            except Exception:  # noqa: BLE001
                pass
