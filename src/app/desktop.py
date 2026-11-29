"""桌面入口。

Windows 使用 pywebview 提供独立窗口；Linux 优先使用 pywebview + GTK/WebKit
提供同样的独立窗口，缺少 WebKit 时退回系统浏览器。两者背后都是同一个
FastAPI 服务，数据与页面完全一致。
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

import argparse
import inspect
import json
import os
import platform
import shutil
import socket
import threading
import time
import traceback
import urllib.request

import uvicorn

from app.config import settings
from app.main import app
from app.utils.browser import notify_user, open_url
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
    """无控制台启动失败时把堆栈写到文件。"""
    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        (settings.log_dir / "desktop_error.log").write_text(
            traceback.format_exc(), encoding="utf-8"
        )
    except OSError:
        pass


def _show_open_failure(home: str) -> None:
    """浏览器打不开时，至少让用户看到地址和日志位置。"""
    notify_user(
        "CPE 实时路测轨迹追踪",
        "服务已经启动，但无法自动打开浏览器。\n\n"
        f"请手动在浏览器访问：\n{home}\n\n"
        f"日志目录：{settings.log_dir}",
    )


def _log_url_failure(home: str, reason: str) -> None:
    logger.error(f"{reason}：{home}")
    _show_open_failure(home)


def _install_gi_webkit_fallback() -> None:
    """让 pywebview 4.x 在只有 WebKit2 4.0 的系统上也能加载。

    Ubuntu 20.04 只有 WebKit2 4.0 / Soup 2.4；pywebview 4.4 的 except 分支
    仍然硬编码 4.1，导致 import 失败。这里在 gi.require_version 层做映射。
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        import gi
    except Exception:  # noqa: BLE001
        return
    if getattr(gi, "_cpe_webkit_fallback", False):
        return

    original = gi.require_version

    def require_version(namespace: str, version: str) -> None:
        try:
            original(namespace, version)
            return
        except ValueError:
            if namespace == "WebKit2" and version == "4.1":
                original(namespace, "4.0")
                return
            if namespace == "Soup" and version == "3.0":
                original(namespace, "2.4")
                return
            raise

    gi.require_version = require_version  # type: ignore[assignment]
    gi._cpe_webkit_fallback = True  # type: ignore[attr-defined]


