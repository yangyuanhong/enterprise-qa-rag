"""
统一日志配置：级别、格式、按天滚动写文件 + 控制台输出。

在 ``create_app`` 中调用一次；幂等，重复调用不会叠加 handler。日志目录不可写时
只降级为控制台输出，不阻止应用启动。
"""
from __future__ import annotations

import logging
import os
from logging.handlers import TimedRotatingFileHandler

from config import Config

_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_configured = False


def configure_logging() -> None:
    """配置根日志器（幂等）。文件按天滚动，默认保留最近 14 份。"""
    global _configured
    if _configured:
        return
    _configured = True

    root = logging.getLogger()
    level = getattr(logging, Config.LOG_LEVEL.upper(), logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    root.setLevel(level)
    formatter = logging.Formatter(_FORMAT)

    try:
        os.makedirs(Config.LOG_DIR, exist_ok=True)
        file_handler = TimedRotatingFileHandler(
            os.path.join(Config.LOG_DIR, "app.log"),
            when="midnight",
            backupCount=Config.LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError:
        # 目录不可写时只降级到控制台，不阻断启动。
        pass

    # 控制台始终保留一份，便于前台运行和容器采集。
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)
