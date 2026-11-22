"""程序资源目录与可写数据目录。

开发、便携、安装三种模式必须分开：
- 程序资源（web/assets）来自只读的程序目录；
- 数据（data/logs/tiles/.env）写到用户可写目录。

这样安装到 Program Files 后不会因为写权限失败，也不会在升级/卸载时
误删用户的路测数据。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "CPE-Tracker"


def is_frozen() -> bool:
    """是否运行在 PyInstaller 打包后的程序里。"""
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """程序资源根目录。

    - 源码模式：项目根目录（cpe_tracker/）
    - PyInstaller：sys._MEIPASS（one-folder 的 _internal 或 one-file 解压目录）
    """
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    # src/app/paths.py -> src/app -> src -> cpe_tracker
    return Path(__file__).resolve().parents[2]


def _portable() -> bool:
    """exe 旁边有 portable.flag 时，数据写在 exe 旁边。"""
    return is_frozen() and (Path(sys.executable).parent / "portable.flag").exists()


def data_root() -> Path:
    """可写数据根目录。

    优先级：
    1. CPE_DATA_DIR 环境变量（测试/特殊部署）
    2. CPE_DEV=1 -> 项目内 data_dev/
    3. 便携模式 -> exe 所在目录
    4. Windows -> %LOCALAPPDATA%\\CPE-Tracker
    5. macOS -> ~/Library/Application Support/CPE-Tracker
    6. Linux -> $XDG_DATA_HOME/cpe-tracker 或 ~/.local/share/cpe-tracker
    """
    env = os.environ.get("CPE_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()

    if os.environ.get("CPE_DEV") == "1":
        return app_root() / "data_dev"

    if _portable():
        return Path(sys.executable).parent

    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME

    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "cpe-tracker"


def env_path() -> Path:
    """运行期 .env 路径（用户数据目录）。"""
    return data_root() / ".env"


def resource_path(*parts: str) -> Path:
    """拼出程序资源路径，例如 resource_path("web", "index.html")。"""
    return app_root().joinpath(*parts)


def runtime_mode() -> str:
    """当前运行模式，用于界面徽标和日志。

    Returns:
        dev       : CPE_DEV=1，run_dev.bat/run_dev.sh
        source    : 源码运行，例如 run_desktop.bat
        portable  : PyInstaller 便携版（exe 旁有 portable.flag）
        packaged  : PyInstaller/安装版
    """
    if is_frozen():
        return "portable" if _portable() else "packaged"
    if os.environ.get("CPE_DEV") == "1":
        return "dev"
    return "source"
