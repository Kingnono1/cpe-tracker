"""应用入口。

HTTP 与 WebSocket 统一在一个端口（旧版是 8080 + 8765 两个端口，
现场部署时经常因为防火墙只放行一个端口而 WS 连不上）。
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import tempfile
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.v1 import router as v1_router
from app.config import MapMode, Settings, settings
from app.repositories.sqlite_repo import SQLiteRepository
from app.services.broadcaster import Broadcaster
from app.services.collector import CollectorService, default_map_mode
from app.services.syslog_importer import SyslogImporter
from app.services.syslog_backfill import SyslogBackfill
from app.services.syslog_receiver import SyslogReceiver
from app.services.syslog_storage import SyslogStorage
from app.services.syslog_store import SyslogStore
from app.services.tile_downloader import TileDownloader
from app.services.tiles import TileService
from app.utils.browser import notify_user, open_url
from app.utils.logging import logger, setup_logging


def _build_syslog(
    settings: Settings,
) -> tuple[SyslogStore, SyslogImporter, SyslogStorage]:
    """初始化日志库；失败时退到临时目录，不能拖垮主路测功能。"""
    base = settings.data_dir / "syslog"
    storage = SyslogStorage(base)
    try:
        syslog_dir = storage.current_dir()
        store = SyslogStore(syslog_dir / "syslog.db")
        return store, SyslogImporter(store, syslog_dir / "imports"), storage
    except Exception as e:  # noqa: BLE001
        fallback = Path(tempfile.gettempdir()) / "CPE-Tracker" / "syslog"
        logger.error(f"日志库初始化失败，改用临时目录 {fallback}: {e}")
        store = SyslogStore(fallback / "syslog.db")
        return store, SyslogImporter(store, fallback / "imports"), storage


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：启动时装配单例，退出时优雅收尾。

    Args:
        app: FastAPI 实例

    Yields:
        None
    """
    setup_logging()
    settings.ensure_dirs()

    logger.info(f"{settings.app_name} v{settings.app_version} 启动中")
    logger.info(f"运行模式: {settings.runtime_mode} | 数据目录: {settings.data_dir_display}")

    broadcaster = Broadcaster()
    repo = SQLiteRepository(settings.db_path)
    tiles = TileService(settings)
    collector = CollectorService(settings, broadcaster, repo)
    tile_dl = TileDownloader(settings)
    syslog_store, syslog_importer, syslog_storage = _build_syslog(settings)
    syslog_receiver = SyslogReceiver(
        syslog_store, broadcaster, asyncio.get_running_loop()
    )
    syslog_backfill = SyslogBackfill(
        syslog_store, broadcaster, asyncio.get_running_loop()
    )

    app.state.broadcaster = broadcaster
    app.state.repo = repo
    app.state.tiles = tiles
    app.state.collector = collector
    app.state.tile_dl = tile_dl
    app.state.syslog_store = syslog_store
    app.state.syslog_importer = syslog_importer
    app.state.syslog_storage = syslog_storage
    app.state.syslog_receiver = syslog_receiver
    app.state.syslog_backfill = syslog_backfill

    await collector.start()

    has_local = tiles.has_local_sources()

    async def _probe_map_online() -> None:
        """后台探测外网可达性。

        不能在这里 await：uvicorn 要等 lifespan startup 结束才开始监听端口，
        离线环境下探测要等满超时，期间浏览器访问会直接「无法连接」。
        """
        try:
            online = await tiles.is_online()
            effective = default_map_mode(settings, online, has_local)
            logger.info(
                f"地图: 外网可达={online} 本地瓦片包={'有' if has_local else '无'} "
                f"配置模式={settings.map_default_mode.value} -> 实际生效={effective.value}"
            )
            if effective is MapMode.GRID:
                logger.warning(
                    "当前无底图可用（既无本地瓦片包也无外网），将以坐标网格模式显示。"
                    f"如需离线底图，请把瓦片放到 {settings.tiles_dir}/<源名>/{{z}}/{{x}}/{{y}}.png"
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 探测失败不该影响服务可用性
            logger.warning(f"外网探测失败（不影响本地使用）: {e}")

    probe_task = asyncio.create_task(_probe_map_online(), name="netprobe")
    logger.success(f"服务就绪 -> http://{settings.host}:{settings.port}")

    try:
        yield
    finally:
        logger.info("正在关闭服务")
        probe_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await probe_task
        await collector.stop()
        await tiles.close()
        syslog_importer.stop()
        await asyncio.to_thread(syslog_receiver.stop)
        await asyncio.to_thread(syslog_backfill.stop)
        syslog_store.close()
        repo.close()
        logger.info("服务已关闭")


def create_app() -> FastAPI:
    """构建 FastAPI 应用。

    Returns:
        配置完成的应用实例。
    """
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="CPE 实时路测轨迹追踪系统 · 离线优先",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )

    # 本地工具，允许任意来源便于同局域网其他设备访问
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def no_store_ui(request: Request, call_next):
        """页面与静态资源一律不缓存。

        StaticFiles 只给 ETag/Last-Modified，浏览器会用启发式缓存。改了
        index.html / app.js 之后用户刷新，仍可能拿到旧页面，表现为「你说
        加了功能我看不到」，很容易被当成程序坏了。这里直接禁掉缓存。
        """
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    app.include_router(v1_router, prefix="/api/v1")

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        """实时数据推送通道。

        Args:
            ws: WebSocket 连接
        """
        bc: Broadcaster = ws.app.state.broadcaster
        collector: CollectorService = ws.app.state.collector

        await bc.register(ws)
        try:
            # 连上先推一次状态，前端无需额外拉取
            await ws.send_json(
                {"type": "status", "data": collector.status().model_dump(mode="json")}
            )
            while True:
                # 前端心跳；同时用于检测连接存活
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception as e:  # noqa: BLE001
            logger.debug(f"WS 异常关闭: {e}")
        finally:
            await bc.unregister(ws)

    web_dir = settings.web_dir
    if web_dir.exists():
        app.mount("/static", StaticFiles(directory=web_dir), name="static")

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            """返回单页应用入口。

            Returns:
                index.html 文件响应。
            """
            return FileResponse(web_dir / "index.html")

        @app.get("/favicon.ico", include_in_schema=False)
        async def favicon() -> FileResponse:
            """站点图标。

            Returns:
                SVG 图标文件响应。
            """
            return FileResponse(web_dir / "favicon.svg")
    else:
        logger.warning(f"前端目录不存在: {web_dir}")

    return app