def run_browser_mode(preferred_port: int) -> int:
    """启动服务并用系统浏览器打开界面。"""
    host = "127.0.0.1"
    if _port_open(host, preferred_port) and _our_server_running(host, preferred_port):
        home = f"http://{host}:{preferred_port}"
        logger.info(f"检测到已运行的服务，直接打开界面：{home}")
        if not open_url(home):
            _log_url_failure(home, "未能自动打开浏览器")
        return 0

    port = _pick_port(host, preferred_port)
    home = f"http://{host}:{port}"
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=settings.log_level.lower(),
        access_log=False,
    )
    server = uvicorn.Server(config)

    def _open_when_ready() -> None:
        if _wait_http_ready(f"{home}/api/v1/health", timeout=30.0):
            if not open_url(home):
                _log_url_failure(home, "未能自动打开浏览器")
        else:
            logger.error("服务启动超时")
            notify_user(
                "CPE 实时路测轨迹追踪",
                "服务启动超时，界面未打开。\n\n"
                f"请检查日志：{settings.log_dir / 'tracker.log'}",
            )

    threading.Thread(target=_open_when_ready, name="open-browser", daemon=True).start()
    logger.info(f"浏览器模式启动服务：{home}")

    try:
        server.run()
    except SystemExit as exc:
        # uvicorn 在端口绑定失败时直接 sys.exit(1)
        _log_url_failure(home, f"服务启动失败（退出码 {exc.code}）")
        return 1
    except KeyboardInterrupt:
        logger.info("收到中断信号，正在退出")
        return 130
    logger.info("服务已退出")
    return 0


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

    def choose_open_path(self, file_types=None) -> dict[str, object]:
        """弹出打开文件对话框，返回用户选择的文件路径。

        用于桌面窗口下的「导入文件」：WebKitGTK 后端不支持 <input type="file">
        触发原生文件选择框（点击无反应），这里改用 pywebview 的 OPEN_DIALOG，
        前端拿到路径后再走「按路径导入」接口。

        Args:
            file_types: 可选，前端传入的字符串列表，形如
                ["CSV 文件 (*.csv)", "所有文件 (*.*)"]
                会转成 tuple 透传给 create_file_dialog。
        """
        try:
            import webview

            window = webview.windows[0] if webview.windows else None
            if window is None:
                return {"ok": False, "error": "窗口尚未就绪"}
            if file_types:
                # pywebview 的 file_types 是字符串元组，每个元素形如
                # "描述 (*.ext1;*.ext2)"。前端 JSON 传过来是 list，转 tuple。
                ft = tuple(str(x) for x in file_types)
                result = window.create_file_dialog(webview.OPEN_DIALOG, file_types=ft)
            else:
                result = window.create_file_dialog(webview.OPEN_DIALOG)
        except Exception as exc:  # noqa: BLE001 - 对话框异常不能中断导入
            logger.exception("打开文件选择对话框失败")
            return {"ok": False, "error": str(exc)}

        if not result:
            return {"ok": True, "canceled": True}
        path = result if isinstance(result, str) else result[0]
        return {"ok": True, "path": path}

    def choose_directory(self) -> dict[str, object]:
        """弹出目录选择对话框，返回用户选择的目录路径。

        用于「日志存储路径」等需要图形化选目录的场景。
        桌面窗口用系统原生目录选择器；浏览器模式下该方法不可用，
        前端会降级为手填路径输入框。
        """
        try:
            import webview

            window = webview.windows[0] if webview.windows else None
            if window is None:
                return {"ok": False, "error": "窗口尚未就绪"}
            result = window.create_file_dialog(webview.FOLDER_DIALOG)
        except Exception as exc:  # noqa: BLE001 - 对话框异常不能中断功能
            logger.exception("打开目录选择对话框失败")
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

    def write_binary(self, path: str, b64: str) -> dict[str, object]:
        """把导出的二进制内容（base64）写入用户选定的文件。

        统一导出 xlsx 是二进制格式，前端拿到 blob 后转 base64 传进来，
        这里解码落盘，绕过 WebKitGTK 不支持 <a download> 的限制。
        """
        import base64

        try:
            data = base64.b64decode(b64)
            Path(path).write_bytes(data)
        except Exception as exc:  # noqa: BLE001
            logger.exception("写入导出二进制文件失败")
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "path": path}


def run_window_mode(preferred_port: int) -> int:
    """启动服务并用 pywebview 独立窗口显示；失败时退回浏览器。"""
    _install_gi_webkit_fallback()
    host = "127.0.0.1"
    owned_server = False
    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None

    if _port_open(host, preferred_port) and _our_server_running(host, preferred_port):
        port = preferred_port
        logger.info(f"检测到已运行的服务，直接复用：http://{host}:{port}")
    else:
        port = _pick_port(host, preferred_port)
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
        _log_url_failure(home, "服务启动超时")
        if server_thread is not None:
            server_thread.join()
        return 1

    try:
        import webview
    except Exception as exc:  # noqa: BLE001
        logger.error(f"pywebview 不可用，改用系统浏览器：{exc}")
        if not open_url(home):
            _log_url_failure(home, "未能自动打开浏览器")
        if server_thread is not None:
            server_thread.join()
        return 0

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
        start_kwargs: dict[str, object] = {"debug": False}
        if "icon" in inspect.signature(webview.start).parameters:
            icon = app_root() / "assets" / (
                "icon.ico" if sys.platform == "win32" else "icon.png"
            )
            if icon.exists():
                start_kwargs["icon"] = str(icon)
        webview.start(**start_kwargs)
    except Exception:  # noqa: BLE001
        logger.exception("桌面窗口启动失败，改用系统浏览器")
        _write_startup_error()
        if not open_url(home):
            _log_url_failure(home, "未能自动打开浏览器")
        if server_thread is not None:
            server_thread.join()
        return 1
    finally:
        if owned_server and server is not None:
            server.should_exit = True
            if server_thread is not None:
                server_thread.join(timeout=5)

    logger.info("桌面窗口已关闭")
    return 0


