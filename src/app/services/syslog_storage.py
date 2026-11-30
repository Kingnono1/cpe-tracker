"""日志库存储目录配置。

默认在 ``<data>/syslog``；用户可以通过界面改成其他可写目录。
配置本身始终保存在默认目录，换目录后重启生效。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from app.utils.logging import logger


def _desktop_like(path: Path) -> bool:
    """判断路径是否落在桌面/主目录根/系统根等不宜放日志库的位置。

    日志库散落到桌面是高频误操作：目录选择框默认落在桌面，用户点确定
    就把 imports/syslog.db 写到了桌面。这里对可疑位置返回 True 提示。
    """
    name = path.name.lower()
    if name in {"desktop", "桌面"}:
        return True
    # 主目录根 / 系统根：路径自身等于 home 或根
    home = Path.home()
    if path == home or path == Path(path.anchor):
        return True
    return False


class SyslogStorage:
    """读写 ``syslog/storage.json``，并提供目录校验。"""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.config_path = base_dir / "storage.json"
        self.base_dir.mkdir(parents=True, exist_ok=True)

    @property
    def default_dir(self) -> Path:
        return self.base_dir

    def current_dir(self) -> Path:
        """当前生效目录；配置损坏/不可写/指向桌面时回退默认目录。"""
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            raw = str(data.get("dir") or "").strip()
            if raw:
                path = Path(raw).expanduser().resolve()
                if _desktop_like(path):
                    logger.warning(f"自定义日志目录落在桌面/主目录，回退默认目录: {path}")
                    return self.base_dir
                if self._usable(path):
                    return path
                logger.warning(f"自定义日志目录不可用，回退默认目录: {path}")
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读取日志目录配置失败: {e}")
        return self.base_dir

    def set_dir(self, raw: str) -> Path:
        """保存新目录并返回规范化路径。拒绝相对路径与桌面/主目录根。"""
        stripped = (raw or "").strip()
        if not stripped:
            raise ValueError("目录不能为空")
        candidate = Path(stripped)
        # 拒绝相对路径：Path.resolve() 会基于当前工作目录展开，
        # 而 deb 从桌面图标启动时工作目录恰好是 $HOME/桌面，
        # 相对路径会被解析到桌面，导致 imports/syslog.db 散落桌面。
        if not candidate.is_absolute():
            raise ValueError(f"请填写绝对路径（当前为相对路径: {stripped}）")
        path = candidate.expanduser().resolve()
        if _desktop_like(path):
            raise ValueError(
                f"日志目录不能设在桌面或主目录根，请选择其他目录: {path}"
            )
        path.mkdir(parents=True, exist_ok=True)
        if not self._usable(path):
            raise ValueError(f"目录不可写: {path}")
        payload = {"dir": str(path)}
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)
        return path

    def reset(self) -> Path:
        """删除自定义目录配置，恢复默认。"""
        try:
            self.config_path.unlink()
        except FileNotFoundError:
            pass
        return self.base_dir

    @staticmethod
    def _usable(path: Path) -> bool:
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".cpe_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return True
        except OSError:
            return False


__all__ = ["SyslogStorage"]