app = create_app()


def run() -> None:
    """命令行入口：启动 uvicorn 服务，并在端口就绪后自动打开浏览器。

    浏览器访问地址在监听 0.0.0.0 时改用本机回环，避免直接打开 0.0.0.0 无法解析。
    可通过环境变量 ``OPEN_BROWSER=false`` 关闭（无头/服务器部署）。
    """
    bind_host = settings.host
    # 监听 0.0.0.0 / :: 时，浏览器应访问本机回环地址
    open_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::", "") else bind_host
    url = f"http://{open_host}:{settings.port}"

    def _open_when_ready() -> None:
        # 轮询端口直到真正 listen（最多 20 秒），避免首屏连接失败白屏
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((open_host, settings.port), timeout=1):
                    break
            except OSError:
                time.sleep(0.3)
        else:
            logger.warning(f"等待服务就绪超时，未自动打开浏览器，请手动访问 {url}")
            return

        if not open_url(url):
            notify_user(
                "CPE 实时路测轨迹追踪",
                f"无法自动打开浏览器。\n\n请手动访问：\n{url}",
            )

    if settings.open_browser:
        threading.Thread(target=_open_when_ready, name="open-browser", daemon=True).start()
    else:
        logger.info(f"OPEN_BROWSER=false，已跳过自动打开浏览器；请访问 {url}")

    logger.info(f"服务启动中，就绪后将打开: {url}")
    uvicorn.run(
        "app.main:app",
        host=bind_host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,  # 瓦片请求量大，访问日志会淹没有效信息
    )


if __name__ == "__main__":
    run()
