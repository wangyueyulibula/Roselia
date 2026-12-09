"""轻量日志：彩色控制台 + 按大小轮转的文件输出。

刻意不引入 colorlog / loguru：标准库 logging 足够，且轮转由自己实现，
避免再多一个第三方依赖。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler

__all__ = ["setup_logging", "get_logger"]

_RESET = "\x1b[0m"
_COLORS = {
    "DEBUG": "\x1b[38;5;244m",
    "INFO": "\x1b[38;5;39m",
    "WARNING": "\x1b[38;5;214m",
    "ERROR": "\x1b[38;5;203m",
    "CRITICAL": "\x1b[1;38;5;196m",
}

_configured = False
_lock = threading.Lock()


class _ConsoleFormatter(logging.Formatter):
    """在 TTY 上着色，重定向到文件时自动降级为纯文本。"""

    def __init__(self, color: bool) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)-18s %(message)s", "%H:%M:%S")
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        if not self.color:
            return text
        color = _COLORS.get(record.levelname, "")
        if not color:
            return text
        # 只给时间戳之后的部分上色，保留可读的对齐
        head, _, tail = text.partition(" ")
        return f"{head} {color}{tail}{_RESET}"


def setup_logging(level: str = "INFO", file: str | None = None, rotate_mb: int = 8) -> None:
    """初始化根 logger。重复调用是幂等的。"""
    global _configured
    with _lock:
        if _configured:
            return
        root = logging.getLogger()
        root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
        for handler in list(root.handlers):
            root.removeHandler(handler)

        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(_ConsoleFormatter(color=sys.stdout.isatty()))
        root.addHandler(stream)

        if file:
            os.makedirs(os.path.dirname(os.path.abspath(file)) or ".", exist_ok=True)
            fh = RotatingFileHandler(
                file,
                maxBytes=max(rotate_mb, 1) * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            fh.setFormatter(
                logging.Formatter(
                    "%(asctime)s %(levelname)-7s %(name)-18s %(message)s",
                    "%Y-%m-%d %H:%M:%S",
                )
            )
            root.addHandler(fh)

        # 第三方库降噪
        for noisy in ("aiohttp.access", "aiohttp.client", "asyncio", "urllib3"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        _configured = True


def get_logger(name: str = "roselia") -> logging.Logger:
    return logging.getLogger(name)
