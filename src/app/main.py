"""应用入口。

HTTP 与 WebSocket 统一在一个端口（旧版是 8080 + 8765 两个端口，
现场部署时经常因为防火墙只放行一个端口而 WS 连不上）。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import AsyncIterator

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.v1 import router as v1_router
from app.config import MapMode, settings
from app.repositories.sqlite_repo import SQLiteRepository
from app.services.broadcaster import Broadcaster
from app.services.collector import CollectorService, default_map_mode
from app.services.tile_downloader import TileDownloader
from app.services.tiles import TileService
from app.utils.logging import logger, setup_logging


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

    app.state.broadcaster = broadcaster
    app.state.repo = repo
    app.state.tiles = tiles
    app.state.collector = collector
    app.state.tile_dl = tile_dl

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


def _launch_browser(url: str) -> bool:
    """按可靠性递降依次尝试打开系统默认浏览器。

    不直接用 ``webbrowser.open``，因为 Windows 下它的实现会把 ``os.startfile``
    抛出的 OSError 吞掉、仅返回 False，导致「浏览器没开且日志无任何输出」的静默失败。

    Args:
        url: 要打开的地址。

    Returns:
        True 表示某一层成功发起了打开动作；全部失败返回 False。
    """
    if sys.platform == "win32":
        # os.startfile 底层是 ShellExecuteW，在工作线程中若当前线程未初始化 COM
        # 单元会直接失败；显式 CoInitializeEx 是这里的关键修复。
        try:
            import ctypes

            ctypes.windll.ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"CoInitializeEx 跳过: {exc}")

        try:
            os.startfile(url)  # noqa: S606
            logger.info(f"已自动打开浏览器: {url}")
            return True
        except OSError as exc:
            logger.debug(f"os.startfile 失败，降级 cmd start: {exc}")

        # 交给 cmd 的 start：由独立进程执行 ShellExecute，不受本线程 COM 状态影响
        try:
            subprocess.Popen(  # noqa: S603
                ["cmd", "/c", "start", "", url],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                close_fds=True,
            )
            logger.info(f"已自动打开浏览器(start): {url}")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"cmd start 失败，降级 webbrowser: {exc}")

    # 跨平台兜底：注意其返回值才是成败标志，异常路径反而不可靠
    try:
        if webbrowser.open(url):
            logger.info(f"已自动打开浏览器(webbrowser): {url}")
            return True
        logger.debug("webbrowser.open 返回 False")
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"webbrowser.open 异常: {exc}")

    return False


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

        if not _launch_browser(url):
            logger.warning(f"自动打开浏览器失败，请手动访问 {url}")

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
