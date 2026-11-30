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
    # 最后两列是新增的 device_sn / crs（2.13 起）
    assert p.to_csv_row()[-2] == "unknown_sn"
    assert p.to_csv_row()[-1] == "wgs84"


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
    p = _point(session_id="sess-1", rsrq=-9, rssi=-61, accuracy_m=4, device_sn="SN001")
    asyncio.run(repo.append_many([p]))

    text = repo.path.read_text(encoding="utf-8")
    assert "session_id" in text.splitlines()[0]
    parsed = CSVRepository.parse(text)
    assert len(parsed) == 1
    assert parsed[0]["sid"] == "sess-1"
    assert parsed[0]["rsrp"] == -85
    assert parsed[0]["sinr"] == 18
    # 2.13 起：device_sn / crs 也要能完整还原（导出->导入对称）
    assert parsed[0]["sn"] == "SN001"
    assert parsed[0]["crs"] == "wgs84"


def test_csv_export_import_preserves_sn_and_crs():
    """导出再导入，device_sn 与 crs 应原样保留，保证地图显示一致。"""
    from app.api.v1.data import _csv_row

    # 模拟 DB 里读出的 wire 字典（含 sn / crs，非默认值）
    wire = {
        "t": "2026-11-28T12:00:00",
        "lon": 118.8183, "lat": 31.8746, "alt": 10.0,
        "pci": 246, "freq": "100", "rsrp": -85, "sinr": 18,
        "rsrq": -9, "rssi": -61, "acc": 4.0,
        "valid": True, "gap": False, "sid": "sess-9",
        "sn": "SN-REAL-001", "crs": "gcj02",
    }
    # 导出成 CSV 行（含表头）
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEADER)
    w.writerow(_csv_row(wire))
    csv_text = buf.getvalue()

    # 再导回
    parsed = CSVRepository.parse(csv_text)
    assert len(parsed) == 1
    assert parsed[0]["sn"] == "SN-REAL-001"
    assert parsed[0]["crs"] == "gcj02"
    assert parsed[0]["lon"] == 118.8183
    assert parsed[0]["pci"] == 246


def test_csv_parse_column_alias_compat():
    # 中文列名（经度/纬度）
    cn = "时间,经度,纬度,RSRP,SINR\n2026-11-28T12:00:00,118.8183,31.8746,-85,18\n"
    p = CSVRepository.parse(cn)
    assert len(p) == 1
    assert p[0]["lon"] == 118.8183
    assert p[0]["lat"] == 31.8746
    assert p[0]["rsrp"] == -85.0

    # 短列名（lon/lat）+ 别名（cellid / frequency / accuracy）
    short = "lon,lat,cellid,frequency,accuracy\n118.8183,31.8746,246,100,5\n"
    p2 = CSVRepository.parse(short)
    assert len(p2) == 1
    assert p2[0]["pci"] == 246
    assert p2[0]["freq"] == "100"
    assert p2[0]["acc"] == 5.0

    # 大小写不敏感（Longitude/Latitude）
    mixed = "Longitude,Latitude,RSRP\n118.8183,31.8746,-85\n"
    p3 = CSVRepository.parse(mixed)
    assert len(p3) == 1
    assert p3[0]["lon"] == 118.8183

    # 完全不认识的列名 -> 返回空（不崩溃）
    unknown = "foo,bar\n1,2\n"
    assert CSVRepository.parse(unknown) == []


def test_favorites_crud_and_note_update(tmp_path):
    repo = SQLiteRepository(tmp_path / "test.db")

    created = asyncio.run(
        repo.add_favorite(
            {
                "t": "2026-11-28T12:00:00",
                "lon": 118.8183,
                "lat": 31.8746,
                "rsrp": -85,
                "sinr": 18,
                "pci": 246,
                "dist_m": 123.4,
                "note": "",
            }
        )
    )
    assert created["id"] is not None
    assert created["lon"] == 118.8183
    assert created["note"] == ""

    fav_id = created["id"]

    # 无 PCI 点也能收藏：pci/dist_m/note 可省略
    created2 = asyncio.run(
        repo.add_favorite({"t": None, "lon": 118.82, "lat": 31.88})
    )
    assert created2["pci"] is None
    assert created2["dist_m"] is None

    items = asyncio.run(repo.list_favorites())
    # 倒序：后收藏的在前
    assert items[0]["id"] == created2["id"]
    assert len(items) == 2

    # 更新备注
    assert asyncio.run(repo.update_favorite_note(fav_id, "路口弱覆盖"))
    items = asyncio.run(repo.list_favorites())
    by_id = {it["id"]: it for it in items}
    assert by_id[fav_id]["note"] == "路口弱覆盖"
    assert by_id[created2["id"]]["note"] == ""

    # 删除
    assert asyncio.run(repo.delete_favorite(fav_id)) is True
    assert asyncio.run(repo.delete_favorite(fav_id)) is False
    assert len(asyncio.run(repo.list_favorites())) == 1


