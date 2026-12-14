"""日志配置: 控制台 + 滚动文件 + 内存环形缓冲 (供 API / WebSocket 查询推送)"""

import asyncio
import collections
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from app.core.log_redaction import RedactingFilter, RedactingFormatter

LOG_NAME = "miair"


class RingBufferHandler(logging.Handler):
    """内存环形缓冲, 保留最近 N 条日志, 并向 WebSocket 订阅者广播"""

    def __init__(self, capacity: int = 500):
        super().__init__()
        self.buffer: collections.deque[str] = collections.deque(maxlen=capacity)
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        # 回放环形缓冲中的历史日志: WS 重连 (网络抖动/页面切换) 后,
        # 订阅者立即看到上下文而非空白等待新日志;
        # 历史超过队列容量时只保留最新的, 与广播时的丢弃策略一致
        for line in list(self.buffer)[-q.maxsize:]:
            q.put_nowait(line)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self._subscribers.discard(q)

    def _broadcast(self, line: str):
        # 在事件循环线程访问订阅集合和队列。慢客户端丢弃最旧日志,
        # 保留最新信息, 避免 QueueFull 从异步回调中逸出。
        for q in self._subscribers:
            if q.full():
                q.get_nowait()
            q.put_nowait(line)

    def emit(self, record: logging.LogRecord):
        try:
            line = self.format(record)
        except Exception:
            return
        self.buffer.append(line)
        if self._loop:
            try:
                self._loop.call_soon_threadsafe(self._broadcast, line)
            except RuntimeError:
                # 关闭事件循环后仍可能收到工作线程的最后几条日志。
                pass


ring_handler = RingBufferHandler()


def setup_logging(verbose: bool, log_file: str | None = None):
    logger = logging.getLogger(LOG_NAME)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)

    # 抑制 asyncio / aiohttp 内部的连接断开噪音日志。
    # 注意: asyncio logger 只压到 ERROR 而非静音——"Task exception was
    # never retrieved" 等未捕获任务异常是排查后台任务崩溃的关键信号
    # (曾借此定位过登录自愈假死), 全局关掉会让任务静默死亡不可见。
    logging.getLogger("asyncio").setLevel(logging.ERROR)
    logging.getLogger("aiohttp.server").setLevel(logging.WARNING)

    if logger.handlers:
        return

    formatter = RedactingFormatter(
        "%(asctime)s [%(levelname)s] %(filename)s:%(lineno)d: %(message)s",
        datefmt="[%Y-%m-%d %H:%M:%S]",
    )

    # 控制台 - Windows 下用 UTF-8 流避免 GBK 编码异常
    if sys.platform == "win32":
        import io
        stream = io.TextIOWrapper(
            sys.stderr.buffer, encoding="utf-8", errors="replace",
            line_buffering=True,
        )
        console = logging.StreamHandler(stream)
    else:
        console = logging.StreamHandler()
    console.setFormatter(formatter)
    ring_handler.setFormatter(formatter)

    # 文件 — 每次启动清空当前文件, 每份上限 500KB, 保留一份轮转备份。
    file_handler = None
    if log_file:
        log_dir = os.path.dirname(log_file)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        try:
            open(log_file, "w", encoding="utf-8").close()
        except OSError:
            pass
        file_handler = RotatingFileHandler(
            log_file, maxBytes=500 * 1024, backupCount=1, encoding="utf-8",
        )
        file_handler.setFormatter(formatter)

    logger.addHandler(console)
    logger.addHandler(ring_handler)
    if file_handler:
        logger.addHandler(file_handler)

    # 在消息进入任何出口之前统一脱敏: 控制台、WebSocket 实时推送、
    # 落盘文件 (以及下载接口返回的那份文件) 共用同一批 handler, 挂一次全覆盖。
    # miservice logger 复用这些 handler, 因此也自动受益。
    redacting_filter = RedactingFilter()
    for handler in (console, ring_handler, file_handler):
        if handler is not None:
            handler.addFilter(redacting_filter)

    # miservice 的登录响应码 (如 70016 风控、passToken 失效) 是排查续期失败的
    # 唯一证据, 但它默认只输出到 stderr、不进 miair.log, 导致生产环境完全
    # 看不到失败原因。这里让它复用同一批 handler (只收 WARNING 及以上, 避免
    # 它的 DEBUG 请求日志淹没文件)。
    miservice_logger = logging.getLogger("miservice")
    miservice_logger.setLevel(logging.WARNING)
    miservice_logger.propagate = False
    for handler in (console, ring_handler, file_handler):
        if handler is not None:
            miservice_logger.addHandler(handler)