def _browser_openers() -> str:
    """列出当前系统可用的浏览器打开命令，供诊断输出。"""
    names = (
        "xdg-open",
        "gio",
        "sensible-browser",
        "x-www-browser",
        "firefox",
        "chromium",
        "chromium-browser",
        "google-chrome",
        "microsoft-edge",
    )
    found = [name for name in names if shutil.which(name)]
    return ", ".join(found) or "（无）"


def run_doctor() -> int:
    """打印运行环境与最近日志，帮助定位「打不开」的原因。"""
    setup_logging()
    libc = platform.libc_ver()
    port = settings.port
    if _port_open("127.0.0.1", port):
        port_state = "已被占用"
        if _our_server_running("127.0.0.1", port):
            port_state += "（本程序已在运行）"
    else:
        port_state = "空闲"

    lines = [
        "CPE 实时路测轨迹追踪 - 诊断信息",
        f"版本        : {settings.app_version}",
        f"平台        : {platform.platform()}",
        f"Python      : {sys.version.split()[0]}",
        f"glibc       : {libc[1] if libc[0] == 'glibc' else '未知'}",
        f"打包运行    : {bool(getattr(sys, 'frozen', False))}",
        f"程序目录    : {app_root()}",
        f"数据目录    : {settings.data_dir}",
        f"日志目录    : {settings.log_dir}",
        f"前端目录    : {settings.web_dir}（存在={settings.web_dir.exists()}）",
        f"DISPLAY     : {os.environ.get('DISPLAY') or '（未设置）'}",
        f"WAYLAND     : {os.environ.get('WAYLAND_DISPLAY') or '（未设置）'}",
        f"会话类型    : {os.environ.get('XDG_SESSION_TYPE') or '（未知）'}",
        f"桌面环境    : {os.environ.get('XDG_CURRENT_DESKTOP') or '（未知）'}",
        f"浏览器命令  : {_browser_openers()}",
        f"端口 {port:<5} : {port_state}",
        "",
        "最近日志（tracker.log）：",
    ]
    log_file = settings.log_dir / "tracker.log"
    try:
        tail = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-25:]
        lines.extend(tail or ["（空）"])
    except OSError as exc:
        lines.append(f"（读取失败：{exc}）")

    print("\n".join(lines))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cpe-tracker",
        description="CPE 实时路测轨迹追踪系统",
    )
    parser.add_argument("--browser", action="store_true", help="强制使用系统浏览器界面")
    parser.add_argument("--window", action="store_true", help="强制使用独立窗口（需要 pywebview）")
    parser.add_argument("--port", type=int, help="覆盖监听端口（默认 8080）")
    parser.add_argument("--doctor", action="store_true", help="打印诊断信息后退出")
    parser.add_argument("--version", action="store_true", help="打印版本号后退出")
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行入口：异常时写日志并保留可诊断信息。"""
    args, _unknown = _build_parser().parse_known_args(argv)

    if args.version:
        print(settings.app_version)
        return 0
    if args.doctor:
        return run_doctor()
    if args.port:
        settings.port = args.port

    try:
        setup_logging()
        use_window = args.window or (
            not args.browser and sys.platform in ("win32", "darwin", "linux")
        )
        if use_window:
            return run_window_mode(settings.port)
        return run_browser_mode(settings.port)
    except KeyboardInterrupt:
        return 130
    except Exception:  # noqa: BLE001
        _write_startup_error()
        traceback.print_exc()
        notify_user(
            "CPE 实时路测轨迹追踪",
            "程序启动失败。\n\n"
            f"日志目录：{settings.log_dir}\n"
            f"错误文件：{settings.log_dir / 'desktop_error.log'}",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