def test_no_gps_point_stores_signal_without_coord(tmp_path):
    """无 GPS 的点：经纬度为空但信号指标正常落库、导出、推送。"""
    repo = SQLiteRepository(tmp_path / "test.db")
    p = TrackPoint(
        timestamp=datetime(2026, 11, 22, 15, 0, 0),
        longitude=None,
        latitude=None,
        rsrp=-91,
        sinr=12,
        pci=245,
        session_id="s-nogps",
    )
    assert asyncio.run(repo.insert_many([p])) == 1

    rows = asyncio.run(repo.all_for_session("s-nogps"))
    assert len(rows) == 1
    assert rows[0]["lon"] is None
    assert rows[0]["lat"] is None
    assert rows[0]["rsrp"] == -91
    assert rows[0]["pci"] == 245

    # wire 与 CSV 行都不应因空坐标而崩溃，且信号字段保留
    wire = p.to_wire()
    assert wire["lon"] is None and wire["lat"] is None
    assert wire["rsrp"] == -91
    row = p.to_csv_row()
    assert row[1] == "" and row[2] == ""  # longitude/latitude 列为空串
    assert row[6] == -91  # rsrp 保留


def test_dual_cpe_fuses_gps_from_secondary():
    """双 CPE：主 CPE 无 GPS 时用从 CPE 坐标补全；主 CPE 有 GPS 则用主的。"""
    from app.services.sources.dual_cpe import DualCPESource
    from app.config import settings

    dual = DualCPESource(settings)

    class _Fake:
        def __init__(self, point, sn="s1"):
            self._p = point
            self.device_sn_value = sn
            self.host_value = "192.168.8.2"

        @property
        def device_sn(self):
            return self.device_sn_value

        @property
        def host(self):
            return self.host_value

        async def read(self):
            return self._p

        async def open(self):
            return None

        async def close(self):
            return None

        async def probe(self):
            return True

    def mk(rsrp, lon, lat):
        return TrackPoint(
            timestamp=datetime(2026, 11, 22, 15, 0, 0),
            longitude=lon,
            latitude=lat,
            rsrp=rsrp,
            sinr=10,
        )

    # 场景1：主 CPE 有 GPS -> 用主坐标
    dual._primary = _Fake(mk(-85, 118.1, 31.1), sn="MAIN")
    dual._secondary = _Fake(mk(-90, 119.9, 32.9), sn="SEC")
    dual._secondary_ready = True
    p1 = asyncio.run(dual.read())
    assert p1.longitude == 118.1 and p1.latitude == 31.1  # 主坐标
    assert p1.rsrp == -85  # 主信号

    # 场景2：主 CPE 无 GPS -> 用从 CPE 坐标补全
    dual._primary = _Fake(mk(-85, None, None), sn="MAIN")
    dual._secondary = _Fake(mk(-90, 119.9, 32.9), sn="SEC")
    dual._secondary_ready = True
    dual._last_gps = None
    p2 = asyncio.run(dual.read())
    assert p2.longitude == 119.9 and p2.latitude == 32.9  # 从坐标
    assert p2.rsrp == -85  # 主信号保留

    # 场景3：从 CPE 也未就绪 -> 保持无坐标（仅信号）
    dual._secondary_ready = False
    dual._last_gps = None
    p3 = asyncio.run(dual.read())
    assert p3.longitude is None and p3.latitude is None
    assert p3.rsrp == -85


