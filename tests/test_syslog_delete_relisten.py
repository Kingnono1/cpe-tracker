"""复现「删除日志批次后再开始监听，无日志输出」的完整闭环测试。

覆盖两条路径：
1. 删除当前批次后，前端重新点「开始监听」——后端应能新建批次并正常收包。
2. 监听中删除该批次（边界），再停止——不应残留孤儿数据或报错。
"""

from __future__ import annotations

import time

from app.services.syslog_receiver import SyslogReceiver
from app.services.syslog_store import SyslogStore


def _packet(src="192.168.8.33"):
    return (
        src,
        b"<14>Jan  1 00:41:52 cpe_atd[1028]: Read[53]:"
        b"^MONSC: NR,460,07,727968,1,14E9,9B,1,-86,-10,26",
    )


def test_delete_then_relisten_yields_logs(tmp_path):
    """删除批次后再次 start()，应产生新批次并正常入库。"""
    store = SyslogStore(tmp_path / "syslog.db")
    receiver = SyslogReceiver(store)

    # 第一次监听
    b1 = receiver.start("127.0.0.1", 0, "first")
    receiver._handle_packet(*_packet())
    time.sleep(0.7)
    assert store.get_batch(b1)["status"] == "live"
    receiver.stop()
    assert store.get_batch(b1)["status"] == "done"

    # 用户删除该批次
    store.delete_batch(b1)
    assert store.get_batch(b1) is None

    # 再次点「开始监听」
    b2 = receiver.start("127.0.0.1", 0, "second")
    try:
        assert b2 != b1
        receiver._handle_packet(*_packet())
        time.sleep(0.7)
        snap = store.snapshot(b2, limit=100, at_limit=100)
        assert snap, "新批次快照应为空字典之外的正常结果"
        assert snap["event_total"] >= 1, "删除后重听应能收到日志"
    finally:
        receiver.stop()


def test_delete_live_batch_then_stop_no_orphan(tmp_path):
    """监听中删除批次再 stop，不应抛错或残留孤儿 log_event。"""
    store = SyslogStore(tmp_path / "syslog.db")
    receiver = SyslogReceiver(store)

    b = receiver.start("127.0.0.1", 0, "live-delete")
    receiver._handle_packet(*_packet())
    time.sleep(0.3)

    # 监听中直接删批次
    store.delete_batch(b)
    assert store.get_batch(b) is None

    receiver.stop()  # 不应抛异常

    # 数据库里不应残留指向已删除批次的孤儿事件
    conn = store._conn()
    orphans = conn.execute(
        "SELECT COUNT(*) FROM log_event WHERE batch_id=?", (b,)
    ).fetchone()[0]
    assert orphans == 0, f"残留 {orphans} 条孤儿事件"


def test_relisten_after_delete_reuses_port(tmp_path):
    """stop -> 删除 -> 再 start，端口应能重新绑定。"""
    store = SyslogStore(tmp_path / "syslog.db")
    receiver = SyslogReceiver(store)

    b1 = receiver.start("127.0.0.1", 5515, "p1")
    receiver.stop()
    store.delete_batch(b1)

    b2 = receiver.start("127.0.0.1", 5515, "p2")
    try:
        assert b2 != b1
        assert receiver.status()["running"]
    finally:
        receiver.stop()


def test_store_write_to_deleted_batch_no_orphan(tmp_path):
    """防御性：批次不存在时，insert_* 应静默跳过，不产生孤儿数据。"""
    from app.services.syslog_parser import parse_line

    store = SyslogStore(tmp_path / "syslog.db")
    batch_id = store.create_batch("x", "x")
    rec = parse_line(
        "2026-11-28 00:00:00 192.168.8.33 debug Jan  1 00:41:52 "
        "cpe_atd[1028]: Read[53]:^MONSC: NR,460,07,727968,1,14E9,9B,1,-86,-10,26"
    )
    store.delete_batch(batch_id)

    assert store.insert_events(batch_id, [rec]) == 0
    assert store.insert_live_event(batch_id, rec) is None
    assert store.insert_metrics(batch_id, []) == 0
    assert store.insert_at(batch_id, []) == 0

    conn = store._conn()
    orphans = conn.execute("SELECT COUNT(*) FROM log_event").fetchone()[0]
    assert orphans == 0

