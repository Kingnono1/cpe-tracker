"""SQLite 数据仓储（WAL 模式）。

设计要点：
- 所有阻塞 IO 通过 asyncio.to_thread 卸载到线程池，不拖慢事件循环。
- 连接按线程复用（sqlite3 连接非线程安全）。
- WAL + synchronous=NORMAL：读写不互斥，掉电最多丢最后一个事务，
  对路测数据这种可再采集的场景是合理取舍。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from app.models.track import TrackPoint
from app.utils.logging import logger

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cell_data (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT    NOT NULL,
    longitude   REAL,
    latitude    REAL,
    altitude    REAL,
    pci         INTEGER,
    freq        TEXT,
    rsrp        REAL,
    sinr        REAL,
    rsrq        REAL,
    rssi        REAL,
    accuracy_m  REAL,
    valid       INTEGER DEFAULT 1,
    gap         INTEGER DEFAULT 0,
    session_id  TEXT    DEFAULT '',
    device_type TEXT,
    device_sn   TEXT,
    crs         TEXT    DEFAULT 'wgs84'
);
CREATE INDEX IF NOT EXISTS idx_cell_ts ON cell_data(timestamp);
CREATE INDEX IF NOT EXISTS idx_cell_sn ON cell_data(device_sn);
CREATE INDEX IF NOT EXISTS idx_cell_session ON cell_data(session_id, id);

CREATE TABLE IF NOT EXISTS favorites (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT    NOT NULL,
    t           TEXT,
    lon         REAL    NOT NULL,
    lat         REAL    NOT NULL,
    rsrp        REAL,
    sinr        REAL,
    pci         INTEGER,
    dist_m      REAL,
    note        TEXT    DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sectors (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT    NOT NULL,
    name        TEXT    DEFAULT '',
    lon         REAL    NOT NULL,
    lat         REAL    NOT NULL,
    azimuth     REAL    NOT NULL,
    angle       REAL    NOT NULL,
    radius_m    REAL    NOT NULL
);
"""