def test_dual_cpe_secondary_status_observable():
    """从 CPE 状态应可观察：连接成功/失败、补坐标次数都能上报，便于前端诊断。"""
    from app.services.sources.dual_cpe import DualCPESource
    from app.config import settings

    dual = DualCPESource(settings)

    class _Fake:
        def __init__(self, point, sn="s1"):
            self._p = point
            self.device_sn_value = sn
            self.host_value = "192.168.8.2"

        @property
        def device_sn(self):
            return self.device_sn_value

        @property
        def host(self):
            return self.host_value

        async def read(self):
            return self._p

        async def open(self):
            return None

        async def close(self):
            return None

        async def probe(self):
            return True

    def mk(rsrp, lon, lat):
        return TrackPoint(
            timestamp=datetime(2026, 11, 22, 15, 0, 0),
            longitude=lon, latitude=lat, rsrp=rsrp, sinr=10,
        )

    dual._primary = _Fake(mk(-85, None, None), sn="MAIN")
    dual._secondary = _Fake(mk(-90, 119.9, 32.9), sn="SEC")
    dual._secondary_ready = True
    dual._last_gps = None

    # 未读从 CPE 前：补坐标计数 0，无最近坐标
    st0 = dual.secondary_status
    assert st0["ready"] is True
    assert st0["gps_fix_count"] == 0
    assert st0["last_lon"] is None

    # 主无 GPS 读一次后：从 CPE 补坐标，计数 +1，最近坐标被记录
    asyncio.run(dual.read())
    st1 = dual.secondary_status
    assert st1["gps_fix_count"] == 1
    assert st1["last_lon"] == 119.9
    assert st1["last_lat"] == 32.9
    assert st1["error"] is None


def test_apply_cpe_settings_keeps_dual_cpe_source_type():
    """连接主 CPE 后，若当前是「双 CPE」，数据源类型应保持 dual_cpe 而非切回 cpe。"""
    from app.config import SourceType, settings
    from app.services.collector import CollectorService

    class _BC:
        async def send_status(self, payload):
            return None

    class _Repo:
        pass

    col = CollectorService(settings, _BC(), _Repo())  # type: ignore[arg-type]
    col._source = None
    col._flush_pending = _AsyncNoop()  # type: ignore[assignment]

    # 用户已选「双 CPE」
    col._source_type = SourceType.DUAL_CPE
    asyncio.run(
        col.apply_cpe_settings(host="192.168.8.1", username="admin", password_enc="x")
    )
    assert col._source_type is SourceType.DUAL_CPE
    assert col._s.source_type is SourceType.DUAL_CPE

    # 用户当前是「自动」时，连接主 CPE 应切到 CPE
    col._source_type = SourceType.AUTO
    asyncio.run(
        col.apply_cpe_settings(host="192.168.8.1", username="admin", password_enc="x")
    )
    assert col._source_type is SourceType.CPE


class _AsyncNoop:
    async def __call__(self, *args, **kwargs):
        return None


def test_favorites_export_import_roundtrip(tmp_path):
    """收藏导出 CSV 再导入，应保留备注 note 与坐标等关键字段。"""
    import io
    import csv as _csv
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.v1.favorites import router, _FAVORITE_HEADER

    repo = SQLiteRepository(tmp_path / "fav.db")
    asyncio.run(
        repo.add_favorite(
            {
                "t": "2026-11-28T12:00:00",
                "lon": 118.8183,
                "lat": 31.8746,
                "rsrp": -85,
                "sinr": 18,
                "pci": 246,
                "dist_m": 123.4,
                "note": "路口弱覆盖，需复测",
            }
        )
    )

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.repo = repo
    client = TestClient(app)

    # 导出
    r = client.get("/api/v1/favorites/export.csv")
    assert r.status_code == 200
    rows = list(_csv.DictReader(io.StringIO(r.text)))
    assert len(rows) == 1
    assert rows[0]["note"] == "路口弱覆盖，需复测"
    assert float(rows[0]["lon"]) == 118.8183
    assert rows[0]["pci"] == "246"

    # 导出的表头应包含 note 列
    assert "note" in _FAVORITE_HEADER

    # 导入：清空库后导入，应还原 1 条收藏且备注保留
    repo2 = SQLiteRepository(tmp_path / "fav2.db")
    app2 = FastAPI()
    app2.include_router(router, prefix="/api/v1")
    app2.state.repo = repo2
    client2 = TestClient(app2)

    r2 = client2.post(
        "/api/v1/favorites/import",
        files={"file": ("favs.csv", r.text.encode("utf-8"), "text/csv")},
    )
    assert r2.status_code == 200
    items = r2.json()["items"]
    assert len(items) == 1
    assert items[0]["note"] == "路口弱覆盖，需复测"
    assert items[0]["lon"] == 118.8183
    assert items[0]["pci"] == 246


