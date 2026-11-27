"""CPE sys_log HTTP 补漏。

原版 cpe_monitor.py 的补漏通道：每 N 秒拉一次
``/goform/down?filetype=sys_log``，与上次完整内容做前缀差分，
把新增行解析后追加到当前批次。这样即使 UDP/514 不通，
也能通过 HTTP 80 准实时拿到日志。
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from datetime import datetime
from typing import Any, Optional

from app.services.syslog_device import CPEWebClient, CPEWebError
from app.services.syslog_importer import canon_host
from app.services.syslog_parser import (
    AtExchange,
    MetricSample,
    SyslogRecord,
    apply_at_fields,
    assign_backfill_times,
    extract_metrics,
    normalize_controls,
    select_chart_metrics,
)
from app.services.syslog_receiver import LiveAtAssembler, LiveRateTracker
from app.services.syslog_store import SyslogStore
from app.utils.logging import logger

_MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
_DEV_LINE = re.compile(
    r"^((?:" + _MONTHS + r")\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})"
    r"(?:\s+(\d{4}))?\s+(\S+)\s+(.*)$",
    re.S,
)
_FACILITY = re.compile(r"^((?:user|daemon|kern|syslog|auth|local[0-7])\.\w+)\s+(.*)$", re.S)
_PROC = re.compile(r"^([A-Za-z0-9_.\-]+)(?:\[\d+\])?:\s?(.*)$", re.S)


def _parse_device_line(
    line: str, now: datetime, cpe_host: str
) -> Optional[SyslogRecord]:
    """解析设备 /var/log 原始行；兼容有/无主机名、有/无年份。"""
    text = line.strip()
    if not text:
        return None
    m = _DEV_LINE.match(text)
    if not m:
        return None
    dev = m.group(1)
    if m.group(2):
        dev += " " + m.group(2)
    host = m.group(3)
    rest = m.group(4)
    level = ""
    fm = _FACILITY.match(rest)
    if fm:
        level = fm.group(1).split(".", 1)[1].lower()
        level = {"warn": "warning", "error": "err"}.get(level, level)
        rest = fm.group(2)

    proc = ""
    pid = ""
    message = rest
    host_proc = re.match(r"^([A-Za-z0-9_.\-]+)\[(\d+)\]:$", host)
    if host_proc:
        # 设备日志没有主机名：Feb 16 12:43:21 cpe_atd[1361]: ...
        proc, pid, message = host_proc.group(1), host_proc.group(2), rest
        host = canon_host(cpe_host)
    else:
        pm = _PROC.match(rest)
        if pm:
            proc, pid, message = pm.group(1), "", pm.group(2)
    if host.isdigit() and len(host) == 4:
        host = canon_host(cpe_host)
    # 主机统一成设备地址/别名，保证和实时流同一条日志的 host 一致
    host = canon_host(cpe_host.split(":", 1)[0] if ":" in cpe_host else cpe_host)
    rec = SyslogRecord(
        ts=now,
        local_ts=now,
        device_ts=dev,
        host=host,
        level=level,
        proc=proc,
        pid=pid,
        message=message,
        raw=text,
        source="backfill",
        origin=f"pull-{int(time.time() * 1000)}",
    )
    apply_at_fields(rec)
    return rec


class SyslogBackfill:
    """后台 HTTP 补漏/拉取线程。"""

    def __init__(
        self,
        store: SyslogStore,
        broadcaster: Any = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> None:
        self.store = store
        self.broadcaster = broadcaster
        self.loop = loop
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._batch_id: Optional[int] = None
        self._host = ""
        self._username = "admin"
        self._password_enc = ""
        self._interval = 30
        self._started_at: Optional[str] = None
        self._last_ok: Optional[str] = None
        self._last_new = 0
        self._total_new = 0
        self._failures = 0
        self._last_error = ""
        self._shared_batch = False

    def start(
        self,
        host: str,
        username: str,
        password_enc: str,
        interval: int = 30,
        batch_id: Optional[int] = None,
    ) -> int:
        with self._lock:
            if self._running:
                raise RuntimeError("HTTP 补漏已在运行")
            if not password_enc:
                raise RuntimeError("没有可用的 CPE 登录密码")
            self._host = host.strip()
            self._username = username.strip() or "admin"
            self._password_enc = password_enc.strip()
            self._interval = max(5, min(3600, int(interval)))
            self._shared_batch = batch_id is not None
            if batch_id is None:
                batch_id = self.store.create_batch(
                    f"主动拉取 {self._host}", f"pull://{self._host}"
                )
                self.store.update_batch(
                    batch_id,
                    status="live",
                    progress=100,
                    message=f"HTTP 拉取 {self._host}",
                )
            self._batch_id = batch_id
            self._stop.clear()
            self._failures = 0
            self._last_new = 0
            self._total_new = 0
            self._last_error = ""
            self._started_at = datetime.now().isoformat(sep=" ", timespec="seconds")
            self._running = True
            self._thread = threading.Thread(
                target=self._run, name="syslog-backfill", daemon=True
            )
            self._thread.start()
            logger.success(
                f"HTTP 补漏启动: {self._host} 每 {self._interval}s -> 批次 {batch_id}"
            )
            self._emit_status()
            return batch_id

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._stop.set()
            thread = self._thread
            batch_id = self._batch_id
            shared = self._shared_batch
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        if batch_id is not None and not shared:
            self.store.update_batch(
                batch_id,
                status="done",
                progress=100,
                message=f"HTTP 拉取已停止 · 新增 {self._total_new} 行",
            )
        logger.info("HTTP 补漏已停止")
        self._emit_status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "batch_id": self._batch_id,
                "host": self._host,
                "interval": self._interval,
                "started_at": self._started_at,
                "last_ok": self._last_ok,
                "last_new": self._last_new,
                "total_new": self._total_new,
                "failures": self._failures,
                "error": self._last_error,
            }

    # ------------------------------------------------------------------
    def _run(self) -> None:
        prev = b""
        client = CPEWebClient(self._host, self._username, self._password_enc)
        at_asm = LiveAtAssembler()
        rate = LiveRateTracker()
        batch_id = self._batch_id
        if batch_id is None:
            return
        try:
            while not self._stop.is_set():
                try:
                    if not client.logged_in:
                        client.login()
                    raw = client.fetch_sys_log()
                    if not prev:
                        added = raw
                    elif raw.startswith(prev):
                        added = raw[len(prev) :]
                    else:
                        added = raw  # 日志轮转/设备重启
                        self.store.update_batch(
                            batch_id, message="HTTP 补漏：检测到日志轮转/设备重启"
                        )
                    prev = raw
                    n = self._ingest(
                        batch_id, added, at_asm, rate
                    )
                    with self._lock:
                        self._last_ok = datetime.now().isoformat(
                            sep=" ", timespec="seconds"
                        )
                        self._last_new = n
                        self._total_new += n
                        self._failures = 0
                        self._last_error = ""
                    if n:
                        logger.info(f"HTTP 补漏：新增 {n} 行")
                        self._emit_status()
                except Exception as e:  # noqa: BLE001
                    with self._lock:
                        self._failures += 1
                        self._last_error = str(e)
                    logger.warning(f"HTTP 补漏失败（{self._failures}）: {e}")
                    client.logged_in = False
                    self._emit_status()
                self._stop.wait(self._interval)
        finally:
            self._emit_status()

    def _ingest(
        self,
        batch_id: int,
        added: bytes,
        at_asm: LiveAtAssembler,
        rate: LiveRateTracker,
    ) -> int:
        if not added.strip():
            return 0
        now = datetime.now()
        try:
            text = added.decode("utf-8")
        except UnicodeDecodeError:
            text = added.decode("gb18030", "replace")
        records: list[SyslogRecord] = []
        stamp = f"pull-{batch_id}-{int(time.time())}"
        for line in text.splitlines():
            rec = _parse_device_line(line, now, self._host)
            if rec is not None:
                rec.origin = stamp
                records.append(rec)
        if not records:
            return 0
        assign_backfill_times(records)

        events_out: list[dict[str, Any]] = []
        metrics_out: list[dict[str, Any]] = []
        at_out: list[dict[str, Any]] = []
        for rec in records:
            row = self.store.insert_live_event(batch_id, rec)
            if row is not None:
                events_out.append(row)
            metrics = extract_metrics(rec)
            metrics.extend(rate.feed(metrics))
            metrics = select_chart_metrics(metrics)
            if metrics:
                self.store.insert_metrics(batch_id, metrics)
                metrics_out.extend(
                    {
                        "ts": m.ts.isoformat(sep=" ", timespec="seconds") if m.ts else None,
                        "host": m.host,
                        "kind": m.kind,
                        "value": m.value,
                        "unit": m.unit,
                    }
                    for m in metrics
                    if m.ts is not None
                )
            exchanges = at_asm.feed(rec)
            if exchanges:
                self.store.insert_at(batch_id, exchanges)
                at_out.extend(
                    {
                        "ts": a.ts.isoformat(sep=" ", timespec="seconds") if a.ts else None,
                        "host": a.host,
                        "command": a.command,
                        "status": a.status,
                        "duration_ms": a.duration_ms,
                        "unsolicited": a.unsolicited,
                        "response": a.response,
                    }
                    for a in exchanges
                )

        batch = self.store.get_batch(batch_id)
        if batch:
            counts = self.store.counts(batch_id)
            self.store.update_batch(
                batch_id,
                total=(batch.get("total") or 0),
                unique_count=counts["events"],
                metric_count=counts["metrics"],
                at_count=counts["at"],
                first_ts=counts["first_ts"],
                last_ts=counts["last_ts"],
                message=f"HTTP 拉取 {self._host}",
            )
        if events_out or metrics_out or at_out:
            self._emit(
                {
                    "type": "syslog",
                    "data": {
                        "batch_id": batch_id,
                        "source": "backfill",
                        "events": events_out,
                        "metrics": metrics_out,
                        "at": at_out,
                        "status": self._live_like_status(batch_id),
                    },
                }
            )
        return len(events_out)

    def _live_like_status(self, batch_id: int) -> dict[str, Any]:
        batch = self.store.get_batch(batch_id) or {}
        return {
            "running": self._running,
            "batch_id": batch_id,
            "bind_ip": "",
            "port": 0,
            "packets": batch.get("total") or 0,
            "events": batch.get("unique_count") or 0,
            "metrics": batch.get("metric_count") or 0,
            "at": batch.get("at_count") or 0,
            "last_packet": batch.get("last_ts"),
            "first_ts": batch.get("first_ts"),
            "last_ts": batch.get("last_ts"),
            "error": self._last_error,
        }

    def _emit(self, message: dict[str, Any]) -> None:
        if self.broadcaster is None or self.loop is None:
            return
        try:
            if self.loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    self.broadcaster.broadcast(message), self.loop
                )
        except Exception:  # noqa: BLE001
            pass

    def _emit_status(self) -> None:
        self._emit({"type": "syslog_backfill", "data": self.status()})


__all__ = ["SyslogBackfill"]
