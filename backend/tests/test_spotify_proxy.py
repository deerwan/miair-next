"""Spotify 代理相关单元测试。"""

from __future__ import annotations

import asyncio
import socket
import threading
import urllib.request
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.api.v1.settings import save_settings_api
from app.core.masking import (
    MASKED_TOKEN,
    ProxyIdentityChangedError,
    mask_proxy_url,
    unmask_proxy_url,
)
from app.engine.config import _SENSITIVE_FIELDS, Config
from app.engine.spotify import soloist as soloist_mod
from app.engine.spotify.soloist import (
    LOCAL_NO_PROXY,
    PROXY_ENV_KEYS,
    ProxyConfigError,
    SoloistBinary,
    SoloistProcess,
    build_proxy_opener,
    build_subprocess_env,
    merge_no_proxy,
    normalize_spotify_proxy,
    proxy_env,
)
from app.models.schemas import SettingsPayload


class TestNormalizeSpotifyProxy:
    def test_bare_host_port_defaults_to_http(self):
        assert normalize_spotify_proxy("127.0.0.1:7890") == "http://127.0.0.1:7890"

    def test_http_kept_and_https_rejected(self):
        assert normalize_spotify_proxy("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
        # https:// 代理下 urllib 不会先与代理建立 TLS，凭据明文传输且目标请求不可用
        with pytest.raises(ProxyConfigError) as excinfo:
            normalize_spotify_proxy("https://proxy.local:8443")
        detail = str(excinfo.value)
        assert "https" in detail
        assert "仅支持 http/socks5/socks5h" in detail, "原有'仅支持'信息必须保留"
        assert "请改用 http:// 或 socks5h://" in detail

    def test_socks5_variants_kept(self):
        assert normalize_spotify_proxy("socks5://127.0.0.1:1080") == "socks5://127.0.0.1:1080"
        assert normalize_spotify_proxy("socks5h://127.0.0.1:1080") == "socks5h://127.0.0.1:1080"

    def test_generic_unsupported_scheme_has_no_tls_hint(self):
        # 只有 https 才需要解释 TLS 语义, 其它非法协议给通用文案
        with pytest.raises(ProxyConfigError) as excinfo:
            normalize_spotify_proxy("ftp://127.0.0.1:21")
        detail = str(excinfo.value)
        assert "仅支持 http/socks5/socks5h" in detail
        assert "TLS" not in detail

    def test_malformed_ipv6_literal_is_config_error(self):
        # urlsplit("http://[::1") 本身抛 ValueError: Invalid IPv6 URL,
        # 必须转成 ProxyConfigError, 否则接口会 500 / 运行期解析崩溃
        with pytest.raises(ProxyConfigError) as excinfo:
            normalize_spotify_proxy("http://[::1")
        assert "代理地址格式非法" in str(excinfo.value)

    def test_ipv6_literal_keeps_brackets(self):
        assert normalize_spotify_proxy("http://[::1]:1080") == "http://[::1]:1080"
        assert normalize_spotify_proxy("http://[::1]") == "http://[::1]"
        assert normalize_spotify_proxy("socks5h://[::1]:1080") == "socks5h://[::1]:1080"

    def test_port_out_of_range_still_rejected(self):
        with pytest.raises(ProxyConfigError) as excinfo:
            normalize_spotify_proxy("http://h:99999")
        assert "out of range" in str(excinfo.value).lower()

    def test_auth_info_kept_and_path_dropped(self):
        assert (
            normalize_spotify_proxy("socks5h://u:p@127.0.0.1:1080/")
            == "socks5h://u:p@127.0.0.1:1080"
        )

    def test_empty_means_direct(self):
        assert normalize_spotify_proxy("") == ""
        assert normalize_spotify_proxy("   ") == ""
        assert normalize_spotify_proxy(None) == ""

    @pytest.mark.parametrize(
        "value",
        [
            "ftp://127.0.0.1:21",
            "http://",
            "http://host:abc",
            "http://bad host:80",
            "socks4://127.0.0.1:1080",
        ],
    )
    def test_invalid_rejected(self, value):
        with pytest.raises(ProxyConfigError):
            normalize_spotify_proxy(value)


class TestProxyOpener:
    def test_http_proxy_uses_urllib_proxy_handler(self):
        opener = build_proxy_opener("127.0.0.1:7890")
        handlers = [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        assert handlers, "http 代理应使用 urllib ProxyHandler"
        assert handlers[0].proxies == {
            "http": "http://127.0.0.1:7890",
            "https": "http://127.0.0.1:7890",
        }

    def test_socks5_proxy_uses_pysocks_handler(self):
        import socks
        from sockshandler import SocksiPyHandler

        opener = build_proxy_opener("socks5://u:p@127.0.0.1:1080")
        handler = next(h for h in opener.handlers if isinstance(h, SocksiPyHandler))
        assert handler.args == (socks.SOCKS5, "127.0.0.1", 1080)
        assert handler.kw["rdns"] is False
        assert handler.kw["username"] == "u"
        assert handler.kw["password"] == "p"

    def test_socks5h_uses_remote_dns(self):
        from sockshandler import SocksiPyHandler

        opener = build_proxy_opener("socks5h://127.0.0.1:1080")
        handler = next(h for h in opener.handlers if isinstance(h, SocksiPyHandler))
        assert handler.kw["rdns"] is True

    def test_socks_proxy_ignores_environment_proxy(self, monkeypatch):
        monkeypatch.setattr(
            urllib.request,
            "getproxies",
            lambda: {"http": "http://env-proxy:3128"},
        )
        opener = build_proxy_opener("socks5://127.0.0.1:1080")
        handlers = [
            h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)
        ]
        assert all("env-proxy" not in str(h.proxies) for h in handlers)


class TestProxyEnv:
    def test_http_proxy_env_upper_and_lower(self):
        env = proxy_env("127.0.0.1:7890")
        proxy = "http://127.0.0.1:7890"
        assert env["HTTP_PROXY"] == proxy
        assert env["http_proxy"] == proxy
        assert env["HTTPS_PROXY"] == proxy
        assert env["https_proxy"] == proxy
        assert env["NO_PROXY"] == LOCAL_NO_PROXY
        assert env["no_proxy"] == LOCAL_NO_PROXY
        for token in ("127.0.0.1", "localhost", "::1"):
            assert token in env["NO_PROXY"]

    def test_socks5_proxy_env_uses_all_proxy(self):
        env = proxy_env("socks5://127.0.0.1:1080")
        proxy = "socks5://127.0.0.1:1080"
        assert env["ALL_PROXY"] == proxy
        assert env["all_proxy"] == proxy
        assert env["HTTPS_PROXY"] == proxy
        assert env["https_proxy"] == proxy
        assert env["NO_PROXY"] == LOCAL_NO_PROXY
        assert "HTTP_PROXY" not in env

    def test_empty_proxy_only_sets_no_proxy(self):
        assert proxy_env("") == {"NO_PROXY": LOCAL_NO_PROXY, "no_proxy": LOCAL_NO_PROXY}

    def test_invalid_proxy_degrades_to_direct(self):
        assert proxy_env("ftp://127.0.0.1:21") == {
            "NO_PROXY": LOCAL_NO_PROXY,
            "no_proxy": LOCAL_NO_PROXY,
        }


class TestBuildSubprocessEnv:
    def test_proxy_env_keys_constant_covers_all_case_variants(self):
        assert set(PROXY_ENV_KEYS) == {
            "HTTP_PROXY",
            "http_proxy",
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
        }

    def test_merge_no_proxy_keeps_existing_entries(self):
        assert merge_no_proxy(None) == LOCAL_NO_PROXY
        assert merge_no_proxy("") == LOCAL_NO_PROXY
        assert merge_no_proxy("corp.local") == f"corp.local,{LOCAL_NO_PROXY}"
        # 已有条目去重, 只补缺失的本地白名单
        assert merge_no_proxy("corp.local,localhost") == "corp.local,localhost,127.0.0.1,::1"

    def test_inherited_proxy_cleared_then_configured_injected(self):
        env = build_subprocess_env(
            {
                "PATH": "/usr/bin",
                "ALL_PROXY": "socks5://host-inherited:1080",
                "HTTP_PROXY": "http://host-inherited:3128",
            },
            "127.0.0.1:7890",
        )
        assert env["PATH"] == "/usr/bin", "其它环境变量必须原样保留"
        assert "ALL_PROXY" not in env, "继承的 ALL_PROXY 必须清除 (http 代理只注入 HTTP(S)_PROXY)"
        assert env["HTTP_PROXY"] == "http://127.0.0.1:7890", "继承值应被本次配置替换"
        assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"


class TestSoloistProcessProxyEnv:
    @staticmethod
    def _process(proxy: str) -> SoloistProcess:
        binary = SimpleNamespace(path="/nonexistent/soloist")
        return SoloistProcess(
            binary,
            "/tmp/miair-spotify-proxy-test",
            "api-key",
            "Test Device",
            12345,
            env={"PATH": "/usr/bin"},
            proxy=proxy,
        )

    def test_http_proxy_injected_into_subprocess_env(self):
        proc = self._process("127.0.0.1:7890")
        assert proc.env["HTTP_PROXY"] == "http://127.0.0.1:7890"
        assert proc.env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
        assert proc.env["PATH"] == "/usr/bin", "原有 env 必须保留"
        assert proc.env["NO_PROXY"] == LOCAL_NO_PROXY

    def test_socks5_proxy_injected_into_subprocess_env(self):
        proc = self._process("socks5://127.0.0.1:1080")
        assert proc.env["ALL_PROXY"] == "socks5://127.0.0.1:1080"
        assert proc.env["all_proxy"] == "socks5://127.0.0.1:1080"
        assert proc.env["HTTPS_PROXY"] == "socks5://127.0.0.1:1080"
        assert proc.env["NO_PROXY"] == LOCAL_NO_PROXY

    def test_empty_proxy_clears_inherited_proxy_env(self):
        # 代理留空 = 直连: 宿主继承来的代理变量必须全部清除
        binary = SimpleNamespace(path="/nonexistent/soloist")
        proc = SoloistProcess(
            binary,
            "/tmp/miair-spotify-proxy-test",
            "api-key",
            "Test Device",
            12345,
            env={
                "PATH": "/usr/bin",
                "HTTP_PROXY": "http://host-proxy:3128",
                "http_proxy": "http://host-proxy:3128",
                "HTTPS_PROXY": "http://host-proxy:3128",
                "https_proxy": "http://host-proxy:3128",
                "ALL_PROXY": "socks5://host-proxy:1080",
                "all_proxy": "socks5://host-proxy:1080",
            },
            proxy="",
        )
        for key in PROXY_ENV_KEYS:
            assert key not in proc.env, f"留空代理时必须清除继承的 {key}"
        assert proc.env["PATH"] == "/usr/bin"
        assert proc.env["NO_PROXY"] == LOCAL_NO_PROXY
        assert proc.env["no_proxy"] == LOCAL_NO_PROXY

    def test_existing_no_proxy_merged_not_overwritten(self):
        binary = SimpleNamespace(path="/nonexistent/soloist")
        proc = SoloistProcess(
            binary,
            "/tmp/miair-spotify-proxy-test",
            "api-key",
            "Test Device",
            12345,
            env={"PATH": "/usr/bin", "NO_PROXY": "corp.local,10.0.0.0/8"},
            proxy="",
        )
        assert proc.env["NO_PROXY"] == "corp.local,10.0.0.0/8,127.0.0.1,localhost,::1"
        assert proc.env["no_proxy"] == proc.env["NO_PROXY"]


class TestFetchPublicIpDirect:
    @staticmethod
    def _serve_one_ip_response(ip: str):
        """起一个只回应一次 IP 探测 JSON 的本地 HTTP listener, 返回 (url, thread)。"""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        body = f'{{"ip": "{ip}"}}'.encode()

        def serve():
            try:
                conn, _ = server.accept()
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
                conn.close()
            finally:
                server.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        return f"http://127.0.0.1:{port}/", thread

    def test_empty_proxy_handler_blocks_env_proxy(self, monkeypatch):
        # 空 ProxyHandler 让 build_opener 跳过默认"读环境代理"的处理器
        monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        proxied = urllib.request.build_opener()
        assert not [
            h for h in direct.handlers if isinstance(h, urllib.request.ProxyHandler)
        ], "空 ProxyHandler 的 opener 不应带任何代理处理器"
        env_handlers = [
            h for h in proxied.handlers if isinstance(h, urllib.request.ProxyHandler)
        ]
        assert env_handlers and "https" in env_handlers[0].proxies, (
            "对照组: 默认 build_opener 会采纳环境代理"
        )
        # 模块级直连 opener 同样不带代理处理器
        assert not [
            h
            for h in soloist_mod._DIRECT_OPENER.handlers
            if isinstance(h, urllib.request.ProxyHandler)
        ]

    def test_direct_probe_ignores_dead_env_proxy(self, monkeypatch):
        url, thread = self._serve_one_ip_response("203.0.113.7")
        # 环境里的代理指向死端口: 若直连分支仍读环境代理, 探测必然失败
        for key in (
            "http_proxy",
            "HTTP_PROXY",
            "https_proxy",
            "HTTPS_PROXY",
            "all_proxy",
            "ALL_PROXY",
        ):
            monkeypatch.setenv(key, "http://127.0.0.1:1")
        for key in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(soloist_mod, "IP_PROBE_URLS", (url,))
        try:
            result = asyncio.run(soloist_mod.probe_proxy_exit_ip(""))
        finally:
            thread.join(timeout=3)
        assert result["ok"] is True, f"直连探测不应走环境代理: {result['error']}"
        assert result["ip"] == "203.0.113.7"
        assert result["via"] == "direct"


class TestMaskProxyUrl:
    def test_password_masked_keeps_scheme_host_port(self):
        masked = mask_proxy_url("http://u:p@h:8080")
        assert masked == f"http://u:{MASKED_TOKEN}@h:8080"
        assert unmask_proxy_url(masked, "http://u:p@h:8080") == "http://u:p@h:8080"

    def test_password_with_at_and_colon_round_trips(self):
        # 口令里出现 @ 与 : 时, 只能按最后一个 @ 切分 userinfo/host
        original = "socks5h://u:p@ss:w@127.0.0.1:1080"
        masked = mask_proxy_url(original)
        assert masked == f"socks5h://u:{MASKED_TOKEN}@127.0.0.1:1080"
        assert unmask_proxy_url(masked, original) == original

    def test_no_password_returned_as_is(self):
        assert mask_proxy_url("http://h:8080") == "http://h:8080"
        assert mask_proxy_url("http://user@h:8080") == "http://user@h:8080"
        assert mask_proxy_url("") == ""

    def test_parse_failure_falls_back_to_full_mask(self):
        # 非法 URL 无法定位口令边界, 整体脱敏 (宁可只回显占位符)
        assert mask_proxy_url("http://[::1") == MASKED_TOKEN

    def test_unmask_passes_through_new_value_and_empty(self):
        assert unmask_proxy_url("http://new:9090", "http://old:8080") == "http://new:9090"
        assert unmask_proxy_url("", "http://old:8080") == "", "空串必须保持清空语义"

    def test_unmask_rejects_password_reuse_when_proxy_identity_changes(self):
        # 用户改了主机但口令仍是占位符时, 不得把旧口令发到新代理
        masked = f"http://u:{MASKED_TOKEN}@new-host:8080"
        with pytest.raises(ProxyIdentityChangedError):
            unmask_proxy_url(masked, "http://u:p@old-host:7890")

    def test_unmask_drops_placeholder_when_stored_has_no_password(self):
        masked = f"http://u:{MASKED_TOKEN}@h:8080"
        assert unmask_proxy_url(masked, "http://u@h:8080") == "http://u@h:8080"


class TestSoloistDownloadProxy:
    def test_download_uses_proxy_path_when_configured(self, tmp_path, monkeypatch):
        binary = SoloistBinary(str(tmp_path), proxy="127.0.0.1:7890")
        calls: list[tuple] = []

        def fake_via_proxy(url, dest, proxy):
            calls.append((url, dest, proxy))

        monkeypatch.setattr(binary, "_download_via_proxy", fake_via_proxy)
        binary._download_to("https://example.com/soloist.tar.gz", str(tmp_path / "out"))
        assert calls == [
            (
                "https://example.com/soloist.tar.gz",
                str(tmp_path / "out"),
                "http://127.0.0.1:7890",
            )
        ]

    def test_invalid_proxy_falls_back_to_direct_download(self, tmp_path, monkeypatch):
        binary = SoloistBinary(str(tmp_path), proxy="ftp://127.0.0.1:21")
        direct_calls: list[tuple] = []

        def fake_direct(url, dest, prefer_ipv4=True):
            direct_calls.append((url, dest, prefer_ipv4))

        def fail_via_proxy(*args, **kwargs):
            raise AssertionError("非法代理不应走代理下载")

        monkeypatch.setattr(binary, "_download_direct", fake_direct)
        monkeypatch.setattr(binary, "_download_via_proxy", fail_via_proxy)
        binary._download_to("https://example.com/soloist.tar.gz", str(tmp_path / "out"))
        assert direct_calls, "非法代理应降级为直连下载"
        assert binary._resolved_proxy() == ""


class TestProxySettingsApi:
    def _save(self, tmp_path, proxy, config=None):
        config = config or Config(conf_path=str(tmp_path))
        background = BackgroundTasks()
        result = asyncio.run(
            save_settings_api(
                SettingsPayload(spotify_proxy=proxy),
                background,
                orch=SimpleNamespace(restart_dlna_services=AsyncMock()),
                config=config,
            )
        )
        return result, config, background

    def test_bare_proxy_is_normalized_and_persisted(self, tmp_path):
        result, config, background = self._save(tmp_path, "127.0.0.1:7890")
        assert result["ok"]
        assert config.spotify_proxy == "http://127.0.0.1:7890"
        loaded = Config.load(str(tmp_path))
        assert loaded.spotify_proxy == "http://127.0.0.1:7890"
        assert len(background.tasks) == 1

    def test_socks5_proxy_saved_as_is(self, tmp_path):
        _, config, _ = self._save(tmp_path, "socks5://127.0.0.1:1080")
        assert config.spotify_proxy == "socks5://127.0.0.1:1080"

    def test_empty_proxy_clears_setting(self, tmp_path):
        config = Config(conf_path=str(tmp_path), spotify_proxy="http://127.0.0.1:7890")
        _, config, _ = self._save(tmp_path, "", config=config)
        assert config.spotify_proxy == ""

    def test_invalid_proxy_rejected_with_400_and_kept_unchanged(self, tmp_path):
        config = Config(conf_path=str(tmp_path), spotify_proxy="http://127.0.0.1:7890")
        with pytest.raises(HTTPException) as excinfo:
            self._save(tmp_path, "ftp://127.0.0.1:21", config=config)
        assert excinfo.value.status_code == 400
        assert "Spotify 代理地址无效" in str(excinfo.value.detail)
        assert config.spotify_proxy == "http://127.0.0.1:7890"

    def test_https_proxy_rejected_with_hint(self, tmp_path):
        config = Config(conf_path=str(tmp_path))
        with pytest.raises(HTTPException) as excinfo:
            self._save(tmp_path, "https://proxy.local:8443", config=config)
        assert excinfo.value.status_code == 400
        assert "socks5h" in str(excinfo.value.detail)

    def test_masked_proxy_round_trip_keeps_real_password(self, tmp_path):
        # GET 返回的是脱敏串, 前端原样回传时不能把口令存成 ********
        config = Config(conf_path=str(tmp_path), spotify_proxy="http://u:p@h:8080")
        masked = mask_proxy_url(config.spotify_proxy)
        assert masked == f"http://u:{MASKED_TOKEN}@h:8080"
        _, config, _ = self._save(tmp_path, masked, config=config)
        assert config.spotify_proxy == "http://u:p@h:8080"
        assert Config.load(str(tmp_path)).spotify_proxy == "http://u:p@h:8080"

    def test_malformed_ipv6_proxy_rejected_with_400_not_500(self, tmp_path):
        config = Config(conf_path=str(tmp_path), spotify_proxy="http://127.0.0.1:7890")
        with pytest.raises(HTTPException) as excinfo:
            self._save(tmp_path, "http://[::1", config=config)
        assert excinfo.value.status_code == 400
        assert "格式非法" in str(excinfo.value.detail)
        assert config.spotify_proxy == "http://127.0.0.1:7890"


class TestSpotifySettingsDefaults:
    def test_spotify_volume_control_defaults_on(self):
        assert Config().spotify_volume_control is True

    def test_spotify_proxy_defaults_empty(self):
        assert Config().spotify_proxy == ""

    def test_spotify_proxy_is_encrypted_at_rest(self):
        assert "spotify_proxy" in _SENSITIVE_FIELDS