def test_favorites_import_path(tmp_path):
    """按本地路径导入收藏 CSV（桌面窗口模式走原生对话框后按路径导入）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.v1.favorites import router

    # 先造一个收藏导出 CSV 文件写到磁盘
    csv_path = tmp_path / "favs.csv"
    csv_path.write_text(
        "created_at,t,lon,lat,rsrp,sinr,pci,dist_m,note\n"
        "2026-11-29T10:00:00,2026-11-29T10:00:00,118.8183,31.8746,-85,18,246,123.4,路口弱覆盖\n",
        encoding="utf-8",
    )

    repo = SQLiteRepository(tmp_path / "fav.db")
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.repo = repo
    client = TestClient(app)

    r = client.post("/api/v1/favorites/import-path", json={"path": str(csv_path)})
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 1
    assert items[0]["note"] == "路口弱覆盖"
    assert items[0]["lon"] == 118.8183
    assert items[0]["pci"] == 246

    # 路径不存在时应返回 400
    r_missing = client.post(
        "/api/v1/favorites/import-path", json={"path": str(tmp_path / "nope.csv")}
    )
    assert r_missing.status_code == 400


def test_sectors_crud(tmp_path):
    """扇区：保存、列表、删除。"""
    repo = SQLiteRepository(tmp_path / "sect.db")
    created = asyncio.run(
        repo.save_sector(
            {"name": "", "lon": 118.8183, "lat": 31.8746, "azimuth": 120, "angle": 65, "radius_m": 500}
        )
    )
    assert created["id"] is not None
    assert created["azimuth"] == 120

    items = asyncio.run(repo.list_sectors())
    assert len(items) == 1
    assert items[0]["radius_m"] == 500

    assert asyncio.run(repo.delete_sector(created["id"])) is True
    assert asyncio.run(repo.list_sectors()) == []


def test_sectors_replace(tmp_path):
    """统一导入用 replace_sectors 整体替换。"""
    repo = SQLiteRepository(tmp_path / "sect2.db")
    asyncio.run(
        repo.save_sector(
            {"name": "old", "lon": 1, "lat": 2, "azimuth": 0, "angle": 60, "radius_m": 100}
        )
    )
    n = asyncio.run(
        repo.replace_sectors(
            [
                {"name": "a", "lon": 118.8, "lat": 31.8, "azimuth": 90, "angle": 65, "radius_m": 300},
                {"name": "b", "lon": 118.9, "lat": 31.9, "azimuth": 180, "angle": 90, "radius_m": 400},
            ]
        )
    )
    assert n == 2
    items = asyncio.run(repo.list_sectors())
    assert len(items) == 2
    names = {it["name"] for it in items}
    assert names == {"a", "b"}


def test_backup_xlsx_roundtrip(tmp_path):
    """统一 xlsx：收藏/轨迹/扇区三 sheet 往返。"""
    from app.api.v1.backup import _build_workbook, _parse_workbook

    favs = [{"t": "x", "lon": 1.1, "lat": 2.2, "rsrp": -90, "sinr": 10, "pci": 100, "dist_m": 50, "note": "n1"}]
    tracks = [{
        "t": "2026-11-29", "lon": 1.1, "lat": 2.2, "alt": 10, "pci": 100, "freq": "n1",
        "rsrp": -90, "sinr": 10, "rsrq": -5, "rssi": -60, "acc": 5,
        "valid": True, "gap": False, "sid": "s1", "sn": "sn1", "crs": "wgs84",
    }]
    sectors = [{"name": "a", "lon": 1.1, "lat": 2.2, "azimuth": 120, "angle": 65, "radius_m": 500}]

    data = _build_workbook(favs, tracks, sectors)
    f, t, s = _parse_workbook(data)
    assert len(f) == 1 and f[0]["note"] == "n1" and f[0]["pci"] == 100
    assert len(t) == 1 and t[0]["sn"] == "sn1" and t[0]["crs"] == "wgs84"
    assert len(s) == 1 and s[0]["azimuth"] == 120 and s[0]["radius_m"] == 500


def test_backup_export_import_endpoints(tmp_path):
    """统一导出/导入 HTTP 接口走通（含收藏落库、扇区替换、轨迹返回）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.backup import router as backup_router

    repo = SQLiteRepository(tmp_path / "bk.db")

    app = FastAPI()
    app.include_router(backup_router, prefix="/api/v1")
    app.state.repo = repo

    client = TestClient(app)

    # 导出改为前端把「当前页面数据」通过请求体传给后端，这里模拟前端提交：
    # 收藏 1 条、轨迹 1 点、扇区 1 个。
    payload = {
        "favorites": [
            {"t": None, "lon": 118.8183, "lat": 31.8746, "rsrp": -98, "sinr": 12,
             "pci": 100, "dist_m": 123.4, "note": "路口"}
        ],
        "tracks": [
            {"t": "2026-11-30 00:00:00", "lon": 118.8183, "lat": 31.8746, "alt": 12,
             "pci": 100, "freq": "1880", "rsrp": -98, "sinr": 12, "rsrq": -10,
             "rssi": -60, "acc": 3, "valid": True, "gap": False,
             "sid": "s1", "sn": "sn1", "crs": "wgs84"}
        ],
        "sectors": [
            {"name": "", "lon": 118.8183, "lat": 31.8746, "azimuth": 0, "angle": 65, "radiusM": 500}
        ],
    }
    r = client.post("/api/v1/backup/export", json=payload)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

    # 导出文件落盘后走 import-path 导入到一个干净 repo
    xlsx_path = tmp_path / "backup.xlsx"
    xlsx_path.write_bytes(r.content)

    repo2 = SQLiteRepository(tmp_path / "bk2.db")
    app2 = FastAPI()
    app2.include_router(backup_router, prefix="/api/v1")
    app2.state.repo = repo2
    client2 = TestClient(app2)

    r2 = client2.post("/api/v1/backup/import-path", json={"path": str(xlsx_path)})
    assert r2.status_code == 200
    body = r2.json()
    assert body["favorites"] >= 1
    assert body["sector_count"] >= 1
    assert len(asyncio.run(repo2.list_favorites())) >= 1
    assert len(asyncio.run(repo2.list_sectors())) >= 1


