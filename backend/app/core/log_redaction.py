"""日志脱敏: 在日志写入前清洗消息中的敏感信息。

规则集中在这里, 供所有 handler 共用。实时推送 / 历史接口 / 下载文件
三个出口因此同时受益, 不必在每个出口各写一套清洗逻辑。
"""

import logging
import re
import threading

REDACTED = "**REDACTED**"

# 稳定假名: 同一个原值在本次进程生命周期内始终映射到同一个占位符。
_placeholders: dict[str, str] = {}
_counter = 0
_lock = threading.Lock()


def _placeholder(kind: str, value: str) -> str:
    global _counter
    key = f"{kind}:{value}"
    with _lock:
        if key not in _placeholders:
            _counter += 1
            _placeholders[key] = f"{kind}#{_counter}"
        return _placeholders[key]


def _pseudonymize_user(match: re.Match[str]) -> str:
    return match.group(1) + _placeholder("USER", match.group(2))


def _pseudonymize_ip(match: re.Match[str]) -> str:
    return _placeholder("IP", match.group(0))


# 顺序敏感: 先处理更具体的模式, 再做通用匹配。
_RULES: tuple[tuple[re.Pattern[str], str | object], ...] = (
    # Telegram Bot token 嵌在 URL 路径里 (/bot<id>:<token>/sendMessage)
    (re.compile(r"(/bot)\d{6,}:[-\w]+(/)", re.I), r"\1" + REDACTED + r"\2"),
    # 媒体代理无效 token 原值: 本项目日志中唯一直接打印凭据的位置
    (re.compile(r"(代理请求无效 token:\s*)(\S+)"), r"\1" + REDACTED),
    # Authorization: Bearer <token>
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1" + REDACTED),
    # URL query 参数: sid / clientSign / token / api_key ...
    (
        re.compile(
            r"([?&](?:sid|clientSign|token|access_token|api_key|apikey|key|secret|password|passwd|pwd|signature|sign)=)[^&\s\"'<>]+",
            re.I,
        ),
        r"\1" + REDACTED,
    ),
    # 键值对: "AccessToken":"xxx" / serviceToken: xxx / password=xxx
    (
        re.compile(
            r"((?:serviceToken|passToken|accessToken|api[_-]?key|secret|password|passwd|pwd)[\"']?\s*[=:]\s*[\"']?)[A-Za-z0-9._~+/=-]{8,}",
            re.I,
        ),
        r"\1" + REDACTED,
    ),
    # 小米账号标识: 假名化, 保留跨日志关联
    (re.compile(r"(userId\s*[=:]\s*)(\d{5,})", re.I), _pseudonymize_user),
    # IPv4: 假名化, 保留"是不是同一个来源"
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), _pseudonymize_ip),
)


def redact_message(message: str) -> str:
    """清洗单条日志消息中的敏感信息。"""
    for pattern, replacement in _RULES:
        message = pattern.sub(replacement, message)
    return message


class RedactingFilter(logging.Filter):
    """挂到 handler 上, 在写文件 / 推 WebSocket / 打控制台之前就地清洗记录。"""

    def filter(self, record: logging.LogRecord) -> bool:
        original = record.getMessage()
        scrubbed = redact_message(original)
        if scrubbed != original:
            record.msg = scrubbed
            record.args = ()
        return True


class RedactingFormatter(logging.Formatter):
    """对完整输出 (含 traceback) 兜底脱敏。

    Filter 只清洗 record.getMessage(), 而 exc_info 生成的 traceback 由
    Formatter 单独追加为 exc_text, 不经过 Filter。这里对最终整行再跑一遍
    规则, 堵住异常堆栈里泄露的 token / URL。规则是幂等的, 假名映射稳定,
    重复执行不会改变已脱敏的内容。
    """

    def format(self, record: logging.LogRecord) -> str:
        return redact_message(super().format(record))
