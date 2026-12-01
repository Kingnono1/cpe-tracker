"""日志诊断「导出 TXT → 原封不动再导入」端到端闭环测试。

用户反馈：导出的 txt 原封不动导入竟然报错。本测试覆盖完整链路：
导入真实日志 -> 落库 -> 导出 txt -> 再导入 -> 校验结构完整还原。
"""

from __future__ import annotations

import time
from pathlib import Path

from app.api.v1.syslog import _export_txt
from app.services.syslog_importer import SyslogImporter, classify_file
from app.services.syslog_parser import parse_lines
from app.services.syslog_store import SyslogStore


def _sample_events():
    """构造含主机名/IP、AT、指标、无进程、无级别等多种形态的事件。"""
    return [
        {"ts": "2026-11-28 10:00:01", "host": "BJ_CPE_S", "level": "info",
         "proc": "cpe_atd", "direction": "R", "at_cmd": "^MONSC",
         "message": "Read[53]:^MONSC: NR,460,07,727968,1,14E9,9B,1,-86,-10,26",
         "source": "live"},
        {"ts": "2026-11-28 10:00:02", "host": "BJ_CPE_S", "level": "warning",
         "proc": "cpe_sys_status", "direction": "", "at_cmd": "",
         "message": "cpuusage:3.03%, memusage:26%, memfree:533148 kB,wan rx:112, tx:752",
         "source": "live"},
        {"ts": "2026-11-28 10:00:03", "host": "192.168.8.33", "level": "debug",
         "proc": "", "direction": "", "at_cmd": "",
         "message": "--- 设备静默 ---", "source": "live"},
        {"ts": "2026-11-28 10:00:04", "host": "NJ_2W_CPE", "level": "err",
         "proc": "goahead", "direction": "", "at_cmd": "",
         "message": "login failed", "source": "backfill"},
    ]


def test_export_txt_reimport_preserves_structure(tmp_path):
    """导出 txt 原封不动再导入，主机/级别/进程/消息/AT 应完整还原。"""
    events = _sample_events()
    txt = _export_txt(events)

    # 模拟完整导入链路：写文件 -> classify -> parse_lines
    f = tmp_path / "syslog_batch_1.txt"
    f.write_text(txt, encoding="utf-8")

    fmt = classify_file(f, f.name)
    # 导出文件名以 .txt 结尾，classify 返回 unknown，需按内容探测
    recs = list(parse_lines(f.read_text(encoding="utf-8").splitlines(), fmt=fmt))
    assert len(recs) == len(events)

    by_ts = {r.ts.strftime("%Y-%m-%d %H:%M:%S"): r for r in recs}
    # 主机名 host 不能丢成 monitor
    assert by_ts["2026-11-28 10:00:01"].host == "BJ_CPE_S"
    assert by_ts["2026-11-28 10:00:01"].level == "info"
    assert by_ts["2026-11-28 10:00:01"].proc == "cpe_atd"
    # AT 方向/命令由 Read 前缀自动重建
    assert by_ts["2026-11-28 10:00:01"].direction == "R"
    assert by_ts["2026-11-28 10:00:01"].at_cmd == "^MONSC"
    # 指标消息保留，可再次提取
    assert "^MONSC: NR,460" in by_ts["2026-11-28 10:00:01"].message
    # IP host 保留
    assert by_ts["2026-11-28 10:00:03"].host == "192.168.8.33"
    # 无进程、无级别兜底
    assert by_ts["2026-11-28 10:00:03"].proc == ""
    assert by_ts["2026-11-28 10:00:04"].level == "err"


def test_full_import_export_reimport_roundtrip(tmp_path):
    """真实导入器：导入 -> 导出 -> 再导入，全部走 SyslogImporter。"""
    store = SyslogStore(tmp_path / "syslog.db")
    importer = SyslogImporter(store, tmp_path / "imports")

    # 第一次：导入一个 live 日志文件
    src = tmp_path / "source.live.log"
    src.write_text(
        "2026-11-28 10:00:01 192.168.8.33 info cpe_atd: "
        "Read[53]:^MONSC: NR,460,07,727968,1,14E9,9B,1,-86,-10,26\n"
        "2026-11-28 10:00:02 192.168.8.33 warning cpe_sys_status: "
        "cpuusage:3.03%, memusage:26%, memfree:533148 kB,wan rx:112, tx:752\n",
        encoding="utf-8",
    )
    b1 = importer.start_import(src, "source.live.log", cleanup=False)
    _wait_done(store, b1)
    assert store.get_batch(b1)["status"] == "done"
    n1 = store.counts(b1)["events"]
    assert n1 == 2

    # 导出 txt
    events = store.export_events(b1)
    txt = _export_txt(events)
    out = tmp_path / "exported.txt"
    out.write_text(txt, encoding="utf-8")

    # 再导入导出的 txt
    b2 = importer.start_import(out, "exported.txt", cleanup=False)
    _wait_done(store, b2)
    assert store.get_batch(b2)["status"] == "done", store.get_batch(b2)["message"]
    n2 = store.counts(b2)["events"]
    assert n2 == 2

    # 校验再导入的批次结构
    snap = store.snapshot(b2)
    ev = {e["host"]: e for e in snap["events"]}
    # 导入时 canon_host 会把 192.168.8.33 规范成 BJ_CPE_S，这是预期行为
    assert "BJ_CPE_S" in ev
    # 指标重新提取成功
    assert snap["metrics"].get("BJ_CPE_S", {}).get("rsrp", {}).get("points")
    assert snap["at"]  # AT 组重建


def _wait_done(store: SyslogStore, batch_id: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        b = store.get_batch(batch_id)
        if b and b["status"] in ("done", "error"):
            return
        time.sleep(0.05)
    raise TimeoutError("导入超时")