def test_replace_favorites_overwrites_instead_of_appending(tmp_path):
    """统一导入收藏应整体替换而非追加：重复导入不翻倍，空文件清空残留。"""
    repo = SQLiteRepository(tmp_path / "rf.db")

    # 库里已有 2 条旧收藏
    asyncio.run(
        repo.add_favorite({"t": None, "lon": 1.0, "lat": 1.0, "note": "old1"})
    )
    asyncio.run(
        repo.add_favorite({"t": None, "lon": 2.0, "lat": 2.0, "note": "old2"})
    )
    assert len(asyncio.run(repo.list_favorites())) == 2

    # 导入含 2 条新收藏的文件 -> 替换后仍应是 2 条（而非 4 条）
    n = asyncio.run(
        repo.replace_favorites(
            [
                {"t": None, "lon": 118.8, "lat": 31.8, "note": "new1"},
                {"t": None, "lon": 118.9, "lat": 31.9, "note": "new2"},
            ]
        )
    )
    assert n == 2
    items = asyncio.run(repo.list_favorites())
    assert len(items) == 2
    notes = {it["note"] for it in items}
    assert notes == {"new1", "new2"}

    # 导入空列表 -> 清空残留收藏
    asyncio.run(repo.replace_favorites([]))
    assert asyncio.run(repo.list_favorites()) == []


