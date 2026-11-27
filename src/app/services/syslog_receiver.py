"""CPE syslog 实时接收器。

同时监听 UDP 和 TCP，收到日志后：
1. 解析成 SyslogRecord；
2. 提取信号/温度/速率指标；
3. 维护 AT 写入/应答配对；
4. 写入 SQLite；
5. 通过现有 WebSocket 广播给前端。

刻意用线程而不是 asyncio 做收包：UDP/TCP socket 是阻塞模型，线程更直接，
也不会和 FastAPI 事件循环互相拖累。广播时再切回事件循环。
"""

from __future__ import annotations

import asyncio
import queue
import socket
import threading
import time
from datetime import datetime
from typing import Any, Optional

from app.services.syslog_importer import canon_host
from app.services.syslog_parser import (
    AtExchange,
    MetricSample,
    SyslogRecord,
    compute_rates,
    decode_line,
    extract_metrics,
    normalize_controls,
    parse_line,
    select_chart_metrics,
    split_at_payload,
)
from app.services.syslog_store import SyslogStore
from app.utils.logging import logger

PRI_NAMES = ["emerg", "alert", "crit", "err", "warning", "notice", "info", "debug"]


def parse_pri(data: bytes) -> tuple[Optional[str], bytes]:
    """解析 syslog ``<PRI>``，返回级别和去掉头部后的正文。"""
    if data.startswith(b"<"):
        end = data.find(b">", 1, 6)
        if end != -1:
            try:
                pri = int(data[1:end])
                sev = pri & 7
                return PRI_NAMES[sev], data[end + 1 :]
            except ValueError:
                pass
    return None, data


class LiveAtAssembler:
    """跨网络包维护 AT Write/Read 配对。"""

    def __init__(self, timeout: float = 15.0) -> None:
        self.timeout = timeout
        self.pending: Optional[tuple[str, Optional[datetime], str]] = None

    def feed(self, rec: SyslogRecord) -> list[AtExchange]:
        out: list[AtExchange] = []
        ts = rec.ts or rec.local_ts
        if rec.direction == "W" and rec.at_cmd:
            if self.pending is not None:
                cmd, started, host = self.pending
                out.append(AtExchange(ts=started, command=cmd, status="TIMEOUT", host=host))
            self.pending = (rec.at_cmd, ts, rec.host)
            return out
        if rec.direction != "R":
            return out

        raw = normalize_controls(rec.message)
        status = ""
        if "\nOK" in "\n" + raw or raw.strip().endswith("OK"):
            status = "OK"
        if "\nERROR" in "\n" + raw or "+CME ERROR" in raw:
            status = "ERROR"
        body = "\n".join(split_at_payload(rec.message))

        if self.pending is None:
            out.append(
                AtExchange(
                    ts=ts,
                    command=rec.at_cmd or "URC",
                    response=body,
                    status=status or "URC",
                    unsolicited=True,
                    host=rec.host,
                )
            )
            return out

        cmd, started, host = self.pending
        duration = None
        if started is not None and ts is not None:
            duration = int((ts - started).total_seconds() * 1000)
            if (ts - started).total_seconds() > self.timeout:
                out.append(AtExchange(ts=started, command=cmd, status="TIMEOUT", host=host))
                out.append(
                    AtExchange(
                        ts=ts,
                        command=rec.at_cmd or "URC",
                        response=body,
                        status=status or "URC",
                        unsolicited=True,
                        host=rec.host,
                    )
                )
                self.pending = None
                return out

        out.append(
            AtExchange(
                ts=started or ts,
                command=cmd,
                response=body,
                status=status,
                duration_ms=duration,
                host=host,
            )
        )
        self.pending = None
        return out


class LiveRateTracker:
    """把实时 WAN 累计计数器转成 Mbps。"""

    def __init__(self) -> None:
        self.last: dict[str, tuple[datetime, MetricSample, MetricSample]] = {}

    def feed(self, metrics: list[MetricSample]) -> list[MetricSample]:
        grouped: dict[str, dict[str, MetricSample]] = {}
        for m in metrics:
            if m.kind in ("wan_rx_bytes", "wan_tx_bytes") and m.ts is not None:
                grouped.setdefault(m.host, {})[m.kind] = m
        out: list[MetricSample] = []
        for host, item in grouped.items():
            rx = item.get("wan_rx_bytes")
            tx = item.get("wan_tx_bytes")
            if rx is None or tx is None:
                continue
            old = self.last.get(host)
            if old is not None:
                out.extend(compute_rates([old[1], old[2], rx, tx]))
            self.last[host] = (rx.ts, rx, tx)  # type: ignore[arg-type]
        return out


