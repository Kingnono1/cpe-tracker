"""日志存储目录配置与日志库备份测试。"""

from __future__ import annotations

import sqlite3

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