def test_replace_sectors_empty_clears(tmp_path):
    """统一导入空扇区应清空残留扇区（而非保留旧数据）。"""
    repo = SQLiteRepository(tmp_path / "rs.db")
    asyncio.run(
        repo.save_sector(
            {"name": "old", "lon": 1, "lat": 2, "azimuth": 0, "angle": 60, "radius_m": 100}
        )
    )
    assert len(asyncio.run(repo.list_sectors())) == 1

    asyncio.run(repo.replace_sectors([]))
    assert asyncio.run(repo.list_sectors()) == []


def test_backup_import_replaces_favorites_not_duplicates(tmp_path):
    """统一备份导入接口：已有收藏时导入不翻倍，且空收藏文件能清空。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.v1.backup import router as backup_router

    repo = SQLiteRepository(tmp_path / "bi.db")
    asyncio.run(
        repo.add_favorite({"t": None, "lon": 1.0, "lat": 1.0, "note": "existing"})
    )
    asyncio.run(
        repo.add_favorite({"t": None, "lon": 2.0, "lat": 2.0, "note": "existing2"})
    )

    app = FastAPI()
    app.include_router(backup_router, prefix="/api/v1")
    app.state.repo = repo
    client = TestClient(app)

    # 造一个含 2 条收藏、1 个扇区、无轨迹的 xlsx 备份
    from app.api.v1.backup import _build_workbook
    favs = [
        {"t": None, "lon": 118.8, "lat": 31.8, "note": "a"},
        {"t": None, "lon": 118.9, "lat": 31.9, "note": "b"},
    ]
    sectors = [{"name": "", "lon": 118.8, "lat": 31.8, "azimuth": 90, "angle": 65, "radius_m": 500}]
    xlsx = _build_workbook(favs, [], sectors)
    xlsx_path = tmp_path / "bi.xlsx"
    xlsx_path.write_bytes(xlsx)

    r = client.post("/api/v1/backup/import-path", json={"path": str(xlsx_path)})
    assert r.status_code == 200
    body = r.json()
    assert body["favorites"] == 2
    assert body["sector_count"] == 1

    items = asyncio.run(repo.list_favorites())
    assert len(items) == 2  # 不翻倍：仍是 2 条
    notes = {it["note"] for it in items}
    assert notes == {"a", "b"}


def test_dual_cpe_gps_no_fix_streak_reflects_fused_coord(tmp_path):
    """双 CPE 的 gps_no_fix_streak 应反映「融合后是否无坐标」，而非主 CPE 单方。

    主 CPE 天然无 GPS（由从 CPE 提供），若沿用主 CPE 的 streak 会永远 >0，
    前端就会误报「等待 GPS 定位」。正确语义：融合后有坐标 -> streak=0；
    主+从都拿不到坐标 -> streak 累加。
    """
    from app.services.sources.dual_cpe import DualCPESource
    from app.config import settings

    dual = DualCPESource(settings)

    class _Fake:
        def __init__(self, point, sn="s1"):
            self._p = point
            self.device_sn_value = sn
            self.host_value = "192.168.8.2"

        @property
        def device_sn(self):
            return self.device_sn_value

        @property
        def host(self):
            return self.host_value

        async def read(self):
            return self._p

        async def open(self):
            return None

        async def close(self):
            return None

        async def probe(self):
            return True

    def mk(rsrp, lon, lat):
        return TrackPoint(
            timestamp=datetime(2026, 11, 22, 15, 0, 0),
            longitude=lon, latitude=lat, rsrp=rsrp, sinr=10,
        )

    # 场景 A：主 CPE 无 GPS、从 CPE 提供坐标 -> 融合后有坐标，streak 应为 0
    dual._primary = _Fake(mk(-85, None, None), sn="MAIN")
    dual._secondary = _Fake(mk(-90, 119.9, 32.9), sn="SEC")
    dual._secondary_ready = True
    dual._last_gps = None
    dual._no_fix_streak = 0
    p = asyncio.run(dual.read())
    assert p.longitude == 119.9 and p.latitude == 32.9
    assert dual.gps_no_fix_streak == 0  # 有坐标，不误报

    # 场景 B：从 CPE 未就绪、主 CPE 也无 GPS -> 无坐标，streak 累加
    dual._secondary_ready = False
    dual._last_gps = None
    asyncio.run(dual.read())
    assert dual.gps_no_fix_streak == 1  # 确实拿不到坐标才提示


def test_backup_csv_export_import_roundtrip(tmp_path):
    """统一备份 CSV 导出 -> 导入自动识别还原（kind 列区分三类数据）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.backup import router as backup_router

    payload = {
        "format": "csv",
        "favorites": [
            {"t": None, "lon": 118.8183, "lat": 31.8746, "rsrp": -98, "sinr": 12,
             "pci": 100, "dist_m": 123.4, "note": "路口"}
        ],
        "tracks": [
            {"t": "2026-11-30 00:00:00", "lon": 118.8183, "lat": 31.8746, "alt": 12,
             "pci": 100, "freq": "1880", "rsrp": -98, "sinr": 12, "rsrq": -10,
             "rssi": -60, "acc": 3, "valid": True, "gap": False,
             "sid": "s1", "sn": "sn1", "crs": "wgs84"}
        ],
        "sectors": [
            {"name": "", "lon": 118.8183, "lat": 31.8746, "azimuth": 0, "angle": 65, "radiusM": 500}
        ],
    }

    app = FastAPI()
    app.include_router(backup_router, prefix="/api/v1")
    repo = SQLiteRepository(tmp_path / "bk.db")
    app.state.repo = repo
    client = TestClient(app)

    r = client.post("/api/v1/backup/export", json=payload)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")

    # 把 CSV 落盘再按路径导入（自动识别 csv）
    csv_path = tmp_path / "backup.csv"
    csv_path.write_bytes(r.content)

    repo2 = SQLiteRepository(tmp_path / "bk2.db")
    app2 = FastAPI()
    app2.include_router(backup_router, prefix="/api/v1")
    app2.state.repo = repo2
    client2 = TestClient(app2)

    r2 = client2.post("/api/v1/backup/import-path", json={"path": str(csv_path)})
    assert r2.status_code == 200
    body = r2.json()
    assert body["favorites"] >= 1
    assert body["track_count"] >= 1
    assert body["sector_count"] >= 1
    assert len(asyncio.run(repo2.list_favorites())) >= 1
    assert len(asyncio.run(repo2.list_sectors())) >= 1


