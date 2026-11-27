"""FastAPI 依赖注入。

单例挂在 app.state 上，通过 Request 取用，避免全局可变量满天飞
（旧版 config.py 里那堆 global 变量正是 bug 来源）。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.config import Settings, get_settings
from app.repositories.sqlite_repo import SQLiteRepository
from app.services.broadcaster import Broadcaster
from app.services.collector import CollectorService
from app.services.syslog_importer import SyslogImporter
from app.services.syslog_backfill import SyslogBackfill
from app.services.syslog_receiver import SyslogReceiver
from app.services.syslog_storage import SyslogStorage
from app.services.syslog_store import SyslogStore
from app.services.tile_downloader import TileDownloader
from app.services.tiles import TileService


def get_collector(request: Request) -> CollectorService:
    """取采集调度器单例。

    Args:
        request: 当前请求

    Returns:
        CollectorService 实例。
    """
    return request.app.state.collector


def get_tiles(request: Request) -> TileService:
    """取瓦片服务单例。

    Args:
        request: 当前请求

    Returns:
        TileService 实例。
    """
    return request.app.state.tiles


def get_repo(request: Request) -> SQLiteRepository:
    """取 SQLite 仓储单例。

    Args:
        request: 当前请求

    Returns:
        SQLiteRepository 实例。
    """
    return request.app.state.repo


def get_broadcaster(request: Request) -> Broadcaster:
    """取广播中心单例。

    Args:
        request: 当前请求

    Returns:
        Broadcaster 实例。
    """
    return request.app.state.broadcaster


def get_tile_dl(request: Request) -> TileDownloader:
    """取按需下载器单例。

    Args:
        request: 当前请求

    Returns:
        TileDownloader 实例。
    """
    return request.app.state.tile_dl


def get_syslog_store(request: Request) -> SyslogStore:
    """取日志库单例。"""
    return request.app.state.syslog_store


def get_syslog_importer(request: Request) -> SyslogImporter:
    """取日志导入器单例。"""
    return request.app.state.syslog_importer


def get_syslog_receiver(request: Request) -> SyslogReceiver:
    """取实时日志接收器单例。"""
    return request.app.state.syslog_receiver


def get_syslog_backfill(request: Request) -> SyslogBackfill:
    """取 HTTP 补漏单例。"""
    return request.app.state.syslog_backfill


def get_syslog_storage(request: Request) -> SyslogStorage:
    """取日志存储目录配置。"""
    return request.app.state.syslog_storage


SettingsDep = Annotated[Settings, Depends(get_settings)]
CollectorDep = Annotated[CollectorService, Depends(get_collector)]
TilesDep = Annotated[TileService, Depends(get_tiles)]
TileDlDep = Annotated[TileDownloader, Depends(get_tile_dl)]
RepoDep = Annotated[SQLiteRepository, Depends(get_repo)]
BroadcasterDep = Annotated[Broadcaster, Depends(get_broadcaster)]
SyslogStoreDep = Annotated[SyslogStore, Depends(get_syslog_store)]
SyslogImporterDep = Annotated[SyslogImporter, Depends(get_syslog_importer)]
SyslogReceiverDep = Annotated[SyslogReceiver, Depends(get_syslog_receiver)]
SyslogBackfillDep = Annotated[SyslogBackfill, Depends(get_syslog_backfill)]
SyslogStorageDep = Annotated[SyslogStorage, Depends(get_syslog_storage)]
