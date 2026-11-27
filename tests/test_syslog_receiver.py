"""实时接收器的单元测试（不依赖外网 UDP 回环）。"""

from __future__ import annotations

import time

from app.services.syslog_receiver import (
    LiveAtAssembler,
    LiveRateTracker,
    SyslogReceiver,
)
from app.services.syslog_store import SyslogStore
from app.services.syslog_parser import parse_line


def test_live_receiver_packet_to_store(tmp_path):
    store = SyslogStore(tmp_path / "syslog.db")
    receiver = SyslogReceiver(store)
    batch_id = receiver.start("127.0.0.1", 0, "live-test")
    try:
        receiver._handle_packet(
            "192.168.8.33",
            b'<14>Jan  1 00:41:52 cpe_atd[1028]: Read[53]:'
            b"^MONSC: NR,460,07,727968,1,14E9,9B,1,-86,-10,26",
        )
        receiver._handle_packet(
            "192.168.8.33",
            b"<14>Jan  1 00:42:00 cpe_sys_status[1024]: "
            b"cpuusage:3.03%, memusage:26%, memfree:533148 kB,wan rx:112, tx:752",
        )
        time.sleep(0.7)
        snap = store.snapshot(batch_id, limit=100, at_limit=100)
        assert snap["event_total"] == 2
        assert any(e["proc"] == "cpe_atd" for e in snap["events"])
        assert snap["metrics"]["BJ_CPE_S"]["rsrp"]["points"][0][1] == -86
        assert snap["at"]
    finally:
        receiver.stop()
    assert store.get_batch(batch_id)["status"] == "done"


def test_live_at_assembler_pairs_write_read():
    asm = LiveAtAssembler()
    w = parse_line(
        "2026-11-28 00:00:00 192.168.8.33 debug Jan  1 00:41:54 "
        "cpe_atd[1028]: Write:AT^HCSQ?"
    )
    r = parse_line(
        "2026-11-28 00:00:01 192.168.8.33 debug Jan  1 00:41:55 "
        'cpe_atd[1028]: Read[27]:^HCSQ: "NR",52,216,30\\nOK'
    )
    assert w is not None and r is not None
    assert asm.feed(w) == []
    out = asm.feed(r)
    assert len(out) == 1
    assert out[0].command == "AT^HCSQ"
    assert out[0].status == "OK"


def test_live_rate_tracker_emits_when_two_samples():
    tracker = LiveRateTracker()
    t0 = parse_line(
        "2026-11-28 00:00:00 192.168.8.33 debug Jan  1 00:00:00 "
        "cpe_sys_status[1]: cpuusage:1%, memusage:10%, memfree:1 kB,wan rx:0, tx:0"
    )
    t1 = parse_line(
        "2026-11-28 00:01:00 192.168.8.33 debug Jan  1 00:01:00 "
        "cpe_sys_status[1]: cpuusage:1%, memusage:10%, memfree:1 kB,wan rx:1500000, tx:3000000"
    )
    from app.services.syslog_parser import extract_metrics

    assert t0 is not None and t1 is not None
    tracker.feed(extract_metrics(t0))
    rates = tracker.feed(extract_metrics(t1))
    kinds = {m.kind for m in rates}
    assert "wan_rx_mbps" in kinds
    assert "wan_tx_mbps" in kinds
