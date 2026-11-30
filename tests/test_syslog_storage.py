"""日志存储目录配置与日志库备份测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.services.syslog_storage import SyslogStorage
from app.services.syslog_store import SyslogStore


def test_storage_config_roundtrip(tmp_path):
    base = tmp_path / "base"
    storage = SyslogStorage(base)
    assert storage.current_dir() == base.resolve()

    custom = tmp_path / "custom logs"
    saved = storage.set_dir(str(custom))
    assert saved == custom.resolve()
    assert storage.current_dir() == custom.resolve()

    default = storage.reset()
    assert default == base
    assert storage.current_dir() == base.resolve()


def test_set_dir_rejects_relative_path(tmp_path):
    """相对路径必须拒绝：deb 从桌面启动时工作目录是桌面，会散落到桌面。"""
    storage = SyslogStorage(tmp_path / "base")
    with pytest.raises(ValueError):
        storage.set_dir("Desktop")
    with pytest.raises(ValueError):
        storage.set_dir("my logs")
    # 配置未被污染，仍回默认
    assert storage.current_dir() == (tmp_path / "base").resolve()


def test_set_dir_rejects_desktop(tmp_path):
    """桌面路径必须拒绝，避免 imports/syslog.db 散落桌面。"""
    storage = SyslogStorage(tmp_path / "base")
    for bad in ("Desktop", "桌面"):
        p = tmp_path / bad
        with pytest.raises(ValueError):
            storage.set_dir(str(p))
    # 也拒绝主目录根与文件系统根
    with pytest.raises(ValueError):
        storage.set_dir(str(Path.home()))
    with pytest.raises(ValueError):
        storage.set_dir(str(Path(Path.home().anchor)))


def test_current_dir_falls_back_when_desktop_configured(tmp_path):
    """storage.json 里已存在桌面路径时，current_dir 应回退默认目录。"""
    base = tmp_path / "base"
    storage = SyslogStorage(base)
    desktop = tmp_path / "桌面"
    storage.config_path.write_text(
        '{"dir": "%s"}' % str(desktop), encoding="utf-8"
    )
    assert storage.current_dir() == base.resolve()


def test_store_backup_creates_readable_copy(tmp_path):
    source = SyslogStore(tmp_path / "source" / "syslog.db")
    source.create_batch("demo", "x")
    target = tmp_path / "target" / "syslog.db"
    assert source.backup_to(target) is True
    assert target.exists()
    conn = sqlite3.connect(target)
    try:
        assert conn.execute("SELECT name FROM log_batch").fetchone()[0] == "demo"
    finally:
        conn.close()
