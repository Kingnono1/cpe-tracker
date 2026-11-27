"""syslog 解析核心的单元测试。"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.services.syslog_parser import (
    MetricSample,
    assign_backfill_times,
    compute_rates,
    detect_format,
    extract_metrics,
    mask_sensitive,
    merge_records,
    normalize_controls,
    normalize_level,
    pair_at,
    parse_line,
    parse_lines,
)


def test_mask_sensitive_login_password():
    text = "goahead: UserLogin, input=admin,Secret123"
    assert mask_sensitive(text) == "goahead: UserLogin, input=admin,******"
    assert "Secret123" not in mask_sensitive(text)


def test_detect_format_for_all_four_shapes():
    assert detect_format(
        "2026-11-27 11:40:18 192.168.8.33 debug Jan  1 00:41:55 "
        'cpe_atd[1028]: Read[27]:^HCSQ: "NR",52,216,30'
    ) == "live"
    assert detect_format(
        "2026-11-27 10:09:53 | Feb 16 12:43:21 NJ_2W_CPE user.info goahead: login"
    ) == "backfill"
    assert detect_format("Feb 16 12:35:38 NJ_2W_CPE user.info cpe_amp[1128]: ok") == "raw"
    assert detect_format(
        "2026-11-27 10:08:40 192.168.8.44 [debug] <udp> Feb 16 12:42:54 goahead: x"
    ) == "legacy"


def test_level_normalization_and_control_cleanup():
    assert normalize_level("user.warn") == "warning"
    assert normalize_level("ERROR") == "err"
    assert normalize_level("debug") == "debug"
    assert normalize_level("") == ""

    # ^MONSC 不能被当成回车
    assert "^MONSC" in normalize_controls("^MONSC: NR,460")
    assert normalize_controls("Read:x\\nOK") == "Read:x\nOK"
    assert normalize_controls("foo^M") == "foo\n"


def test_live_line_fields_and_time():
    rec = parse_line(
        "2026-11-27 11:40:18 192.168.8.33 debug Jan  1 00:41:55 "
        'cpe_atd[1028]: Read[27]:^HCSQ: "NR",52,216,30\\nOK'
    )
    assert rec is not None
    assert rec.host == "192.168.8.33"
    assert rec.level == "debug"
    assert rec.device_ts == "Jan  1 00:41:55"
    assert rec.proc == "cpe_atd"
    assert rec.pid == "1028"
    assert rec.direction == "R"
    assert rec.at_cmd == "^HCSQ"
    assert rec.ts == datetime(2026, 11, 27, 11, 40, 18)


def test_backfill_continuation_lines_are_merged():
    lines = [
        "2026-11-27 11:45:42 | Jan  1 00:46:56 1970 BJ_CPE_S "
        "cpe_atd[1028]: Read[64]:^CHIPTEMP: 361,363,369,374,360,360,380,380,370,380,370,380",
        "2026-11-27 11:45:42 | OK",
        "2026-11-27 11:45:42 | Jan  1 00:47:00 1970 BJ_CPE_S "
        "cpe_sys_status[1024]: cpuusage:1.03%, memusage:29%, "
        "memfree:511980 kB,wan rx:112, tx:752",
    ]
    recs = list(parse_lines(lines, source="backfill"))
    assert len(recs) == 2
    assert recs[0].host == "BJ_CPE_S"
    assert recs[0].proc == "cpe_atd"
    assert recs[0].frags == 1
    assert "OK" in recs[0].message
    assert recs[1].proc == "cpe_sys_status"


def test_monitoring_metrics_from_monsc_and_wan():
    nr = parse_line(
        "2026-11-27 11:40:20 192.168.8.33 debug Jan  1 00:41:57 "
        "cpe_atd[1028]: Read[53]:^MONSC: NR,460,07,727968,1,14E9,9B,1,-86,-10,26\\nOK"
    )
    assert nr is not None
    metrics = {m.kind: m.value for m in extract_metrics(nr)}
    assert metrics["rsrp"] == -86
    assert metrics["rsrq"] == -10
    assert metrics["sinr"] == 26

    status = parse_line(
        "2026-11-27 11:40:24 192.168.8.33 debug Jan  1 00:42:00 "
        "cpe_sys_status[1024]: cpuusage:3.03%, memusage:26%, "
        "memfree:533148 kB,wan rx:112, tx:752"
    )
    assert status is not None
    metrics = {m.kind: m.value for m in extract_metrics(status)}
    assert metrics["cpu_pct"] == 3.03
    assert metrics["mem_pct"] == 26
    assert metrics["wan_rx_bytes"] == 112
    assert metrics["wan_tx_bytes"] == 752


def test_lte_cerssi_and_anlevel_fallback():
    rec = parse_line(
        "2026-11-27 10:09:53 192.168.8.44 debug Feb 16 12:44:35 "
        "cpe_atd[1361]: Read[160]:^CERSSI: 0,0,255,-83,-4,2,99,32639,32639,4,"
        "-101,-127,-89,-122,4,-8,4,4,0,0,0\\n^ANLEVEL: 0,99,28,4,83,4"
    )
    assert rec is not None
    rsrp = [(m.kind, m.value, m.extra.get("source_cmd")) for m in extract_metrics(rec)]
    assert ("rsrp", -83.0, "CERSSI") in rsrp
    assert ("rsrq", -4.0, "CERSSI") in rsrp
    assert ("rsrp", -83.0, "ANLEVEL") in rsrp


def test_at_pairing_and_urc():
    lines = [
        "2026-11-27 11:40:17 192.168.8.33 debug Jan  1 00:41:54 "
        "cpe_atd[1028]: Write:AT^HCSQ?",
        "2026-11-27 11:40:18 192.168.8.33 debug Jan  1 00:41:55 "
        'cpe_atd[1028]: Read[27]:^HCSQ: "NR",52,216,30\\nOK',
        "2026-11-27 11:40:54 192.168.8.33 debug Jan  1 00:42:30 "
        "cpe_atd[1028]: Read[106]:^RSSI: 0\\n^CERSSI: 0,0,255,0,-83,-10,28",
    ]
    recs = [parse_line(x) for x in lines]
    exchanges = pair_at([r for r in recs if r is not None])
    assert len(exchanges) == 2
    assert exchanges[0].command == "AT^HCSQ"
    assert exchanges[0].status == "OK"
    assert exchanges[1].unsolicited is True
    assert exchanges[1].command == "^RSSI"


def test_rate_handles_wrap_and_reset():
    t0 = datetime(2026, 11, 27, 19, 48, 44)
    samples = [
        MetricSample(t0, "h", "wan_rx_bytes", 28216),
        MetricSample(t0, "h", "wan_tx_bytes", 905577368),
        MetricSample(t0 + timedelta(seconds=60), "h", "wan_rx_bytes", 63352),
        MetricSample(t0 + timedelta(seconds=60), "h", "wan_tx_bytes", 2562011376),
        MetricSample(t0 + timedelta(seconds=120), "h", "wan_rx_bytes", 98488),
        MetricSample(t0 + timedelta(seconds=120), "h", "wan_tx_bytes", 4217993816),
        # 回绕：4217993816 + 1.65e9 超过 2^32
        MetricSample(t0 + timedelta(seconds=180), "h", "wan_rx_bytes", 133624),
        MetricSample(t0 + timedelta(seconds=180), "h", "wan_tx_bytes", 1579246908),
        # 复位：接口重建，计数器归零
        MetricSample(t0 + timedelta(seconds=240), "h", "wan_rx_bytes", 0),
        MetricSample(t0 + timedelta(seconds=240), "h", "wan_tx_bytes", 0),
    ]
    rates = compute_rates(samples)
    tx = [r.value for r in rates if r.kind == "wan_tx_mbps" and r.ts == t0 + timedelta(seconds=180)]
    assert len(tx) == 1
    assert 200 < tx[0] < 240  # ≈220 Mbps
    assert not [r for r in rates if r.ts == t0 + timedelta(seconds=240)]


def test_backfill_batch_time_is_anchored_to_last_record():
    lines = [
        "2026-11-27 11:45:42 | Jan  1 00:46:56 1970 H cpe_atd[1]: a",
        "2026-11-27 11:45:42 | Jan  1 00:47:00 1970 H cpe_atd[1]: b",
        "2026-11-27 11:45:42 | Jan  1 00:47:05 1970 H cpe_atd[1]: c",
    ]
    recs = list(parse_lines(lines, source="backfill"))
    assign_backfill_times(recs)
    assert [r.ts for r in recs] == [
        datetime(2026, 11, 27, 11, 45, 33),
        datetime(2026, 11, 27, 11, 45, 37),
        datetime(2026, 11, 27, 11, 45, 42),
    ]


def test_backfill_clock_jump_keeps_segments_in_order():
    lines = [
        "2026-11-27 19:41:35 | Jan  1 00:40:00 1970 H cpe_atd[1]: a",
        "2026-11-27 19:41:35 | Jan  1 00:41:00 1970 H cpe_atd[1]: b",
        "2026-11-27 19:41:35 | Nov 27 11:38:00 2026 H cpe_atd[1]: c",
    ]
    recs = list(parse_lines(lines, source="backfill"))
    assign_backfill_times(recs)
    times = [r.ts for r in recs]
    assert times[0] < times[1] < times[2]
    assert times[2] == datetime(2026, 11, 27, 19, 41, 35)


def test_merge_prefers_live_and_dedups_year():
    live = parse_line(
        "2026-11-27 11:40:18 192.168.8.33 debug Jan  1 00:41:55 "
        "cpe_atd[1028]: Read[27]:^HCSQ: \"NR\",52,216,30\\nOK"
    )
    backfill = list(
        parse_lines(
            [
                "2026-11-27 11:45:42 | Jan  1 00:41:55 1970 192.168.8.33 "
                "cpe_atd[1028]: Read[27]:^HCSQ: \"NR\",52,216,30"
            ],
            source="backfill",
        )
    )[0]
    assert live is not None
    merged = merge_records([backfill, live])
    assert len(merged) == 1
    assert merged[0].source == "live"
