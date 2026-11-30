"""delete_batch 接口：删除前停止绑定该批次的监听/补漏。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.api.v1.syslog import delete_batch
from app.services.syslog_receiver import SyslogReceiver
from app.services.syslog_backfill import SyslogBackfill
from app.services.syslog_store import SyslogStore


class _Backfill:
    def __init__(self, running, batch_id):
        self._running = running
        self._batch_id = batch_id
        self.stopped = False

    def status(self):
        return {"running": self._running, "batch_id": self._batch_id}

    def stop(self):
        self.stopped = True
        self._running = False


def test_delete_batch_stops_bound_receiver(tmp_path):
    store = SyslogStore(tmp_path / "syslog.db")
    receiver = SyslogReceiver(store)

    batch_id = receiver.start("127.0.0.1", 0, "live-del")
    try:
        backfill = _Backfill(False, None)
        result = asyncio.run(
            delete_batch(batch_id, store, receiver, backfill)
        )
        assert result["ok"] is True
        assert result["stopped_live"] is True
        assert result["stopped_backfill"] is False
        assert receiver.status()["running"] is False
        assert store.get_batch(batch_id) is None
    finally:
        if receiver.status()["running"]:
            receiver.stop()


def test_delete_batch_stops_bound_backfill(tmp_path):
    store = SyslogStore(tmp_path / "syslog.db")
    receiver = SyslogReceiver(store)
    batch_id = store.create_batch("x", "x")
    backfill = _Backfill(True, batch_id)

    result = asyncio.run(delete_batch(batch_id, store, receiver, backfill))
    assert result["ok"] is True
    assert result["stopped_live"] is False
    assert result["stopped_backfill"] is True
    assert backfill.stopped is True
    assert store.get_batch(batch_id) is None


def test_delete_batch_does_not_stop_other_batch(tmp_path):
    store = SyslogStore(tmp_path / "syslog.db")
    receiver = SyslogReceiver(store)

    live_batch = receiver.start("127.0.0.1", 0, "keep-me")
    other = store.create_batch("other", "other")
    try:
        backfill = _Backfill(False, None)
        result = asyncio.run(
            delete_batch(other, store, receiver, backfill)
        )
        assert result["ok"] is True
        assert result["stopped_live"] is False
        # 监听的是另一个批次，不应被停
        assert receiver.status()["running"] is True
        assert store.get_batch(other) is None
    finally:
        if receiver.status()["running"]:
            receiver.stop()
