"""最小路测链路的单元测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from app.models.track import CSV_HEADER, TrackPoint
from app.repositories.csv_repo import CSVRepository
from app.repositories.sqlite_repo import SQLiteRepository
from app.services.geo_filter import check_point


def _point(**kwargs):
    base = {
        "timestamp": datetime(2026, 11, 22, 15, 0, 0),
        "longitude": 118.8183,
        "latitude": 31.8746,
        "rsrp": -85,
        "sinr": 18,
    }
    base.update(kwargs)
    return TrackPoint(**base)


def test_track_point_normalizes_and_exports_all_fields():
    p = TrackPoint(
        timestamp=datetime(2026, 11, 22, 15, 0, 0),
        longitude=118.8183,
        latitude=31.8746,
        rsrp="-85dBm",
        sinr="18 dB",
        rsrq="-10 dB",
        rssi="-60dBm",
        accuracy_m="5m",
        session_id="sess-1",
    )
    assert p.rsrp == -85
    assert p.sinr == 18
    assert p.rsrq == -10
    assert p.rssi == -60
    assert p.accuracy_m == 5
    assert len(p.to_csv_row()) == len(CSV_HEADER)
    assert p.to_csv_row()[-1] == "sess-1"


def test_gps_filter_accepts_normal_step_and_marks_jump_and_time_gap():
    t0 = datetime(2026, 11, 22, 15, 0, 0)
    prev = _point(timestamp=t0)

    normal = _point(timestamp=t0 + timedelta(seconds=1), longitude=118.8184)
    c1 = check_point(prev, normal)
    assert c1.valid and not c1.gap

    jump = _point(timestamp=t0 + timedelta(seconds=1), longitude=118.8283)
    c2 = check_point(prev, jump)
    assert not c2.valid and c2.gap

    late = _point(timestamp=t0 + timedelta(seconds=20))
    c3 = check_point(prev, late)
    assert c3.valid and c3.gap


def test_sqlite_filters_by_session_and_exports_all(tmp_path):
    repo = SQLiteRepository(tmp_path / "test.db")
    p1 = _point(session_id="s1")
    p2 = _point(session_id="s2", longitude=118.82)
    asyncio.run(repo.insert_many([p1, p2]))

    s1 = asyncio.run(repo.all_for_session("s1"))
    assert len(s1) == 1
    assert s1[0]["sid"] == "s1"

    s2 = asyncio.run(repo.recent(10, session_id="s2"))
    assert len(s2) == 1
    assert s2[0]["sid"] == "s2"


def test_csv_session_file_and_parse_roundtrip(tmp_path):
    repo = CSVRepository(tmp_path, "SN001", "sess-1")
    p = _point(session_id="sess-1", rsrq=-9, rssi=-61, accuracy_m=4)
    asyncio.run(repo.append_many([p]))

    text = repo.path.read_text(encoding="utf-8")
    assert "session_id" in text.splitlines()[0]
    parsed = CSVRepository.parse(text)
    assert len(parsed) == 1
    assert parsed[0]["sid"] == "sess-1"
    assert parsed[0]["rsrp"] == -85
    assert parsed[0]["sinr"] == 18