_INSERT = """
INSERT INTO cell_data
    (timestamp, longitude, latitude, altitude, pci, freq, rsrp, sinr,
     rsrq, rssi, accuracy_m, valid, gap, session_id,
     device_type, device_sn, crs)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


class SQLiteRepository:
    """轨迹点的 SQLite 持久化。"""

    def __init__(self, db_path: Path) -> None:
        """初始化仓储并建表。

        Args:
            db_path: 数据库文件路径，父目录会自动创建。
        """
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.Lock()

        conn = sqlite3.connect(self.db_path, timeout=5)
        try:
            self._tune(conn)
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            conn.commit()
        finally:
            conn.close()
        logger.info(f"SQLite 就绪（WAL）: {self.db_path}")

    @staticmethod
    def _tune(conn: sqlite3.Connection) -> None:
        """应用性能相关 PRAGMA。"""
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """兼容旧库：补齐后加的列，并放宽 longitude/latitude 为可空。

        旧版表没有 crs/session_id 等列，直接插入会报 no such column，
        这里做无损升级。新增列都允许 NULL 或有默认值。
        """
        cols = {row[1] for row in conn.execute("PRAGMA table_info(cell_data)")}
        wanted = {
            "crs": "TEXT DEFAULT 'wgs84'",
            "rsrq": "REAL",
            "rssi": "REAL",
            "accuracy_m": "REAL",
            "valid": "INTEGER DEFAULT 1",
            "gap": "INTEGER DEFAULT 0",
            "session_id": "TEXT DEFAULT ''",
        }
        for name, ddl in wanted.items():
            if name not in cols:
                conn.execute(f"ALTER TABLE cell_data ADD COLUMN {name} {ddl}")
                logger.info(f"已为旧库补充 {name} 列")

        # 支持「无 GPS 只记信号」：longitude/latitude 需允许 NULL。
        # SQLite 无法直接改列约束，检测到 NOT NULL 时重建表（保留数据）。
        info = {row[1]: row for row in conn.execute("PRAGMA table_info(cell_data)")}
        lon_col, lat_col = info.get("longitude"), info.get("latitude")
        if lon_col is not None and lat_col is not None and (lon_col[3] == 1 or lat_col[3] == 1):
            logger.info("检测到旧库 longitude/latitude 为 NOT NULL，重建表放宽为可空…")
            conn.executescript(
                """
                ALTER TABLE cell_data RENAME TO cell_data_old;
                CREATE TABLE cell_data (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp   TEXT    NOT NULL,
                    longitude   REAL,
                    latitude    REAL,
                    altitude    REAL,
                    pci         INTEGER,
                    freq        TEXT,
                    rsrp        REAL,
                    sinr        REAL,
                    rsrq        REAL,
                    rssi        REAL,
                    accuracy_m  REAL,
                    valid       INTEGER DEFAULT 1,
                    gap         INTEGER DEFAULT 0,
                    session_id  TEXT    DEFAULT '',
                    device_type TEXT,
                    device_sn   TEXT,
                    crs         TEXT    DEFAULT 'wgs84'
                );
                INSERT INTO cell_data
                    (id, timestamp, longitude, latitude, altitude, pci, freq, rsrp, sinr,
                     rsrq, rssi, accuracy_m, valid, gap, session_id, device_type, device_sn, crs)
                SELECT id, timestamp, longitude, latitude, altitude, pci, freq, rsrp, sinr,
                     rsrq, rssi, accuracy_m, valid, gap, session_id, device_type, device_sn, crs
                FROM cell_data_old;
                DROP TABLE cell_data_old;
                """
            )
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_cell_ts ON cell_data(timestamp);
                CREATE INDEX IF NOT EXISTS idx_cell_sn ON cell_data(device_sn);
                CREATE INDEX IF NOT EXISTS idx_cell_session ON cell_data(session_id, id);
                """
            )
            logger.info("cell_data 表已重建，longitude/latitude 可空")

    def _conn(self) -> sqlite3.Connection:
        """获取当前线程的连接。"""
        if not hasattr(self._local, "conn"):
            c = sqlite3.connect(self.db_path, timeout=5, check_same_thread=False)
            self._tune(c)
            self._local.conn = c
        return self._local.conn

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------
    def _insert_many_sync(self, points: list[TrackPoint]) -> int:
        """同步批量插入（在线程池中执行）。"""
        rows = [
            (
                p.timestamp.isoformat(timespec="seconds"),
                p.longitude,
                p.latitude,
                p.altitude,
                p.pci,
                p.freq,
                p.rsrp,
                p.sinr,
                p.rsrq,
                p.rssi,
                p.accuracy_m,
                1 if p.valid else 0,
                1 if p.gap else 0,
                p.session_id,
                p.device_type,
                p.device_sn,
                p.crs.value,
            )
            for p in points
        ]
        with self._lock:
            conn = self._conn()
            conn.executemany(_INSERT, rows)
            conn.commit()
        return len(rows)

    async def insert_many(self, points: list[TrackPoint]) -> int:
        """批量写入轨迹点。

        Args:
            points: 待写入的点列表，空列表直接返回 0。

        Returns:
            实际写入条数。写入失败返回 0（不抛出，避免中断采集）。
        """
        if not points:
            return 0
        try:
            return await asyncio.to_thread(self._insert_many_sync, points)
        except Exception as e:  # noqa: BLE001 - 存储失败不应打断采集
            logger.error(f"SQLite 批量写入失败（丢弃 {len(points)} 点）: {e}")
            return 0

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------
    def _query_sync(
        self,
        limit: int,
        device_sn: str | None,
        since: datetime | None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """同步查询最近的轨迹点。"""
        sql = (
            "SELECT timestamp, longitude, latitude, altitude, pci, freq, rsrp, sinr,"
            " rsrq, rssi, accuracy_m, valid, gap, session_id, device_sn, crs FROM cell_data"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if device_sn:
            clauses.append("device_sn = ?")
            params.append(device_sn)
        if since:
            clauses.append("timestamp >= ?")
            params.append(since.isoformat(timespec="seconds"))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)

        with self._lock:
            cur = self._conn().execute(sql, params)
            rows = cur.fetchall()

        # 倒序取出后翻正，保证时间升序返回
        return [
            {
                "t": r[0],
                "lon": r[1],
                "lat": r[2],
                "alt": r[3],
                "pci": r[4],
                "freq": r[5],
                "rsrp": r[6],
                "sinr": r[7],
                "rsrq": r[8],
                "rssi": r[9],
                "acc": r[10],
                "valid": bool(r[11]) if r[11] is not None else True,
                "gap": bool(r[12]) if r[12] is not None else False,
                "sid": r[13] or "",
                "sn": r[14],
                "crs": r[15] or "wgs84",
            }
            for r in reversed(rows)
        ]

    async def recent(
        self,
        limit: int = 1000,
        *,
        device_sn: str | None = None,
        since: datetime | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """查询最近的轨迹点（时间升序）。

        Args:
            limit: 返回条数上限
            device_sn: 按设备过滤，None 表示不过滤
            since: 只取该时刻之后的点
            session_id: 按路测会话过滤

        Returns:
            前端 wire 格式的字典列表；查询异常时返回空列表。
        """
        try:
            return await asyncio.to_thread(
                self._query_sync, limit, device_sn, since, session_id
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"SQLite 查询失败: {e}")
            return []

    def _all_for_session_sync(self, session_id: str) -> list[dict[str, Any]]:
        """同步查询某个会话的全部点（时间升序，不设上限）。"""
        sql = (
            "SELECT timestamp, longitude, latitude, altitude, pci, freq, rsrp, sinr,"
            " rsrq, rssi, accuracy_m, valid, gap, session_id, device_sn, crs"
            " FROM cell_data WHERE session_id = ? ORDER BY id ASC"
        )
        with self._lock:
            rows = self._conn().execute(sql, (session_id,)).fetchall()
        return [
            {
                "t": r[0],
                "lon": r[1],
                "lat": r[2],
                "alt": r[3],
                "pci": r[4],
                "freq": r[5],
                "rsrp": r[6],
                "sinr": r[7],
                "rsrq": r[8],
                "rssi": r[9],
                "acc": r[10],
                "valid": bool(r[11]) if r[11] is not None else True,
                "gap": bool(r[12]) if r[12] is not None else False,
                "sid": r[13] or "",
                "sn": r[14],
                "crs": r[15] or "wgs84",
            }
            for r in rows
        ]

    async def all_for_session(self, session_id: str) -> list[dict[str, Any]]:
        """查询某个会话的全部轨迹点，用于导出。

        Args:
            session_id: 路测会话 ID

        Returns:
            时间升序的全部点；查询异常时返回空列表。
        """
        try:
            return await asyncio.to_thread(self._all_for_session_sync, session_id)
        except Exception as e:  # noqa: BLE001
            logger.error(f"SQLite 会话导出查询失败: {e}")
            return []

    def _count_sync(self) -> int:
        with self._lock:
            return int(self._conn().execute("SELECT COUNT(*) FROM cell_data").fetchone()[0])

    async def count(self) -> int:
        """统计总记录数。

        Returns:
            记录总数，异常时返回 0。
        """
        try:
            return await asyncio.to_thread(self._count_sync)
        except Exception:  # noqa: BLE001
            return 0

    # ------------------------------------------------------------------
    # 轨迹点收藏
    # ------------------------------------------------------------------
    @staticmethod
    def _favorite_dict(row: tuple[Any, ...]) -> dict[str, Any]:
        """把 favorites 表的一行转成 API/前端共用的字典。"""
        return {
            "id": row[0],
            "created_at": row[1],
            "t": row[2],
            "lon": row[3],
            "lat": row[4],
            "rsrp": row[5],
            "sinr": row[6],
            "pci": row[7],
            "dist_m": row[8],
            "note": row[9] or "",
        }

    def _add_favorite_sync(self, data: dict[str, Any]) -> dict[str, Any]:
        """同步新增收藏并返回完整记录。"""
        created_at = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                """
                INSERT INTO favorites
                    (created_at, t, lon, lat, rsrp, sinr, pci, dist_m, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    data.get("t"),
                    data["lon"],
                    data["lat"],
                    data.get("rsrp"),
                    data.get("sinr"),
                    data.get("pci"),
                    data.get("dist_m"),
                    data.get("note") or "",
                ),
            )
            row = conn.execute(
                "SELECT id, created_at, t, lon, lat, rsrp, sinr, pci, dist_m, note"
                " FROM favorites WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            conn.commit()
        return self._favorite_dict(row)

    async def add_favorite(self, data: dict[str, Any]) -> dict[str, Any]:
        """持久化一个轨迹点收藏。"""
        return await asyncio.to_thread(self._add_favorite_sync, data)

    def _list_favorites_sync(self) -> list[dict[str, Any]]:
        """同步读取收藏，按收藏时间倒序。"""
        with self._lock:
            rows = self._conn().execute(
                "SELECT id, created_at, t, lon, lat, rsrp, sinr, pci, dist_m, note"
                " FROM favorites ORDER BY id DESC"
            ).fetchall()
        return [self._favorite_dict(row) for row in rows]

    async def list_favorites(self) -> list[dict[str, Any]]:
        """读取全部轨迹点收藏。"""
        return await asyncio.to_thread(self._list_favorites_sync)

    def _update_favorite_note_sync(self, favorite_id: int, note: str) -> bool:
        """同步更新备注，返回是否命中记录。"""
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                "UPDATE favorites SET note = ? WHERE id = ?", (note, favorite_id)
            )
            conn.commit()
        return cur.rowcount > 0

    async def update_favorite_note(self, favorite_id: int, note: str) -> bool:
        """更新收藏备注。"""
        return await asyncio.to_thread(self._update_favorite_note_sync, favorite_id, note)

    def _delete_favorite_sync(self, favorite_id: int) -> bool:
        """同步删除收藏，返回是否命中记录。"""
        with self._lock:
            conn = self._conn()
            cur = conn.execute("DELETE FROM favorites WHERE id = ?", (favorite_id,))
            conn.commit()
        return cur.rowcount > 0

    async def delete_favorite(self, favorite_id: int) -> bool:
        """删除一个轨迹点收藏。"""
        return await asyncio.to_thread(self._delete_favorite_sync, favorite_id)

    def _replace_favorites_sync(self, items: list[dict[str, Any]]) -> int:
        """同步清空并批量写入收藏（统一导入时按文件整体还原）。"""
        created_at = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            conn = self._conn()
            conn.execute("DELETE FROM favorites")
            conn.executemany(
                """
                INSERT INTO favorites
                    (created_at, t, lon, lat, rsrp, sinr, pci, dist_m, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        created_at,
                        (it.get("t") or None),
                        it["lon"],
                        it["lat"],
                        it.get("rsrp"),
                        it.get("sinr"),
                        it.get("pci"),
                        it.get("dist_m"),
                        (it.get("note") or ""),
                    )
                    for it in items
                ],
            )
            conn.commit()
        return len(items)

    async def replace_favorites(self, items: list[dict[str, Any]]) -> int:
        """清空并批量写入收藏（统一导入时按文件整体替换，避免翻倍）。"""
        return await asyncio.to_thread(self._replace_favorites_sync, items)

    # ------------------------------------------------------------------
    # 辐射扇区
    # ------------------------------------------------------------------
    @staticmethod
    def _sector_dict(row: tuple[Any, ...]) -> dict[str, Any]:
        """把 sectors 表的一行转成 API/前端共用的字典。"""
        return {
            "id": row[0],
            "created_at": row[1],
            "name": row[2] or "",
            "lon": row[3],
            "lat": row[4],
            "azimuth": row[5],
            "angle": row[6],
            "radius_m": row[7],
        }

    def _save_sector_sync(self, data: dict[str, Any]) -> dict[str, Any]:
        """同步新增一个扇区并返回完整记录。"""
        created_at = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                """
                INSERT INTO sectors
                    (created_at, name, lon, lat, azimuth, angle, radius_m)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    data.get("name") or "",
                    data["lon"],
                    data["lat"],
                    data["azimuth"],
                    data["angle"],
                    data["radius_m"],
                ),
            )
            row = conn.execute(
                "SELECT id, created_at, name, lon, lat, azimuth, angle, radius_m"
                " FROM sectors WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            conn.commit()
        return self._sector_dict(row)

    async def save_sector(self, data: dict[str, Any]) -> dict[str, Any]:
        """持久化一个辐射扇区。"""
        return await asyncio.to_thread(self._save_sector_sync, data)

    def _list_sectors_sync(self) -> list[dict[str, Any]]:
        """同步读取全部扇区，按创建时间倒序。"""
        with self._lock:
            rows = self._conn().execute(
                "SELECT id, created_at, name, lon, lat, azimuth, angle, radius_m"
                " FROM sectors ORDER BY id DESC"
            ).fetchall()
        return [self._sector_dict(row) for row in rows]

    async def list_sectors(self) -> list[dict[str, Any]]:
        """读取全部辐射扇区。"""
        return await asyncio.to_thread(self._list_sectors_sync)

    def _delete_sector_sync(self, sector_id: int) -> bool:
        """同步删除扇区，返回是否命中记录。"""
        with self._lock:
            conn = self._conn()
            cur = conn.execute("DELETE FROM sectors WHERE id = ?", (sector_id,))
            conn.commit()
        return cur.rowcount > 0

    async def delete_sector(self, sector_id: int) -> bool:
        """删除一个辐射扇区。"""
        return await asyncio.to_thread(self._delete_sector_sync, sector_id)

    async def replace_sectors(self, items: list[dict[str, Any]]) -> int:
        """清空并批量写入扇区（用于统一导入时按文件整体还原）。"""
        return await asyncio.to_thread(self._replace_sectors_sync, items)

    def _replace_sectors_sync(self, items: list[dict[str, Any]]) -> int:
        created_at = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            conn = self._conn()
            conn.execute("DELETE FROM sectors")
            conn.executemany(
                """
                INSERT INTO sectors
                    (created_at, name, lon, lat, azimuth, angle, radius_m)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        created_at,
                        (it.get("name") or ""),
                        it["lon"],
                        it["lat"],
                        it["azimuth"],
                        it["angle"],
                        it["radius_m"],
                    )
                    for it in items
                ],
            )
            conn.commit()
        return len(items)

    def close(self) -> None:
        """关闭当前线程的连接。"""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            del self._local.conn
