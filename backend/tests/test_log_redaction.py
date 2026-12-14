"""日志脱敏单测: 确认凭据不落盘, 同时保留排障所需的上下文。"""

import logging
import re
import sys
from types import SimpleNamespace

from app.core import logging as log_config
from app.core.log_redaction import (
    REDACTED,
    RedactingFilter,
    RedactingFormatter,
    redact_message,
)


def test_proxy_token_never_leaks():
    out = redact_message("代理请求无效 token: abcdef1234567890")
    assert "abcdef1234567890" not in out
    assert "代理请求无效 token: " + REDACTED in out


def test_telegram_bot_token_in_url_is_masked():
    msg = (
        "[Notify] Telegram 推送异常: Client error 400 "
        "https://api.telegram.org/bot123456789:AAFakeToken_abc/sendMessage"
    )
    out = redact_message(msg)
    assert "123456789:AAFakeToken_abc" not in out
    assert REDACTED in out
    assert "sendMessage" in out


def test_bearer_token_is_masked():
    msg = "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    out = redact_message(msg)
    assert "eyJhbGciOi" not in out
    assert "Bearer " + REDACTED in out


def test_url_query_secrets_are_masked_but_other_params_kept():
    msg = "Error https://api.xiaomi.com/v1?sid=abc123&clientSign=deadbeef&foo=bar: Login failed"
    out = redact_message(msg)
    assert "abc123" not in out
    assert "deadbeef" not in out
    assert "foo=bar" in out
    assert out.count(REDACTED) == 2


def test_service_token_key_value_is_masked():
    out = redact_message('serviceToken 校验未通过: {"serviceToken":"abcdefghijklmnop"}')
    assert "abcdefghijklmnop" not in out
    assert REDACTED in out


def test_user_id_is_pseudonymized_and_stable():
    first = redact_message("扫码登录成功 userId=123456789")
    second = redact_message("扫码登录成功 userId=123456789")
    assert "123456789" not in first
    assert first == second
    assert re.fullmatch(r"扫码登录成功 userId=USER#\d+", first)


def test_different_user_ids_get_different_placeholders():
    out = redact_message("userId=123456789 -> userId=987654321")
    ids = re.findall(r"USER#\d+", out)
    assert len(ids) == 2
    assert ids[0] != ids[1]
    assert "123456789" not in out and "987654321" not in out


def test_ip_is_pseudonymized_and_stable():
    out = redact_message("客户端 192.168.1.23 连接, 再次来自 192.168.1.23")
    assert "192.168.1.23" not in out
    ips = re.findall(r"IP#\d+", out)
    assert len(ips) == 2
    assert ips[0] == ips[1]


def test_diagnostic_context_is_preserved():
    """时间 / 级别 / 组件 / 错误类型必须原样保留, 否则日志失去排障价值。"""
    msg = "[2026-12-14 12:00:00] [ERROR] auth.py:220: serviceToken 校验未通过: Login failed"
    out = redact_message(msg)
    assert "[2026-12-14 12:00:00]" in out
    assert "[ERROR]" in out
    assert "auth.py:220" in out
    assert "Login failed" in out


def test_filter_scrubs_formatted_args_before_handlers_see_it():
    """%s 参数展开后的敏感值也要被清洗, 不能只处理 msg 模板。"""
    f = RedactingFilter()
    rec = logging.LogRecord(
        "miair", logging.WARNING, __file__, 898,
        "代理请求无效 token: %s", ("secret-token-value",), None,
    )
    assert f.filter(rec) is True
    assert "secret-token-value" not in rec.getMessage()
    assert "代理请求无效 token: " + REDACTED in rec.getMessage()


def test_setup_logging_attaches_filter_to_every_handler(tmp_path, monkeypatch):
    """三个出口 + miservice 共用的 handler 都必须挂上脱敏 filter。"""
    loggers = {}
    isolated_logging = SimpleNamespace(**vars(logging))
    isolated_logging.getLogger = lambda name: loggers.setdefault(name, logging.Logger(name))
    monkeypatch.setattr(log_config, "logging", isolated_logging)
    monkeypatch.setattr(log_config, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(log_config, "ring_handler", log_config.RingBufferHandler())
    log_config.setup_logging(False, str(tmp_path / "miair.log"))
    handlers = loggers[log_config.LOG_NAME].handlers
    assert handlers
    for handler in handlers:
        assert any(isinstance(f, RedactingFilter) for f in handler.filters)
    for handler in handlers:
        handler.close()


def _record_with_traceback(message: str, error_message: str) -> logging.LogRecord:
    try:
        raise RuntimeError(error_message)
    except RuntimeError:
        record = logging.LogRecord("miair", logging.ERROR, __file__, 1, message, (), None)
        record.exc_info = sys.exc_info()
        return record


def test_formatter_scrubs_traceback_tail():
    """exc_info 生成的堆栈由 Formatter 单独追加, 不经过 Filter, 需兜底清洗。"""
    formatter = RedactingFormatter("%(message)s")
    error = "Error https://api.xiaomi.com/v2?sid=abcdef123456: Login failed"
    record = _record_with_traceback("登录失败", error)
    out = formatter.format(record)
    assert "abcdef123456" not in out
    assert REDACTED in out
    # 堆栈正文仍需保留, 否则丢失排障线索
    assert "Traceback (most recent call last)" in out
    assert "RuntimeError" in out


def test_filter_and_formatter_share_stable_pseudonyms():
    """消息与堆栈里同一个 IP 必须落到同一个占位符, 避免双保险相互冲突。"""
    filt = RedactingFilter()
    formatter = RedactingFormatter("%(message)s")
    record = _record_with_traceback(
        "客户端 192.168.1.23 连接失败", "connect to 192.168.1.23 refused"
    )
    assert filt.filter(record) is True
    out = formatter.format(record)
    ips = re.findall(r"IP#\d+", out)
    assert "192.168.1.23" not in out
    assert len(ips) == 2
    assert ips[0] == ips[1]
