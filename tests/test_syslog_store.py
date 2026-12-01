"""日志库与指标筛选的单元测试。"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.services.syslog_importer import canon_host
from app.services.syslog_parser import (
    MetricSample,
    extract_metrics,
    merge_records,
    pair_at,
    parse_line,
    select_chart_metrics,
)
from app.services.syslog_store import SyslogStore


def _records():
    lines = [
        "2026-11-27 11:40:20 192.168.8.33 debug Jan  1 00:41:57 "
        "cpe_atd[1028]: Read[53]:^MONSC: NR,460,07,727968,1,14E9,9B,1,-86,-10,26\\nOK",
        "2026-11-27 11:40:24 192.168.8.33 debug Jan  1 00:42:00 "
        "cpe_sys_status[1024]: cpuusage:3.03%, memusage:26%, "
        "memfree:533148 kB,wan rx:112, tx:752",
        "2026-11-27 11:40:28 192.168.8.33 debug Jan  1 00:42:05 "
        "cpe_atd[1028]: Read[27]:^HCSQ: \"NR\",52,216,30\\nOK",
        "2026-11-27 11:40:29 192.168.8.33 warning Jan  1 00:42:06 "
        "cpe_atd[1028]: loop cereg failed 64",
    ]
    return [parse_line(x) for x in lines if parse_line(x)]


def test_store_roundtrip_and_bookmark(tmp_path):
    store = SyslogStore(tmp_path / "syslog.db")
    batch_id = store.create_batch("demo.tar.gz", "demo.tar.gz")
    recs = merge_records(_records())
    assert store.insert_events(batch_id, recs) == len(recs)

    metrics = []
    for rec in recs:
        metrics.extend(extract_metrics(rec))
    store.insert_metrics(batch_id, select_chart_metrics(metrics))
    store.insert_at(batch_id, pair_at(recs))

    snap = store.snapshot(batch_id)
    assert snap["batch"]["status"] == "pending"
    assert snap["event_total"] == len(recs)
    assert snap["stats"]["total"] == len(recs)
    host_metrics = snap["metrics"]["192.168.8.33"]
    assert host_metrics["rsrp"]["points"]
    assert host_metrics["wan_tx_bytes"]["points"]
    assert snap["at"]

    event_id = snap["events"][0]["id"]
    bm = store.add_bookmark(event_id, "重点")
    assert bm and bm["note"] == "重点"
    assert len(store.list_bookmarks(batch_id)) == 1
    updated = store.update_bookmark(bm["id"], "复核")
    assert updated and updated["note"] == "复核"
    store.delete_bookmark(bm["id"])
    assert store.list_bookmarks(batch_id) == []

    store.delete_batch(batch_id)
    assert store.get_batch(batch_id) is None


def test_export_events_returns_all_in_order(tmp_path):
    """export_events 应返回批次全部日志（升序、脱敏、字段完整）。"""
    store = SyslogStore(tmp_path / "syslog.db")
    batch_id = store.create_batch("demo", "demo.tar.gz")
    recs = merge_records(_records())
    store.insert_events(batch_id, recs)

    events = store.export_events(batch_id)
    assert len(events) == len(recs)
    # 升序
    ts_list = [e["ts"] for e in events]
    assert ts_list == sorted(ts_list)
    # 字段齐全
    for e in events:
        for key in ("ts", "host", "level", "proc", "message", "source"):
            assert key in e


def test_export_txt_and_reimport(tmp_path):
    """导出 txt 应可读、且原封不动再次导入能完整还原结构。"""
    from app.api.v1.syslog import _export_txt
    from app.services.syslog_parser import parse_lines

    events = [
        {"ts": "2026-11-27 11:40:20", "host": "192.168.8.33", "level": "debug",
         "proc": "cpe_atd", "direction": "R", "at_cmd": "MONSC", "message": "NR,460", "source": "live"},
        {"ts": "2026-11-27 11:40:24", "host": "192.168.8.33", "level": "warning",
         "proc": "cpe_atd", "direction": "", "at_cmd": "", "message": "cereg failed", "source": "live"},
    ]
    txt = _export_txt(events)
    assert "2026-11-27 11:40:20" in txt
    assert "cereg failed" in txt
    assert "NR,460" in txt

    # 原封不动再导入：结构应完整还原，不再退化成 monitor
    recs = list(parse_lines(txt.splitlines(), fmt="", source="live"))
    assert len(recs) == 2
    assert recs[0].host == "192.168.8.33"
    assert recs[0].level == "debug"
    assert recs[0].proc == "cpe_atd"
    assert recs[1].level == "warning"


def test_select_chart_metrics_prefers_monsc():
    t = datetime(2026, 11, 27, 11, 40, 20)
    metrics = [
        MetricSample(t, "BJ_CPE_S", "rsrp", -86, "dBm", "live", extra={"source_cmd": "MONSC"}),
        MetricSample(t, "BJ_CPE_S", "rsrp", -82, "dBm", "live", extra={"source_cmd": "CERSSI"}),
        MetricSample(t, "BJ_CPE_S", "rsrp", -83, "dBm", "live", extra={"source_cmd": "ANLEVEL"}),
        MetricSample(t, "BJ_CPE_S", "chip_temp_max", 34.1, "℃", "live", extra={"source_cmd": "CHIPTEMP"}),
    ]
    chosen = select_chart_metrics(metrics)
    rsrp = [m for m in chosen if m.kind == "rsrp"]
    assert len(rsrp) == 1
    assert rsrp[0].value == -86
    assert any(m.kind == "chip_temp_max" for m in chosen)


def test_canon_host_merges_ip_and_hostname():
    assert canon_host("192.168.8.33") == "BJ_CPE_S"
    assert canon_host("NJ_2W_CPE_M") == "NJ_2W_CPE"
    assert canon_host("127.0.0.1") == "127.0.0.1"
