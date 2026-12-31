"""断网容器内的无声联调测试入口: 假源站 + 真实 SOAP 路由 + 控制页 (Unix socket)。

仅用于隔离容器 (--network none)。不实例化 Orchestrator, 不访问真实账号/音箱/外网。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import signal
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from app.engine.config import Speaker
from app.engine.dlna.device_server import DeviceServer
from app.engine.dlna.renderer import DLNARenderer
from tests.va_lab import smoke
from tests.va_lab.fake_speaker import BYTES_PER_SECOND, WINDOW_BYTES, FakeSpeaker
from tests.va_lab.fixtures import ensure_fixtures
from tests.va_lab.origin import FixtureOrigin, FixtureTransport

LAB_DIR = Path(os.environ.get("VA_LAB_DIR", "/lab"))
FIXTURES_DIR = Path(os.environ.get("VA_FIXTURES_DIR", str(LAB_DIR / "fixtures")))
CONTROL_SOCKET = Path(os.environ.get("VA_CONTROL_SOCKET", str(LAB_DIR / "control.sock")))
DATA_DIR = Path(os.environ.get("MIAIR_DATA", str(LAB_DIR / "empty-data")))

HOST = "127.0.0.1"
DLNA_PORT = 18200
ORIGIN_PORT = 18080
CONTROL_HOST = "127.0.0.1:18300"
ALLOWED_HOSTS = {CONTROL_HOST, "localhost:18300"}
ALLOWED_ORIGINS = {f"http://{CONTROL_HOST}", "http://localhost:18300"}

SOURCE = smoke.SOURCE
NO_AUDIO_SOURCE = smoke.NO_AUDIO_SOURCE
NEXT_SOURCE = "http://fixture.invalid/upgcxcode/00/00/102/102-1-16.mp4?part=1&lab=1"
CASE_BY_URL = {SOURCE: "fast", NO_AUDIO_SOURCE: "video-only", NEXT_SOURCE: "multi"}

MAX_SEEK_SECONDS = 12

ACTION_LABELS = (
    ("load_audio", "加载含音轨 MP4"),
    ("load_video_only", "无音轨"),
    ("play", "播放"),
    ("pause", "暂停"),
    ("seek", "跳到 7 秒"),
    ("set_next", "设下一首"),
    ("next", "下一首"),
    ("stop", "停止"),
    ("accept_no_pull", "模拟受理不拉流"),
)
ACTIONS = {name for name, _ in ACTION_LABELS}

_SENTINEL_HITS: list[str] = []
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sanitize(text, limit: int = 160) -> str:
    value = _URL_RE.sub("[url]", str(text or ""))
    value = _CTRL_RE.sub(" ", value)
    value = " ".join(value.split())
    return value[:limit]


def _assert_safe_environment() -> None:
    """断网且无音频设备的容器断言; 不满足立即终止。"""
    names = [name for _index, name in socket.if_nameindex()]
    if names != ["lo"]:
        raise SystemExit(f"拒绝启动: 仅允许 lo 接口, 实际 {names!r}")
    forbidden = (
        "/dev/snd",
        "/var/run/docker.sock",
        "/run/docker.sock",
        "/run/pulse/native",
        "/tmp/pulse-socket",
    )
    present = [path for path in forbidden if Path(path).exists()]
    if present:
        raise SystemExit(f"拒绝启动: 存在禁用设备或 socket {present!r}")
    if DATA_DIR.exists():
        if not DATA_DIR.is_dir():
            raise SystemExit("拒绝启动: 测试数据路径不是目录")
        if any(DATA_DIR.iterdir()):
            raise SystemExit("拒绝启动: 测试数据目录必须为空")


def _install_sentinels() -> None:
    """真实云控与设备接口替换为抛错哨兵, 调用即计数失败。"""
    from app.engine.auth import AuthManager
    from app.engine.speaker import SpeakerController

    async def _trip(*_args, **_kwargs):
        _SENTINEL_HITS.append("forbidden")
        raise RuntimeError("production path is forbidden in the silent lab")

    AuthManager.ensure_login = _trip  # type: ignore[assignment]
    AuthManager.call_api = _trip  # type: ignore[assignment]
    SpeakerController.play_url = _trip  # type: ignore[assignment]
    SpeakerController.pause = _trip  # type: ignore[assignment]
    SpeakerController.stop = _trip  # type: ignore[assignment]


def _child_process_count() -> int:
    pid = os.getpid()
    children = 0
    try:
        raw = Path(f"/proc/{pid}/task/{pid}/children").read_text()
        children = len(raw.split())
    except OSError:
        children = 0
    return 1 + children


def _audio_path_count() -> int:
    """统计 /proc 中仍存在的 audio* 子进程 (仅统计, 不干预)。"""
    count = 0
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                comm = (entry / "comm").read_text().strip()
            except OSError:
                continue
            if comm in ("ffmpeg", "ffprobe"):
                count += 1
    except OSError:
        pass
    return count


class Lab:
    def __init__(self, fixtures_dir: Path):
        self.fixtures_dir = fixtures_dir
        self.origin: FixtureOrigin | None = None
        self.transport: FixtureTransport | None = None
        self.server: DeviceServer | None = None
        self.renderer: DLNARenderer | None = None
        self.fake: FakeSpeaker | None = None
        self.token = secrets.token_urlsafe(24)
        self.smoke_status = "pending"
        self.smoke_error = ""
        self.smoke_summary = ""
        self.last_result: dict = {}
        self.action_lock = asyncio.Lock()
        self.control_runner: web.AppRunner | None = None
        self.control_site: web.UnixSite | None = None

    async def start(self) -> None:
        self.origin = FixtureOrigin(port=ORIGIN_PORT)
        self.origin.add_file("fast", self.fixtures_dir / "fast.mp4", etag='"fast-v1"')
        self.origin.add_file("tail", self.fixtures_dir / "tail.mp4", etag='"tail-v1"')
        self.origin.add_file(
            "video-only", self.fixtures_dir / "video-only.mp4", etag='"vo-v1"'
        )
        self.origin.add_file("multi", self.fixtures_dir / "multi.mp4", etag='"multi-v1"')
        self.origin.add_file(
            "quiet", self.fixtures_dir / "quiet.mp4", etag='"quiet-v1"'
        )
        self.origin.add_file(
            "only-audio", self.fixtures_dir / "only-audio.mp4", etag='"oa-v1"'
        )
        self.origin.add_file(
            "padded", self.fixtures_dir / "padded.mp4", etag='"pad-v1"'
        )
        self.origin.add_file(
            "fast-norange",
            self.fixtures_dir / "fast.mp4",
            support_range=False,
            etag='"fast-nr"',
        )
        self.origin.add_file(
            "tail-norange",
            self.fixtures_dir / "tail.mp4",
            support_range=False,
            etag='"tail-nr"',
        )
        await self.origin.start()

        self.transport = FixtureTransport(self.origin)
        self.transport.register(SOURCE, "fast")
        self.transport.register(NO_AUDIO_SOURCE, "video-only")
        self.transport.register(NEXT_SOURCE, "multi")

        conf = SimpleNamespace(
            hostname=HOST,
            dlna_port=DLNA_PORT,
            conf_path=str(DATA_DIR),
            default_cover_url="",
            default_volume=0,
            follow_device_volume=True,
            touchscreen_lyrics=False,
            auto_resume_on_interrupt=False,
            resume_delay_seconds=3,
            dlna_video_audio_enabled=True,
            dlna_video_audio_mode="mp3",
            dlna_video_advertise=False,
            dlna_video_language="",
            dlna_video_max_sessions=1,
            dlna_video_lan_sources=[],
        )
        spec = Speaker(
            did="lab-01",
            device_id="fake-01",
            hardware="L7A",
            name="LAB-SILENT",
            udn=smoke.UDN,
        )
        self.fake = FakeSpeaker(
            spec, mode="normal", allowed_netloc=f"{HOST}:{DLNA_PORT}"
        )
        self.server = DeviceServer(conf.hostname, conf.dlna_port, conf)
        if self.server.video_service is None:
            raise SystemExit("视频音频服务未初始化")
        self.server.video_service._transport = self.transport
        self.renderer = DLNARenderer(
            spec.udn, spec.name, self.fake, default_volume=0, config=conf
        )
        self.server.register_renderer(self.renderer)
        await self.server.start()

    async def start_control(self) -> None:
        CONTROL_SOCKET.parent.mkdir(parents=True, exist_ok=True)
        if CONTROL_SOCKET.exists():
            active = False
            try:
                _reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(CONTROL_SOCKET)), timeout=1.0
                )
                active = True
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                active = False
            if active:
                raise SystemExit("拒绝启动: 控制 socket 已有活跃监听, 不覆盖")
            CONTROL_SOCKET.unlink(missing_ok=True)
        app = web.Application(client_max_size=2048)
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/status", self._handle_status)
        app.router.add_post("/action", self._handle_action)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.UnixSite(runner, str(CONTROL_SOCKET))
        await site.start()
        os.chmod(CONTROL_SOCKET, 0o600)
        self.control_runner = runner
        self.control_site = site

    async def stop_control(self) -> None:
        runner = self.control_runner
        self.control_runner = None
        self.control_site = None
        if runner is not None:
            await runner.cleanup()
        try:
            if CONTROL_SOCKET.exists():
                CONTROL_SOCKET.unlink()
        except OSError:
            pass

    # ---- 状态快照 ----

    def snapshot(self) -> dict:
        renderer = self.renderer
        fake = self.fake
        va = renderer.video_audio_status() if renderer is not None else {}
        case = "-"
        src = getattr(renderer, "_va_source", None) if renderer is not None else None
        if src is not None:
            case = CASE_BY_URL.get(getattr(src, "url", ""), "-")
        pos = 0.0
        if renderer is not None and getattr(renderer, "_media_kind", "") == "video":
            try:
                pos = float(
                    renderer._va_clock.position(duration=renderer._va_duration or None)
                )
            except Exception:  # noqa: BLE001
                pos = 0.0
        queue = 0
        lease = getattr(renderer, "_va_lease", None) if renderer is not None else None
        if lease is not None:
            worker = getattr(lease, "worker", None)
            q = getattr(worker, "_queue", None)
            if q is not None:
                try:
                    queue = int(q.qsize())
                except Exception:  # noqa: BLE001
                    queue = 0
        samples = int(fake.samples) if fake is not None else 0
        tone = int(fake.last_tone or 0) if fake is not None else 0
        total_samples = samples
        if fake is not None:
            previous_windows = max(0, len(fake.tone_history) - len(fake.tones))
            total_samples = previous_windows * WINDOW_BYTES // 2 + samples
            if not tone and fake.tones:
                tone = int(fake.tones[-1]["tone_hz"])
        error = va.get("reason", "") if isinstance(va, dict) else ""
        if not error:
            error = self.smoke_error
        return {
            "label": "LAB-SILENT",
            "case": case,
            "mode": fake.mode if fake is not None else "-",
            "state": renderer.transport_state if renderer is not None else "-",
            "status": renderer.transport_status if renderer is not None else "-",
            "phase": va.get("phase", "") if isinstance(va, dict) else "",
            "position_s": round(pos, 2),
            "samples": samples,
            "total_samples": int(total_samples),
            "frequency_hz": tone,
            "queue": queue,
            "processes": _child_process_count(),
            "audio_processes": _audio_path_count(),
            "error": _sanitize(error),
            "smoke": self.smoke_status,
            "last_action": self.last_result.get("action", ""),
            "last_ok": bool(self.last_result.get("ok", True)),
            "last_fault": self.last_result.get("fault", ""),
        }

    # ---- 控制页处理器 ----

    def _reject_host(self, request: web.Request) -> web.Response | None:
        host = (request.headers.get("Host") or "").strip().lower()
        if host not in ALLOWED_HOSTS:
            return web.json_response(
                {"ok": False, "error": "forbidden host"}, status=403
            )
        return None

    def _reject_origin(self, request: web.Request, *, required: bool) -> web.Response | None:
        origin = (request.headers.get("Origin") or "").strip().lower()
        if not origin:
            if required:
                return web.json_response(
                    {"ok": False, "error": "missing origin"}, status=403
                )
            return None
        if origin not in ALLOWED_ORIGINS:
            return web.json_response(
                {"ok": False, "error": "forbidden origin"}, status=403
            )
        return None

    def _session_ok(self, request: web.Request) -> bool:
        cookie = request.cookies.get("lab_session", "")
        header = request.headers.get("X-Lab-Token", "")
        return bool(
            cookie
            and header
            and hmac.compare_digest(cookie, self.token)
            and hmac.compare_digest(header, self.token)
        )

    async def _handle_index(self, request: web.Request) -> web.Response:
        bad = self._reject_host(request)
        if bad is not None:
            return bad
        bad = self._reject_origin(request, required=False)
        if bad is not None:
            return bad
        response = web.Response(
            text=self._render_html(),
            content_type="text/html",
            headers={
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'unsafe-inline'; "
                    "style-src 'unsafe-inline'; connect-src 'self'; "
                    "media-src 'none'; img-src 'none'; base-uri 'none'; "
                    "form-action 'none'; frame-ancestors 'none'"
                ),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )
        response.set_cookie(
            "lab_session",
            self.token,
            path="/",
            httponly=True,
            samesite="Strict",
        )
        return response

    async def _handle_status(self, request: web.Request) -> web.Response:
        bad = self._reject_host(request)
        if bad is not None:
            return bad
        bad = self._reject_origin(request, required=False)
        if bad is not None:
            return bad
        return web.json_response(
            self.snapshot(), headers={"Cache-Control": "no-store"}
        )

    async def _handle_action(self, request: web.Request) -> web.Response:
        bad = self._reject_host(request)
        if bad is not None:
            return bad
        bad = self._reject_origin(request, required=True)
        if bad is not None:
            return bad
        if not self._session_ok(request):
            return web.json_response(
                {"ok": False, "error": "invalid session"}, status=403
            )
        ctype = (request.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return web.json_response(
                {"ok": False, "error": "expected json"}, status=415
            )
        length = request.content_length
        if length is None or length > 1024:
            return web.json_response(
                {"ok": False, "error": "invalid body size"}, status=400
            )
        try:
            payload = json.loads(await request.text())
        except (ValueError, UnicodeError):
            return web.json_response({"ok": False, "error": "bad json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "error": "bad payload"}, status=400
            )
        action = payload.get("action")
        if not isinstance(action, str) or action not in ACTIONS:
            return web.json_response(
                {"ok": False, "error": "unknown action"}, status=400
            )
        extra = set(payload) - {"action", "seconds"}
        if extra:
            return web.json_response(
                {"ok": False, "error": "unexpected field"}, status=400
            )
        seconds = 7
        if action == "seek":
            raw = payload.get("seconds", 7)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return web.json_response(
                    {"ok": False, "error": "bad seconds"}, status=400
                )
            if not float(raw).is_integer():
                return web.json_response(
                    {"ok": False, "error": "bad seconds"}, status=400
                )
            seconds = int(raw)
            if seconds < 0 or seconds > MAX_SEEK_SECONDS:
                return web.json_response(
                    {"ok": False, "error": "seconds out of range"}, status=400
                )
        elif "seconds" in payload:
            return web.json_response(
                {"ok": False, "error": "unexpected field"}, status=400
            )

        async with self.action_lock:
            result = await self._run_action(action, seconds)
        self.last_result = result
        return web.json_response(
            {**result, "status": self.snapshot()},
            headers={"Cache-Control": "no-store"},
        )

    async def _send_soap(self, action: str, **params) -> tuple[bool, str, str]:
        code, values = await asyncio.to_thread(smoke.soap, action, **params)
        if code == 200:
            return True, "", ""
        fault = _sanitize(values.get("errorCode") or values.get("errorDescription") or "")
        return False, fault, _sanitize(
            values.get("errorDescription") or values.get("faultstring") or ""
        )

    async def _run_action(self, action: str, seconds: int) -> dict:
        assert self.fake is not None
        self.fake.mode = "accepted_no_get" if action == "accept_no_pull" else "normal"
        result: dict = {"action": action, "ok": True, "http": 200, "fault": "", "message": ""}
        try:
            if action == "load_audio":
                ok, fault, msg = await self._send_soap(
                    "SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData=""
                )
            elif action == "load_video_only":
                ok, fault, msg = await self._send_soap(
                    "SetAVTransportURI",
                    CurrentURI=NO_AUDIO_SOURCE,
                    CurrentURIMetaData="",
                )
            elif action == "play":
                ok, fault, msg = await self._send_soap("Play", Speed=1)
            elif action == "pause":
                ok, fault, msg = await self._send_soap("Pause")
            elif action == "seek":
                target = f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
                ok, fault, msg = await self._send_soap(
                    "Seek", Unit="REL_TIME", Target=target
                )
            elif action == "set_next":
                ok, fault, msg = await self._send_soap(
                    "SetNextAVTransportURI",
                    NextURI=NEXT_SOURCE,
                    NextURIMetaData="",
                )
            elif action == "next":
                ok, fault, msg = await self._send_soap("Next")
            elif action == "stop":
                ok, fault, msg = await self._send_soap("Stop")
            else:  # accept_no_pull: 先加载固定样本再下发 Play, 设备只回执不拉流
                ok, fault, msg = await self._send_soap(
                    "SetAVTransportURI", CurrentURI=SOURCE, CurrentURIMetaData=""
                )
                if ok:
                    await asyncio.sleep(0.1)
                    ok, fault, msg = await self._send_soap("Play", Speed=1)
            result.update(ok=ok, http=200 if ok else 500, fault=fault, message=msg)
        except Exception as exc:  # noqa: BLE001
            result.update(ok=False, http=500, fault="", message=_sanitize(exc))
        await asyncio.sleep(0)
        return result

    def _render_html(self) -> str:
        buttons = "\n".join(
            f'<button type="button" data-action="{name}">{label}</button>'
            for name, label in ACTION_LABELS
        )
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="lab-token" content="{self.token}">
<title>LAB-SILENT 控制页</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 16px; background: #101418; color: #e6edf3; }}
h1 {{ font-size: 20px; margin: 0 0 12px; }}
.grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 12px; margin-bottom: 14px; }}
.k {{ color: #8b98a5; }}
.v {{ font-family: monospace; word-break: break-all; }}
.buttons {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }}
button {{ padding: 10px; font-size: 14px; border: 1px solid #334; border-radius: 6px; background: #1b2430; color: #e6edf3; }}
button:active {{ background: #2a3a4d; }}
#last {{ margin-top: 12px; font-family: monospace; font-size: 12px; color: #9fb0c0; white-space: pre-wrap; word-break: break-all; }}
</style>
</head>
<body>
<h1>LAB-SILENT 无声联调控制页</h1>
<div class="grid">
<div><span class="k">case</span> <span class="v" id="case">-</span></div>
<div><span class="k">模式</span> <span class="v" id="mode">-</span></div>
<div><span class="k">状态</span> <span class="v" id="state">-</span></div>
<div><span class="k">阶段</span> <span class="v" id="phase">-</span></div>
<div><span class="k">位置</span> <span class="v" id="position">0</span></div>
<div><span class="k">累计样本</span> <span class="v" id="samples">0</span></div>
<div><span class="k">频率</span> <span class="v" id="frequency">0</span></div>
<div><span class="k">队列</span> <span class="v" id="queue">0</span></div>
<div><span class="k">进程数</span> <span class="v" id="processes">0</span></div>
<div><span class="k">错误</span> <span class="v" id="error"></span></div>
</div>
<div class="buttons">
{buttons}
</div>
<div id="last">就绪</div>
<script>
const token = document.querySelector('meta[name="lab-token"]').content;
const $ = (id) => document.getElementById(id);
const LABELS = {{
  load_audio: "加载含音轨 MP4", load_video_only: "无音轨", play: "播放", pause: "暂停",
  seek: "跳到 7 秒", set_next: "设下一首", next: "下一首", stop: "停止",
  accept_no_pull: "模拟受理不拉流"
}};
function render(s) {{
  $("case").textContent = s.case;
  $("mode").textContent = s.mode;
  $("state").textContent = s.state + " / " + s.status;
  $("phase").textContent = s.phase;
  $("position").textContent = s.position_s + " s";
  $("samples").textContent = s.total_samples;
  $("frequency").textContent = s.frequency_hz + " Hz";
  $("queue").textContent = s.queue;
  $("processes").textContent = s.processes;
  $("error").textContent = s.error;
}}
async function refresh() {{
  try {{
    const r = await fetch("/status", {{cache: "no-store", credentials: "same-origin"}});
    if (!r.ok) throw new Error("HTTP " + r.status);
    render(await r.json());
  }} catch (e) {{
    $("error").textContent = String(e.message || e);
  }}
}}
async function act(action) {{
  const body = action === "seek" ? {{action, seconds: 7}} : {{action}};
  $("last").textContent = "执行: " + (LABELS[action] || action);
  try {{
    const r = await fetch("/action", {{
      method: "POST",
      cache: "no-store",
      credentials: "same-origin",
      headers: {{"Content-Type": "application/json", "X-Lab-Token": token}},
      body: JSON.stringify(body)
    }});
    const data = await r.json();
    if (!r.ok) {{
      $("last").textContent = "拒绝: HTTP " + r.status + " " + (data.error || "");
      return;
    }}
    if (data.status) render(data.status);
    $("last").textContent = data.ok
      ? "完成: " + (LABELS[action] || action)
      : "失败: " + (LABELS[action] || action) + " fault=" + (data.fault || "") + " " + (data.message || "");
  }} catch (e) {{
    $("last").textContent = "请求失败: " + String(e.message || e);
  }}
}}
document.querySelectorAll("button[data-action]").forEach((btn) => {{
  btn.addEventListener("click", async () => {{
    btn.disabled = true;
    try {{ await act(btn.dataset.action); }} finally {{ btn.disabled = false; }}
  }});
}});
refresh();
setInterval(refresh, 800);
</script>
</body>
</html>
"""

    async def run_smoke(self) -> None:
        self.smoke_status = "running"
        try:
            await asyncio.to_thread(smoke.run_smoke)
        except Exception as exc:  # noqa: BLE001
            self.smoke_status = "failed"
            self.smoke_error = _sanitize(exc)
            raise
        self.smoke_status = "passed"
        assert self.fake is not None
        tones = list(self.fake.tone_history)
        samples = int(self.fake.samples)
        self.smoke_summary = (
            f"tones={tones} samples={samples} "
            f"seconds={samples * 2 // BYTES_PER_SECOND}"
        )
        # 清空自动冒烟统计, 让手动页面从干净基线开始
        self.fake._reset_run()
        self.fake.tone_history.clear()
        self.fake.last_tone = 0

    async def shutdown(self) -> None:
        if self.renderer is not None:
            try:
                await self.renderer.stop()
            except Exception:  # noqa: BLE001
                pass
        if self.server is not None:
            try:
                await self.server.unregister_renderer(smoke.UDN)
            except Exception:  # noqa: BLE001
                pass
        if self.fake is not None:
            try:
                await self.fake.aclose()
            except Exception:  # noqa: BLE001
                pass
        if self.server is not None:
            try:
                await self.server.stop()
            except Exception:  # noqa: BLE001
                pass
        if self.transport is not None:
            try:
                await self.transport.close()
            except Exception:  # noqa: BLE001
                pass
        if self.origin is not None:
            try:
                await self.origin.stop()
            except Exception:  # noqa: BLE001
                pass