class SyslogReceiver:
    """UDP/TCP 实时接收器。"""

    def __init__(
        self,
        store: SyslogStore,
        broadcaster: Any = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> None:
        self.store = store
        self.broadcaster = broadcaster
        self.loop = loop
        # start() 内需要调用 status() 广播，使用可重入锁避免自锁
        self._lock = threading.RLock()
        self._running = False
        self._stop = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._udp: Optional[socket.socket] = None
        self._tcp: Optional[socket.socket] = None
        self._batch_id: Optional[int] = None
        self._bind_ip = "0.0.0.0"
        self._port = 5515
        self._started_at: Optional[str] = None
        self._last_packet: Optional[str] = None
        self._packets = 0
        self._events = 0
        self._metrics = 0
        self._at = 0
        self._first_ts: Optional[str] = None
        self._last_ts: Optional[str] = None
        self._error = ""
        self._at_asm = LiveAtAssembler()
        self._rate = LiveRateTracker()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self, bind_ip: str, port: int, name: str = "") -> int:
        with self._lock:
            if self._running:
                raise RuntimeError("实时接收已在运行")
            self._bind_ip = bind_ip or "0.0.0.0"
            self._stop.clear()
            self._queue = queue.Queue()
            self._at_asm = LiveAtAssembler()
            self._rate = LiveRateTracker()
            self._packets = self._events = self._metrics = self._at = 0
            self._first_ts = self._last_ts = self._last_packet = None
            self._error = ""

            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                tcp.bind((self._bind_ip, port))
                tcp.listen(32)
                actual_port = tcp.getsockname()[1]
                udp.bind((self._bind_ip, actual_port))
                udp.settimeout(0.5)
                tcp.settimeout(0.5)
            except OSError as e:
                udp.close()
                tcp.close()
                raise RuntimeError(f"无法监听 {self._bind_ip}:{port}：{e}") from e

            self._port = actual_port
            self._udp = udp
            self._tcp = tcp
            label = name.strip() or (
                f"实时 {self._bind_ip}:{self._port}"
                if self._bind_ip != "0.0.0.0"
                else f"实时日志 :{self._port}"
            )
            try:
                self._batch_id = self.store.create_batch(
                    label, f"live://{self._bind_ip}:{self._port}"
                )
                self.store.update_batch(
                    self._batch_id,
                    status="live",
                    progress=100,
                    message=f"监听 {self._bind_ip}:{self._port}（UDP+TCP）",
                )
            except Exception:
                udp.close()
                tcp.close()
                raise

            self._started_at = datetime.now().isoformat(sep=" ", timespec="seconds")
            self._running = True
            self._threads = [
                threading.Thread(target=self._udp_loop, name="syslog-udp", daemon=True),
                threading.Thread(target=self._tcp_loop, name="syslog-tcp", daemon=True),
                threading.Thread(target=self._writer_loop, name="syslog-writer", daemon=True),
            ]
            for t in self._threads:
                t.start()
            logger.success(
                f"实时日志监听启动: {self._bind_ip}:{self._port} (UDP+TCP) -> 批次 {self._batch_id}"
            )
            self._emit_status()
            return self._batch_id

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._stop.set()
            for sock in (self._udp, self._tcp):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            self._udp = self._tcp = None
            self._queue.put(None)
            threads = list(self._threads)
            batch_id = self._batch_id

        for t in threads:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)
        if batch_id is not None:
            self.store.update_batch(
                batch_id,
                status="done",
                progress=100,
                message=f"已停止 · 收包 {self._packets} · 日志 {self._events}",
                total=self._packets,
                unique_count=self._events,
                metric_count=self._metrics,
                at_count=self._at,
                first_ts=self._first_ts,
                last_ts=self._last_ts,
            )
        logger.info("实时日志监听已停止")
        self._emit_status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "batch_id": self._batch_id,
                "bind_ip": self._bind_ip,
                "port": self._port,
                "started_at": self._started_at,
                "last_packet": self._last_packet,
                "packets": self._packets,
                "events": self._events,
                "metrics": self._metrics,
                "at": self._at,
                "first_ts": self._first_ts,
                "last_ts": self._last_ts,
                "error": self._error,
            }

    # ------------------------------------------------------------------
    # 收包
    # ------------------------------------------------------------------
    def _udp_loop(self) -> None:
        sock = self._udp
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle_packet(addr[0], data)
            except Exception as e:  # noqa: BLE001 - 单条坏包不能终止接收
                logger.warning(f"实时日志解析失败（UDP）: {e}")

    def _tcp_loop(self) -> None:
        srv = self._tcp
        if srv is None:
            return
        while not self._stop.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._tcp_conn,
                args=(conn, addr[0]),
                name="syslog-tcp-conn",
                daemon=True,
            ).start()

    def _tcp_conn(self, conn: socket.socket, src_ip: str) -> None:
        conn.settimeout(1.0)
        buf = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        try:
                            self._handle_packet(src_ip, line)
                        except Exception as e:  # noqa: BLE001
                            logger.warning(f"实时日志解析失败（TCP）: {e}")
            if buf.strip():
                try:
                    self._handle_packet(src_ip, buf)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"实时日志解析失败（TCP 尾包）: {e}")
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_packet(self, src_ip: str, raw: bytes) -> None:
        level, body = parse_pri(raw)
        text = decode_line(body).replace("\x00", "").strip()
        if not text:
            return
        now = datetime.now()
        now_text = now.isoformat(sep=" ", timespec="seconds")
        line = f"{now_text} {src_ip} {level or 'debug'} {text}"
        rec = parse_line(line, "live", "live")
        if rec is None:
            rec = SyslogRecord(
                ts=now,
                local_ts=now,
                host=canon_host(src_ip),
                level=level or "",
                message=text,
                raw=line,
                source="live",
            )
        rec.ts = now
        rec.local_ts = now
        rec.source = "live"
        rec.host = canon_host(rec.host or src_ip)

        metrics = extract_metrics(rec)
        metrics.extend(self._rate.feed(metrics))
        metrics = select_chart_metrics(metrics)
        exchanges = self._at_asm.feed(rec)

        with self._lock:
            self._packets += 1
            self._last_packet = now_text
            if self._first_ts is None:
                self._first_ts = now_text
            self._last_ts = now_text
        self._queue.put(("packet", rec, metrics, exchanges))

    # ------------------------------------------------------------------
    # 写库 + 广播
    # ------------------------------------------------------------------
    def _writer_loop(self) -> None:
        pending_events: list[SyslogRecord] = []
        pending_metrics: list[MetricSample] = []
        pending_at: list[AtExchange] = []
        last_flush = time.monotonic()
        last_batch_update = 0.0

        def flush() -> None:
            nonlocal pending_events, pending_metrics, pending_at, last_batch_update
            if not pending_events and not pending_metrics and not pending_at:
                return
            batch_id = self._batch_id
            if batch_id is None:
                pending_events, pending_metrics, pending_at = [], [], []
                return
            events_out: list[dict[str, Any]] = []
            for rec in pending_events:
                row = self.store.insert_live_event(batch_id, rec)
                if row is not None:
                    events_out.append(row)
            if pending_metrics:
                self.store.insert_metrics(batch_id, pending_metrics)
            if pending_at:
                self.store.insert_at(batch_id, pending_at)

            metrics_out = [
                {
                    "ts": m.ts.isoformat(sep=" ", timespec="seconds") if m.ts else None,
                    "host": m.host,
                    "kind": m.kind,
                    "value": m.value,
                    "unit": m.unit,
                }
                for m in pending_metrics
                if m.ts is not None
            ]
            at_out = [
                {
                    "ts": a.ts.isoformat(sep=" ", timespec="seconds") if a.ts else None,
                    "host": a.host,
                    "command": a.command,
                    "status": a.status,
                    "duration_ms": a.duration_ms,
                    "unsolicited": a.unsolicited,
                    "response": a.response,
                }
                for a in pending_at
            ]

            with self._lock:
                self._events += len(events_out)
                self._metrics += len(pending_metrics)
                self._at += len(pending_at)
            if time.monotonic() - last_batch_update > 1.0:
                last_batch_update = time.monotonic()
                counts = self.store.counts(batch_id)
                self.store.update_batch(
                    batch_id,
                    total=self._packets,
                    unique_count=counts["events"],
                    metric_count=counts["metrics"],
                    at_count=counts["at"],
                    first_ts=counts["first_ts"],
                    last_ts=counts["last_ts"],
                    message=(
                        f"监听 {self._bind_ip}:{self._port} · "
                        f"收包 {self._packets} · 日志 {counts['events']}"
                    ),
                )
            if events_out or metrics_out or at_out:
                self._emit(
                    {
                        "type": "syslog",
                        "data": {
                            "batch_id": batch_id,
                            "events": events_out,
                            "metrics": metrics_out,
                            "at": at_out,
                            "status": self.status(),
                        },
                    }
                )
            pending_events, pending_metrics, pending_at = [], [], []

        try:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    item = self._queue.get(timeout=0.15)
                except queue.Empty:
                    item = None
                if item is None:
                    flush()
                    last_flush = time.monotonic()
                    if self._stop.is_set():
                        break
                    continue
                _kind, rec, metrics, exchanges = item
                pending_events.append(rec)
                pending_metrics.extend(metrics)
                pending_at.extend(exchanges)
                if (
                    len(pending_events) >= 40
                    or len(pending_metrics) >= 200
                    or time.monotonic() - last_flush >= 0.25
                ):
                    flush()
                    last_flush = time.monotonic()
        finally:
            flush()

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
        self._emit({"type": "syslog_status", "data": self.status()})


__all__ = ["SyslogReceiver"]
