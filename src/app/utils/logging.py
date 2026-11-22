"""日志配置。

基于 loguru，控制台彩色输出 + 文件轮转。
"""

from __future__ import annotations

import sys

from loguru import logger

from app.config import settings

_configured = False


def setup_logging() -> None:
    """初始化日志系统。幂等，重复调用无副作用。"""
    global _configured
    if _configured:
        return

    logger.remove()

    logger.add(
        sys.stderr,
        level=settings.log_level,
        format=(
            "<green>{time:HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan> - "
            "<level>{message}</level>"
        ),
        colorize=True,
    )

    settings.log_dir.mkdir(parents=True, exist_ok=True)
    logger.add(
        settings.log_dir / "tracker.log",
        level=settings.log_level,
        rotation=settings.log_rotation,
        retention=settings.log_retention,
        encoding="utf-8",
        enqueue=True,  # 多线程/多进程安全
        backtrace=True,
        diagnose=False,  # 生产环境不泄漏变量值
    )

    _configured = True


__all__ = ["logger", "setup_logging"]