async def main() -> int:
    _assert_safe_environment()
    _install_sentinels()
    fixtures_dir = ensure_fixtures(FIXTURES_DIR)
    lab = Lab(fixtures_dir)
    await lab.start()
    await lab.start_control()
    print(
        "LAB-SILENT ready: http://127.0.0.1:18200 /\n"
        f"control socket: {CONTROL_SOCKET} (mode 0600)",
        flush=True,
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:  # pragma: no cover
            pass
    code = 0
    try:
        await lab.run_smoke()
        print(f"LAB-SILENT smoke PASSED {lab.smoke_summary}", flush=True)
        if _SENTINEL_HITS:
            print("LAB-SILENT sentinel hit during smoke", flush=True)
            code = 2
        else:
            await stop_event.wait()
    except Exception as exc:  # noqa: BLE001
        code = 1
        print(f"LAB-SILENT smoke FAILED: {type(exc).__name__}: {_sanitize(exc)}", flush=True)
    finally:
        try:
            await lab.stop_control()
        except Exception:  # noqa: BLE001
            pass
        try:
            await lab.shutdown()
        except Exception:  # noqa: BLE001
            pass
        if _SENTINEL_HITS:
            print("LAB-SILENT sentinel hit; production path was called", flush=True)
            code = 2
        print("LAB-SILENT stopped", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
