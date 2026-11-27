"""HTTP 补漏、CPE 自动配置和原始日志行解析的测试。"""

from __future__ import annotations

from datetime import datetime

from app.services.syslog_backfill import SyslogBackfill, _parse_device_line
from app.services.syslog_device import CPEWebClient
from app.services.syslog_receiver import LiveAtAssembler, LiveRateTracker
from app.services.syslog_store import SyslogStore


def test_parse_device_line_with_and_without_host():
    a = _parse_device_line(
        "Feb 16 12:43:21 NJ_2W_CPE user.debug cpe_atd[1361]: "
        'Read[27]:^HCSQ: "LTE",64,58,111,34',
        datetime(2026, 11, 28, 0, 0, 0),
        "192.168.8.1",
    )
    assert a is not None
    assert a.host == "192.168.8.1"
    assert a.level == "debug"
    assert a.proc == "cpe_atd"
    assert a.direction == "R"

    b = _parse_device_line(
        "Jan  1 00:41:52 cpe_atd[1028]: Write:AT^HCSQ?",
        datetime(2026, 11, 28, 0, 0, 0),
        "192.168.8.33",
    )
    assert b is not None
    assert b.host == "BJ_CPE_S"
    assert b.proc == "cpe_atd"
    assert b.direction == "W"

    c = _parse_device_line(
        "Feb 16 12:35:21 NJ_2W_CPE kernel: [    1.331133] Booting Linux",
        datetime(2026, 11, 28, 0, 0, 0),
        "192.168.8.1",
    )
    assert c is not None
    assert c.proc == "kernel"


def test_backfill_ingest_adds_events_metrics_and_at(tmp_path):
    store = SyslogStore(tmp_path / "syslog.db")
    batch_id = store.create_batch("pull-test", "pull://x")
    store.update_batch(batch_id, status="live")
    bf = SyslogBackfill(store)
    bf._host = "192.168.8.1"
    bf._batch_id = batch_id
    bf._running = True
    raw = (
        b"Feb 16 12:43:21 NJ_2W_CPE user.debug cpe_atd[1361]: "
        b"Read[53]:^MONSC: NR,460,07,727968,1,14E9,9B,1,-86,-10,26\n"
        b"Feb 16 12:43:22 NJ_2W_CPE user.info goahead: UserLogin OK, user: admin\n"
        b"Feb 16 12:43:23 NJ_2W_CPE cpe_sys_status[1024]: "
        b"cpuusage:3.03%, memusage:26%, memfree:533148 kB,wan rx:112, tx:752\n"
    )
    n = bf._ingest(batch_id, raw, LiveAtAssembler(), LiveRateTracker())
    assert n == 3
    snap = store.snapshot(batch_id, limit=100, at_limit=100)
    assert snap["event_total"] == 3
    assert snap["metrics"]["192.168.8.1"]["rsrp"]["points"][0][1] == -86
    assert snap["at"]
    assert "Read[" not in snap["at"][0]["response"]
    assert store.get_batch(batch_id)["unique_count"] == 3


class _Resp:
    def __init__(self, body: bytes, location: str = ""):
        self.body = body
        self.headers = {"Location": location} if location else {}
        self.status = 200

    def read(self):
        return self.body


class _FakeOpener:
    def __init__(self):
        self.calls: list[str] = []

    def open(self, req, timeout=None):
        url = getattr(req, "full_url", str(req))
        self.calls.append(url)
        if "/goform/UserLogin" in url:
            return _Resp(b"", "/main.asp")
        if "/frame/main.asp" in url:
            return _Resp(
                b'<input name="log_remote_server" value="192.168.1.10:5515">'
                b'<input name="log_remote_enable" value="yes" checked>'
            )
        if "/goform/down" in url:
            return _Resp(b"Feb 16 12:43:21 NJ_2W_CPE user.info goahead: UserLogin OK\n")
        return _Resp(b"ok")


def test_device_client_points_remote_log_and_reads_back():
    cli = CPEWebClient("127.0.0.1", "admin", "xx")
    fake = _FakeOpener()
    cli.opener = fake
    cli.login()
    result = cli.point_remote_log("192.168.1.10", 5515, "UDP")
    assert result["ok"] is True
    assert result["readback"] == "192.168.1.10:5515"
    assert cli.fetch_sys_log().startswith(b"Feb 16")
    assert any("/goform/saveGeneralOpt" in u for u in fake.calls)
