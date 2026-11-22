"""桌面窗口入口。

仍然是原来的 FastAPI + 前端，只是用 pywebview 提供一个独立窗口：
双击图标后不会出现浏览器地址栏，关闭窗口即退出（或保留已运行的服务）。

Windows 使用 Edge WebView2。若当前环境没有可用的 WebView，则自动退回
系统默认浏览器，至少保证程序能打开。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 允许直接 pythonw.exe src/app/desktop.py 启动，不依赖外部 PYTHONPATH。
_SRC_DIR = Path(__file__).resolve().parents[1]
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from app.paths import app_root, data_root

# pythonw.exe 没有控制台，sys.stdout/stderr 为 None。pywebview/pythonnet 在
# 导入时会访问它们，必须先重定向到日志文件，否则 pythonw 下会静默退出。
if sys.stdout is None or sys.stderr is None:
    _log_dir = data_root() / "logs"
    _log_dir.mkdir(parents=True, exist_ok=True)
    _sink = open(_log_dir / "desktop_stdout.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _sink
    if sys.stderr is None:
        sys.stderr = _sink

import json
import socket
import threading
import time
import traceback
import urllib.request
import webbrowser

import uvicorn

from app.config import settings
from app.main import app
from app.utils.logging import logger, setup_logging


def _port_open(host: str, port: int) -> bool:
    """检查端口上是否已经有服务在监听。"""
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        return False


def _our_server_running(host: str, port: int) -> bool:
    """确认端口上跑的是本程序，而不是别的服务。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}/api/v1/health", timeout=0.8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("app") == settings.app_name
    except Exception:  # noqa: BLE001
        return False


def _port_free(host: str, port: int) -> bool:
    """检查端口是否可以绑定。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _pick_port(host: str, preferred: int) -> int:
    """从首选端口开始找一个可用端口。"""
    for port in range(preferred, preferred + 20):
        if _port_free(host, port):
            return port
    return preferred


def _wait_http_ready(url: str, timeout: float = 20.0) -> bool:
    """等待 HTTP 服务真正可访问，绕过系统代理。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=1.0) as resp:
                if resp.status < 500:
                    return True
        except Exception:  # noqa: BLE001 - 启动阶段连接失败是正常现象
            time.sleep(0.2)
    return False


def _write_startup_error() -> None:
    """pythonw 没有控制台，启动失败时把堆栈写到文件。"""
    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        (settings.log_dir / "desktop_error.log").write_text(
            traceback.format_exc(), encoding="utf-8"
        )
    except OSError:
        pass


class DesktopApi:
    """暴露给页面脚本的桌面能力：导出时弹出系统「另存为」对话框。"""

    def choose_save_path(self, filename: str) -> dict[str, object]:
        """弹出保存对话框，返回用户选择的路径。"""
        try:
            import webview

            window = webview.windows[0] if webview.windows else None
            if window is None:
                return {"ok": False, "error": "窗口尚未就绪"}
            suffix = Path(filename).suffix or ".txt"
            label = f"{suffix.lstrip('.').upper()} 文件 (*{suffix})"
            result = window.create_file_dialog(
                webview.SAVE_DIALOG,
                save_filename=filename,
                file_types=(label, "所有文件 (*.*)"),
            )
        except Exception as exc:  # noqa: BLE001 - 对话框异常不能中断导出
            logger.exception("打开保存对话框失败")
            return {"ok": False, "error": str(exc)}

        if not result:
            return {"ok": True, "canceled": True}
        path = result if isinstance(result, str) else result[0]
        return {"ok": True, "path": path}

    def write_text(self, path: str, content: str) -> dict[str, object]:
        """把导出的文本写入用户选定的文件。"""
        try:
            Path(path).write_text(content, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.exception("写入导出文件失败")
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "path": path}


def run_desktop() -> None:
    """启动本地服务并打开独立桌面窗口。"""
    setup_logging()
    host = "127.0.0.1"
    preferred = settings.port
    owned_server = False
    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None

    if _port_open(host, preferred) and _our_server_running(host, preferred):
        port = preferred
        logger.info(f"检测到已运行的服务，直接复用：http://{host}:{port}")
    else:
        port = _pick_port(host, preferred)
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=settings.log_level.lower(),
            access_log=False,
        )
        server = uvicorn.Server(config)
        server_thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
        server_thread.start()
        owned_server = True
        logger.info(f"桌面模式启动服务：http://{host}:{port}")

    home = f"http://{host}:{port}"
    if not _wait_http_ready(f"{home}/api/v1/health"):
        logger.error("服务启动超时，改用系统浏览器打开")
        webbrowser.open(home)
        if server_thread is not None:
            server_thread.join()
        return

    try:
        import webview
    except Exception as exc:  # noqa: BLE001
        logger.error(f"pywebview 不可用，改用系统浏览器：{exc}")
        webbrowser.open(home)
        if server_thread is not None:
            server_thread.join()
        return

    try:
        window = webview.create_window(
            "CPE 实时路测轨迹追踪",
            home,
            width=1280,
            height=800,
            min_size=(1024, 640),
            confirm_close=False,
            text_select=True,
            js_api=DesktopApi(),
        )

        def _on_closed(*_args: object) -> None:
            if owned_server and server is not None:
                server.should_exit = True

        window.events.closed += _on_closed
        icon = app_root() / "assets" / "icon.ico"
        webview.start(debug=False, icon=str(icon) if icon.exists() else None)
    except Exception:  # noqa: BLE001
        logger.exception("桌面窗口启动失败，改用系统浏览器")
        _write_startup_error()
        webbrowser.open(home)
        if server_thread is not None:
            server_thread.join()
        return
    finally:
        if owned_server and server is not None:
            server.should_exit = True
            if server_thread is not None:
                server_thread.join(timeout=5)

    logger.info("桌面窗口已关闭")


def main() -> None:
    """命令行入口：异常时写日志并保留可诊断信息。"""
    try:
        run_desktop()
    except Exception:  # noqa: BLE001
        _write_startup_error()
        raise


if __name__ == "__main__":
    main()
