"""日志诊断工作区的 SQLite 存储。

和轨迹库分开，避免日志的保留/清理影响路测数据。所有阻塞 IO 都是同步方法：
本地工具的数据量（几万条）足以在几十毫秒内完成，接口层直接调用即可。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from app.services.syslog_parser import (
    LEVEL_RANK,
    MetricSample,
    SyslogRecord,
    mask_sensitive,
)
from app.utils.logging import logger

_SCHEMA = """
CREATE TABLE IF NOT EXISTS log_batch (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL,
    source_file     TEXT    DEFAULT '',
    status          TEXT    DEFAULT 'pending',
    progress        INTEGER DEFAULT 0,
    message         TEXT    DEFAULT '',
    total           INTEGER DEFAULT 0,
    unique_count    INTEGER DEFAULT 0,
    metric_count    INTEGER DEFAULT 0,
    at_count        INTEGER DEFAULT 0,
    first_ts        TEXT,
    last_ts         TEXT,
    created_at      TEXT,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS log_event (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL,
    ts          TEXT    NOT NULL,
    host        TEXT    DEFAULT '',
    level       TEXT    DEFAULT '',
    level_rank  INTEGER DEFAULT -1,
    proc        TEXT    DEFAULT '',
    direction   TEXT    DEFAULT '',
    at_cmd      TEXT    DEFAULT '',
    message     TEXT    DEFAULT '',
    source      TEXT    DEFAULT '',
    dedup_key   TEXT    DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_log_event_batch_ts ON log_event(batch_id, ts, id);
CREATE INDEX IF NOT EXISTS idx_log_event_batch_level ON log_event(batch_id, level_rank, ts);
CREATE INDEX IF NOT EXISTS idx_log_event_batch_proc ON log_event(batch_id, proc, ts);
CREATE UNIQUE INDEX IF NOT EXISTS idx_log_event_dedup ON log_event(batch_id, dedup_key);

CREATE TABLE IF NOT EXISTS log_metric (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL,
    ts          TEXT    NOT NULL,
    host        TEXT    DEFAULT '',
    kind        TEXT    NOT NULL,
    value       REAL    NOT NULL,
    unit        TEXT    DEFAULT '',
    source      TEXT    DEFAULT '',
    source_cmd  TEXT    DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_log_metric_batch_kind ON log_metric(batch_id, kind, ts);

CREATE TABLE IF NOT EXISTS log_at (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL,
    host        TEXT    DEFAULT '',
    ts          TEXT,
    command     TEXT    DEFAULT '',
    status      TEXT    DEFAULT '',
    duration_ms INTEGER,
    unsolicited INTEGER DEFAULT 0,
    response    TEXT    DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_log_at_batch_ts ON log_at(batch_id, ts);

CREATE TABLE IF NOT EXISTS log_bookmark (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL,
    event_id    INTEGER NOT NULL,
    ts          TEXT    DEFAULT '',
    host        TEXT    DEFAULT '',
    level       TEXT    DEFAULT '',
    proc        TEXT    DEFAULT '',
    message     TEXT    DEFAULT '',
    note        TEXT    DEFAULT '',
    created_at  TEXT    DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_log_bookmark_event ON log_bookmark(event_id);
CREATE INDEX IF NOT EXISTS idx_log_bookmark_batch ON log_bookmark(batch_id, id);
"""


def _now() -> str:
    return datetime.now().isoformat(sep=" ", timespec="seconds")


class SyslogStore:
    """日志、指标、AT、收藏的 SQLite 仓储。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.Lock()
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            self._tune(conn)
            conn.executescript(_SCHEMA)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(log_at)")}
            if "host" not in cols:
                conn.execute("ALTER TABLE log_at ADD COLUMN host TEXT DEFAULT ''")
            # 进程上次异常退出时，实时批次会停留在 live；下次启动时收尾
            conn.execute(
                """
                UPDATE log_batch
                SET status='done', message='上次实时会话已结束', updated_at=?
                WHERE status='live'
                """,
                (_now(),),
            )
            self._scrub_secrets(conn)
            conn.commit()
        finally:
            conn.close()
        logger.info(f"日志库就绪（WAL）: {self.db_path}")

    @staticmethod
    def _tune(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")

    @staticmethod
    def _scrub_secrets(conn: sqlite3.Connection) -> None:
        """把历史日志/收藏里的明文登录口令改成 ******。"""
        for table in ("log_event", "log_bookmark"):
            rows = conn.execute(
                f"SELECT id, message FROM {table} "
                "WHERE message LIKE '%input=%' OR lower(message) LIKE '%password%'"
            ).fetchall()
            for row in rows:
                cleaned = mask_sensitive(row["message"] or "")
                if cleaned != (row["message"] or ""):
                    conn.execute(
                        f"UPDATE {table} SET message=? WHERE id=?",
                        (cleaned, row["id"]),
                    )

    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn"):
            c = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
            c.row_factory = sqlite3.Row
            self._tune(c)
            self._local.conn = c
        return self._local.conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def backup_to(self, target: Path) -> bool:
        """把当前日志库一致地复制到目标文件；目标已存在则不动。"""
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            return False
        with self._lock:
            conn = self._conn()
            dest = sqlite3.connect(target, timeout=10)
            try:
                conn.backup(dest)
            finally:
                dest.close()
        return True

    # ------------------------------------------------------------------
    # 批次
    # ------------------------------------------------------------------
    def create_batch(self, name: str, source_file: str = "") -> int:
        now = _now()
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                """
                INSERT INTO log_batch
                    (name, source_file, status, progress, message, created_at, updated_at)
                VALUES (?, ?, 'pending', 0, '等待导入', ?, ?)
                """,
                (name, source_file, now, now),
            )
            conn.commit()
            return int(cur.lastrowid)

    def update_batch(self, batch_id: int, **fields: Any) -> None:
        allowed = {
            "name",
            "source_file",
            "status",
            "progress",
            "message",
            "total",
            "unique_count",
            "metric_count",
            "at_count",
            "first_ts",
            "last_ts",
        }
        items = [(k, v) for k, v in fields.items() if k in allowed]
        if not items:
            return
        items.append(("updated_at", _now()))
        sql = "UPDATE log_batch SET " + ", ".join(f"{k}=?" for k, _ in items) + " WHERE id=?"
        with self._lock:
            conn = self._conn()
            conn.execute(sql, [v for _, v in items] + [batch_id])
            conn.commit()

    def get_batch(self, batch_id: int) -> Optional[dict[str, Any]]:
        row = self._conn().execute(
            "SELECT * FROM log_batch WHERE id=?", (batch_id,)
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["message"] = mask_sensitive(item.get("message") or "")
        return item

    def list_batches(self) -> list[dict[str, Any]]:
        rows = self._conn().execute(
            "SELECT * FROM log_batch ORDER BY id DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_batch(self, batch_id: int) -> None:
        with self._lock:
            conn = self._conn()
            conn.execute("DELETE FROM log_event WHERE batch_id=?", (batch_id,))
            conn.execute("DELETE FROM log_metric WHERE batch_id=?", (batch_id,))
            conn.execute("DELETE FROM log_at WHERE batch_id=?", (batch_id,))
            conn.execute("DELETE FROM log_bookmark WHERE batch_id=?", (batch_id,))
            conn.execute("DELETE FROM log_batch WHERE id=?", (batch_id,))
            conn.commit()

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def _batch_exists(self, batch_id: int) -> bool:
        return (
            self._conn().execute(
                "SELECT 1 FROM log_batch WHERE id=?", (batch_id,)
            ).fetchone()
            is not None
        )

    def insert_events(self, batch_id: int, records: Iterable[SyslogRecord]) -> int:
        if not self._batch_exists(batch_id):
            return 0
        rows = []
        for r in records:
            ts = r.ts or r.local_ts
            if ts is None:
                continue
            rows.append(
                (
                    batch_id,
                    ts.isoformat(sep=" ", timespec="seconds"),
                    r.host,
                    r.level,
                    LEVEL_RANK.get(r.level, -1),
                    r.proc,
                    r.direction,
                    r.at_cmd,
                    mask_sensitive(r.message),
                    r.source,
                    _dedup_key_value(r),
                )
            )
        if not rows:
            return 0
        with self._lock:
            conn = self._conn()
            before = conn.total_changes
            conn.executemany(
                """
                INSERT OR IGNORE INTO log_event
                    (batch_id, ts, host, level, level_rank, proc, direction,
                     at_cmd, message, source, dedup_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
            return conn.total_changes - before

    def insert_live_event(
        self, batch_id: int, rec: SyslogRecord
    ) -> Optional[dict[str, Any]]:
        """实时流单条写入，返回带数据库 id 的日志，供前端收藏/定位。"""
        if not self._batch_exists(batch_id):
            return None
        ts = rec.ts or rec.local_ts
        if ts is None:
            return None
        key = _dedup_key_value(rec)
        row = (
            batch_id,
            ts.isoformat(sep=" ", timespec="seconds"),
            rec.host,
            rec.level,
            LEVEL_RANK.get(rec.level, -1),
            rec.proc,
            rec.direction,
            rec.at_cmd,
            mask_sensitive(rec.message),
            rec.source,
            key,
        )
        with self._lock:
            conn = self._conn()
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO log_event
                    (batch_id, ts, host, level, level_rank, proc, direction,
                     at_cmd, message, source, dedup_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
            conn.commit()
            if cur.rowcount:
                event_id = int(cur.lastrowid)
            else:
                found = conn.execute(
                    "SELECT id FROM log_event WHERE batch_id=? AND dedup_key=?",
                    (batch_id, key),
                ).fetchone()
                if found is None:
                    return None
                event_id = int(found["id"])
            data = conn.execute(
                """
                SELECT id, batch_id, ts, host, level, proc, direction, at_cmd,
                       message, source
                FROM log_event WHERE id=?
                """,
                (event_id,),
            ).fetchone()
            if data is None:
                return None
            result = dict(data)
            result["message"] = mask_sensitive(result.get("message") or "")
            return result

    def insert_metrics(self, batch_id: int, metrics: Iterable[MetricSample]) -> int:
        if not self._batch_exists(batch_id):
            return 0
        rows = []
        for m in metrics:
            if m.ts is None:
                continue
            rows.append(
                (
                    batch_id,
                    m.ts.isoformat(sep=" ", timespec="seconds"),
                    m.host,
                    m.kind,
                    float(m.value),
                    m.unit,
                    m.source,
                    (m.extra or {}).get("source_cmd", ""),
                )
            )
        if not rows:
            return 0
        with self._lock:
            conn = self._conn()
            conn.executemany(
                """
                INSERT INTO log_metric
                    (batch_id, ts, host, kind, value, unit, source, source_cmd)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
        return len(rows)

    def insert_at(self, batch_id: int, exchanges: Iterable[Any]) -> int:
        if not self._batch_exists(batch_id):
            return 0
        rows = []
        for e in exchanges:
            rows.append(
                (
                    batch_id,
                    e.host,
                    e.ts.isoformat(sep=" ", timespec="seconds") if e.ts else None,
                    e.command,
                    e.status,
                    e.duration_ms,
                    1 if e.unsolicited else 0,
                    e.response,
                )
            )
        if not rows:
            return 0
        with self._lock:
            conn = self._conn()
            conn.executemany(
                """
                INSERT INTO log_at
                    (batch_id, host, ts, command, status, duration_ms, unsolicited, response)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
        return len(rows)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def stats(self, batch_id: int) -> dict[str, Any]:
        conn = self._conn()
        levels = {
            (r["level"] or ""): int(r["c"])
            for r in conn.execute(
                "SELECT level, COUNT(*) c FROM log_event WHERE batch_id=? GROUP BY level",
                (batch_id,),
            )
        }
        procs = [
            {"name": r["proc"] or "", "count": int(r["c"])}
            for r in conn.execute(
                """
                SELECT proc, COUNT(*) c FROM log_event
                WHERE batch_id=? AND proc<>'' GROUP BY proc
                ORDER BY c DESC LIMIT 40
                """,
                (batch_id,),
            )
        ]
        hosts = [
            {"name": r["host"] or "", "count": int(r["c"])}
            for r in conn.execute(
                """
                SELECT host, COUNT(*) c FROM log_event
                WHERE batch_id=? GROUP BY host ORDER BY c DESC
                """,
                (batch_id,),
            )
        ]
        total = int(
            conn.execute(
                "SELECT COUNT(*) FROM log_event WHERE batch_id=?", (batch_id,)
            ).fetchone()[0]
        )
        return {"total": total, "levels": levels, "procs": procs, "hosts": hosts}

    def counts(self, batch_id: int) -> dict[str, Any]:
        """返回批次当前的事件/指标/AT 数和首末时间。

        实时监听和 HTTP 补漏可能写同一个批次，批次计数必须从数据库
        现算，不能各自用自己的内存计数器互相覆盖。
        """
        conn = self._conn()
        row = conn.execute(
            "SELECT COUNT(*) c, MIN(ts) f, MAX(ts) l FROM log_event WHERE batch_id=?",
            (batch_id,),
        ).fetchone()
        metrics = int(
            conn.execute(
                "SELECT COUNT(*) FROM log_metric WHERE batch_id=?", (batch_id,)
            ).fetchone()[0]
        )
        at_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM log_at WHERE batch_id=?", (batch_id,)
            ).fetchone()[0]
        )
        return {
            "events": int(row["c"]),
            "metrics": metrics,
            "at": at_count,
            "first_ts": row["f"],
            "last_ts": row["l"],
        }

    def events(
        self,
        batch_id: int,
        limit: int = 20000,
        offset: int = 0,
        level: str = "",
        proc: str = "",
        q: str = "",
    ) -> dict[str, Any]:
        conn = self._conn()
        where = ["batch_id=?"]
        args: list[Any] = [batch_id]
        if level:
            where.append("level=?")
            args.append(level)
        if proc:
            where.append("proc=?")
            args.append(proc)
        if q:
            where.append("(message LIKE ? OR proc LIKE ? OR at_cmd LIKE ?)")
            like = f"%{q}%"
            args.extend([like, like, like])
        clause = " AND ".join(where)
        total = int(
            conn.execute(f"SELECT COUNT(*) FROM log_event WHERE {clause}", args).fetchone()[0]
        )
        rows = conn.execute(
            f"""
            SELECT id, ts, host, level, proc, direction, at_cmd, message, source
            FROM log_event WHERE {clause}
            ORDER BY ts, id LIMIT ? OFFSET ?
            """,
            args + [limit, offset],
        ).fetchall()
        events = []
        for row in rows:
            item = dict(row)
            item["message"] = mask_sensitive(item.get("message") or "")
            events.append(item)
        return {"total": total, "events": events}

    def export_events(self, batch_id: int) -> list[dict[str, Any]]:
        """导出某批次全部日志（升序），供导出 txt / xlsx 使用。

        与 events() 不同：这里不套分页、不限条数，一次性取全量；字段含
        时间/主机/级别/进程/方向/AT 命令/消息/来源，消息做脱敏。
        """
        rows = self._conn().execute(
            """
            SELECT ts, host, level, proc, direction, at_cmd, message, source
            FROM log_event WHERE batch_id=?
            ORDER BY ts, id
            """,
            (batch_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["message"] = mask_sensitive(item.get("message") or "")
            out.append(item)
        return out

    def get_event(self, event_id: int) -> Optional[dict[str, Any]]:
        row = self._conn().execute(
            """
            SELECT id, batch_id, ts, host, level, proc, direction, at_cmd,
                   message, source
            FROM log_event WHERE id=?
            """,
            (event_id,),
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["message"] = mask_sensitive(item.get("message") or "")
        return item

    def metrics(self, batch_id: int) -> dict[str, Any]:
        rows = self._conn().execute(
            """
            SELECT host, ts, kind, value, unit FROM log_metric
            WHERE batch_id=? ORDER BY kind, ts
            """,
            (batch_id,),
        ).fetchall()
        out: dict[str, Any] = {}
        for r in rows:
            host = r["host"] or ""
            per_host = out.setdefault(host, {})
            item = per_host.setdefault(
                r["kind"], {"unit": r["unit"] or "", "points": []}
            )
            item["points"].append([r["ts"], r["value"]])
        return out

    def at_exchanges(self, batch_id: int, limit: int = 5000) -> list[dict[str, Any]]:
        rows = self._conn().execute(
            """
            SELECT id, host, ts, command, status, duration_ms, unsolicited, response
            FROM log_at WHERE batch_id=?
            ORDER BY ts DESC, id DESC LIMIT ?
            """,
            (batch_id, limit),
        ).fetchall()
        out = []
        for row in rows:
            out.append(dict(row))
        return out

    def snapshot(
        self,
        batch_id: int,
        limit: int = 30000,
        at_limit: int = 5000,
    ) -> dict[str, Any]:
        batch = self.get_batch(batch_id)
        if batch is None:
            return {}
        events = self.events(batch_id, limit=limit)
        return {
            "batch": batch,
            "stats": self.stats(batch_id),
            "events": events["events"],
            "event_total": events["total"],
            "truncated": events["total"] > len(events["events"]),
            "metrics": self.metrics(batch_id),
            "at": self.at_exchanges(batch_id, limit=at_limit),
            "bookmarks": self.list_bookmarks(batch_id),
        }

    # ------------------------------------------------------------------
    # 收藏
    # ------------------------------------------------------------------
    def list_bookmarks(self, batch_id: Optional[int] = None) -> list[dict[str, Any]]:
        conn = self._conn()
        if batch_id is None:
            rows = conn.execute(
                "SELECT * FROM log_bookmark ORDER BY id DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM log_bookmark WHERE batch_id=? ORDER BY id DESC",
                (batch_id,),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["message"] = mask_sensitive(item.get("message") or "")
            out.append(item)
        return out

    def add_bookmark(self, event_id: int, note: str = "") -> Optional[dict[str, Any]]:
        event = self.get_event(event_id)
        if event is None:
            return None
        with self._lock:
            conn = self._conn()
            old = conn.execute(
                "SELECT * FROM log_bookmark WHERE event_id=?", (event_id,)
            ).fetchone()
            if old is not None:
                if note:
                    conn.execute(
                        "UPDATE log_bookmark SET note=? WHERE id=?", (note, old["id"])
                    )
                    conn.commit()
                    old = conn.execute(
                        "SELECT * FROM log_bookmark WHERE id=?", (old["id"],)
                    ).fetchone()
                item = dict(old)
                item["message"] = mask_sensitive(item.get("message") or "")
                return item
            cur = conn.execute(
                """
                INSERT INTO log_bookmark
                    (batch_id, event_id, ts, host, level, proc, message, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event["batch_id"],
                    event_id,
                    event["ts"],
                    event["host"],
                    event["level"],
                    event["proc"],
                    event["message"],
                    note,
                    _now(),
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM log_bookmark WHERE id=?", (cur.lastrowid,)
            ).fetchone()
            item = dict(row)
            item["message"] = mask_sensitive(item.get("message") or "")
            return item

    def update_bookmark(self, bookmark_id: int, note: str) -> Optional[dict[str, Any]]:
        with self._lock:
            conn = self._conn()
            conn.execute(
                "UPDATE log_bookmark SET note=? WHERE id=?", (note, bookmark_id)
            )
            conn.commit()
        row = self._conn().execute(
            "SELECT * FROM log_bookmark WHERE id=?", (bookmark_id,)
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["message"] = mask_sensitive(item.get("message") or "")
        return item

    def delete_bookmark(self, bookmark_id: int) -> None:
        with self._lock:
            conn = self._conn()
            conn.execute("DELETE FROM log_bookmark WHERE id=?", (bookmark_id,))
            conn.commit()


def _dedup_key_value(rec: SyslogRecord) -> str:
    """存储用的去重键（已有 merge_records 去重，这里是数据库兜底）。"""
    import hashlib
    import re

    text = re.sub(r"\s+", " ", (rec.message or "").replace("\\n", " ")).strip()
    event_ts = rec.ts or rec.local_ts
    raw = "|".join(
        [
            rec.host or "",
            rec.device_ts or (event_ts.isoformat(sep=" ", timespec="seconds") if event_ts else ""),
            rec.proc or "",
            rec.direction or "",
            text[:500],
        ]
    )
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


__all__ = ["SyslogStore"]