def test_switch_source_ends_session_so_frontend_can_restart():
    """切换数据源应结束当前路测会话，前端「开始路测」按钮才能恢复可用。

    回归背景：切换双CPE↔单CPE后，后端若保留 session_active=true，
    前端 btnStartSession 会一直禁用，用户「运行不了」。切换数据源
    本质是换设备，应结束旧会话（数据仍保留在库，导出不丢）。
    """
    from app.config import SourceType, settings
    from app.services.collector import CollectorService

    captured = {}

    class _BC:
        async def send_status(self, payload):
            captured["status"] = payload
            return None

    class _Repo:
        pass

    col = CollectorService(settings, _BC(), _Repo())  # type: ignore[arg-type]
    col._flush_pending = _AsyncNoop()  # type: ignore[assignment]

    # 模拟运行中的路测：会话 active，采集进行中
    col._rotate_session("路测中")
    col._paused = False
    assert col._session_active is True

    # 切换数据源（双CPE -> 单CPE）
    asyncio.run(col.switch_source(SourceType.CPE))

    # 会话应结束，前端可重新「开始路测」
    assert col._session_active is False
    assert col._paused is True
    assert col._source_type is SourceType.CPE

    # 推给前端的 status 里 session_active 应为 False
    st = captured.get("status")
    assert st is not None
    assert st["session_active"] is False

    # 数据不丢：session_id 仍在（已采集点仍归属旧会话，可导出）
    assert col._session_id


def test_switch_source_keeps_session_id_for_export():
    """切换数据源虽结束会话，但 session_id 保留，已采集点仍可导出。"""
    from app.config import SourceType, settings
    from app.services.collector import CollectorService

    class _BC:
        async def send_status(self, payload):
            return None

    class _Repo:
        pass

    col = CollectorService(settings, _BC(), _Repo())  # type: ignore[arg-type]
    col._flush_pending = _AsyncNoop()  # type: ignore[assignment]

    col._rotate_session("路测中")
    sid_before = col._session_id
    asyncio.run(col.switch_source(SourceType.DUAL_CPE))
    assert col._session_id == sid_before  # 不丢 session_id，导出不归零

