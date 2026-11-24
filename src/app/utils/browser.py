"""打开系统默认浏览器，并在失败时给用户一个可见的提示。

Linux 下没有桌面窗口，程序只能依赖 ``xdg-open`` / ``gio`` / 浏览器可执行文件。
现场机器上这些命令未必齐全（最小安装、没有默认浏览器、从 root 启动等），
只调用一次 ``webbrowser.open`` 很容易出现「点了图标什么都没发生」。
这里按可靠性逐级尝试，并把最终 URL 用系统对话框/通知显示出来。
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import webbrowser
from collections.abc import Iterator

from app.utils.logging import logger


def _popen_kwargs() -> dict[str, object]:
    """Popen 的跨平台参数：脱离当前会话，避免阻塞调用方。"""
    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kwargs


def _spawn(cmd: list[str], wait: float = 2.0) -> bool:
    """启动命令并短暂等待，判断它是否明显失败。

    浏览器进程正常会持续运行（wait 超时即视为成功）；命令不存在、参数错误
    或 xdg-open 找不到处理程序时通常会在 2 秒内以非零码退出。
    """
    try:
        proc = subprocess.Popen(cmd, **_popen_kwargs())  # noqa: S603
    except (OSError, ValueError) as exc:
        logger.debug(f"启动命令失败 {cmd!r}: {exc}")
        return False
    try:
        rc = proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        return True
    if rc == 0:
        return True
    logger.debug(f"命令以退出码 {rc} 结束: {cmd!r}")
    return False


def _linux_candidates(url: str) -> Iterator[list[str]]:
    """按可靠性递降给出 Linux 下的打开命令。"""
    browser_env = os.environ.get("BROWSER", "")
    for entry in browser_env.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        try:
            parts = shlex.split(entry.replace("%s", url))
        except ValueError:
            continue
        if parts:
            if url not in parts:
                parts.append(url)
            yield parts

    known = (
        ("xdg-open", [url]),
        ("gio", ["open", url]),
        ("sensible-browser", [url]),
        ("x-www-browser", [url]),
        ("firefox", [url]),
        ("firefox-esr", [url]),
        ("chromium", [url]),
        ("chromium-browser", [url]),
        ("google-chrome", [url]),
        ("google-chrome-stable", [url]),
        ("microsoft-edge", [url]),
        ("microsoft-edge-stable", [url]),
        ("brave-browser", [url]),
        ("opera", [url]),
    )
    for name, args in known:
        if shutil.which(name):
            yield [name, *args]


def open_url(url: str) -> bool:
    """用系统默认方式打开 URL。

    Args:
        url: 要打开的本地地址。

    Returns:
        True 表示至少成功发起了一个打开动作。
    """
    if sys.platform == "win32":
        # os.startfile 底层是 ShellExecuteW；在后台线程里若当前线程未初始化
        # COM 单元会直接抛 OSError，表现为「浏览器没开且日志无输出」。
        try:
            import ctypes

            ctypes.windll.ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"CoInitializeEx 跳过: {exc}")

        try:
            os.startfile(url)  # noqa: S606
            logger.info(f"已打开浏览器: {url}")
            return True
        except OSError as exc:
            logger.debug(f"os.startfile 失败: {exc}")
        if _spawn(["cmd", "/c", "start", "", url], wait=1.5):
            logger.info(f"已打开浏览器(cmd start): {url}")
            return True

    elif sys.platform == "darwin":
        if _spawn(["open", url]):
            logger.info(f"已打开浏览器(open): {url}")
            return True

    else:
        for cmd in _linux_candidates(url):
            if _spawn(cmd):
                logger.info(f"已打开浏览器({cmd[0]}): {url}")
                return True

    # 最后交给 Python 标准库；返回值才是成败标志。
    try:
        if webbrowser.open(url):
            logger.info(f"已打开浏览器(webbrowser): {url}")
            return True
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"webbrowser.open 异常: {exc}")

    logger.warning(f"未能自动打开浏览器，请手动访问: {url}")
    return False


def _notify_windows(title: str, message: str) -> bool:
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, message, title, 0x40)  # MB_ICONINFORMATION
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"Windows 消息框失败: {exc}")
        return False


def _notify_linux(title: str, message: str) -> bool:
    candidates = (
        ["zenity", "--info", "--title", title, "--width", "560", "--text", message],
        ["kdialog", "--title", title, "--msgbox", message],
        ["xmessage", "-center", f"{title}\n\n{message}"],
        ["notify-send", "-a", "CPE Tracker", title, message],
    )
    for cmd in candidates:
        if shutil.which(cmd[0]) and _spawn(cmd, wait=1.0):
            return True
    return False


def notify_user(title: str, message: str) -> bool:
    """在图形环境里弹出一个用户能看到的提示。

    Args:
        title: 对话框标题。
        message: 正文，建议包含可复制的 URL 或日志路径。

    Returns:
        True 表示已成功发起提示。
    """
    logger.warning(f"{title}: {message}")
    print(f"{title}\n\n{message}", file=sys.stderr, flush=True)

    if sys.platform == "win32":
        return _notify_windows(title, message)
    if sys.platform == "darwin":
        script = f'display notification {message!r} with title {title!r}'
        return _spawn(["osascript", "-e", script], wait=1.0)
    return _notify_linux(title, message)


__all__ = ["notify_user", "open_url"]
