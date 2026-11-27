"""把 syslog.tar.gz / 日志目录导入日志库。

导入在后台线程跑，避免几万行解析卡住 Web 服务。前端轮询批次状态，
完成后一次性加载快照。
"""

from __future__ import annotations

import gzip
import shutil
import tarfile
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from app.services.syslog_parser import (
    MetricSample,
    SyslogRecord,
    assign_backfill_times,
    compute_rates,
    decode_line,
    detect_format,
    extract_metrics,
    merge_records,
    pair_at,
    parse_lines,
    select_chart_metrics,
)
from app.services.syslog_store import SyslogStore
from app.utils.logging import logger

MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"

HOST_ALIASES = {
    "192.168.8.33": "BJ_CPE_S",
    "BJ_CPE_S": "BJ_CPE_S",
    "192.168.8.44": "NJ_2W_CPE",
    "NJ_2W_CPE": "NJ_2W_CPE",
    "NJ_2W_CPE_M": "NJ_2W_CPE",
    "NJ_2W_CPE-5515": "NJ_2W_CPE",
}


def canon_host(host: str) -> str:
    """把 IP 和主机名统一，避免同一条日志被当成两台设备。"""
    return HOST_ALIASES.get(host, host)


def classify_file(path: Path, rel: str) -> str:
    """按文件名和相对路径判断日志格式。"""
    name = path.name
    if "vendor/" in rel or name.startswith("sys_info"):
        return "skip"
    if name.endswith(".live.log"):
        return "live"
    if name.endswith(".backfill.log") or name == "NJ_2W_CPE.log":
        return "backfill"
    if name == "monitor.log":
        return "monitor"
    if "/snapshots/" in rel or rel.endswith(".prev") or name == ".prev":
        return "raw"
    if "/by-host/" in rel or name == "all.log":
        return "legacy"
    if name.startswith("sys_log") and name.endswith(".txt"):
        return "raw"
    if name.endswith((".log", ".txt")):
        return "unknown"
    return "skip"


def read_lines(path: Path) -> list[str]:
    lines: list[str] = []
    with path.open("rb") as fh:
        for raw in fh:
            lines.append(decode_line(raw.rstrip(b"\r\n")))
    return lines


def anchor_raw_records(records: list[SyslogRecord], anchor: datetime) -> None:
    """把原始快照的最后一条对齐到文件时间，向前还原相对时间。"""
    valid = [(r, r.device_ts) for r in records if r.device_ts]
    if not valid:
        return
    from app.services.syslog_parser import parse_device_clock

    last_clock = parse_device_clock(valid[-1][1])
    if last_clock is None:
        return
    for rec in records:
        clock = parse_device_clock(rec.device_ts)
        rec.ts = anchor if clock is None else anchor + (clock - last_clock)


class SyslogImporter:
    """后台导入任务管理器。"""

    def __init__(self, store: SyslogStore, base_dir: Path) -> None:
        self.store = store
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()

    def start_import(
        self,
        source_path: Path,
        name: str,
        cleanup: bool = False,
    ) -> int:
        """创建批次并启动后台导入，返回批次 ID。"""
        batch_id = self.store.create_batch(name, str(source_path))
        t = threading.Thread(
            target=self._run,
            args=(batch_id, source_path, name, cleanup),
            name=f"syslog-import-{batch_id}",
            daemon=True,
        )
        self._threads = [x for x in self._threads if x.is_alive()]
        self._threads.append(t)
        t.start()
        return batch_id

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    # 后台流程
    # ------------------------------------------------------------------
    def _run(self, batch_id: int, source_path: Path, name: str, cleanup: bool) -> None:
        try:
            self.store.update_batch(
                batch_id, status="parsing", progress=3, message="正在准备日志包"
            )
            with tempfile.TemporaryDirectory(
                dir=str(self.base_dir), prefix=f"import-{batch_id}-"
            ) as tmp:
                root = self._prepare_source(source_path, Path(tmp))
                files = self._collect_files(root)
                if not files:
                    raise RuntimeError("没有找到可解析的日志文件")
                self.store.update_batch(
                    batch_id,
                    progress=8,
                    message=f"发现 {len(files)} 个日志文件",
                )

                records: list[SyslogRecord] = []
                seq = 0
                for i, (path, fmt) in enumerate(files):
                    if self._stop.is_set():
                        raise RuntimeError("导入已取消")
                    lines = read_lines(path)
                    if not lines:
                        continue
                    recs = list(parse_lines(lines, fmt=fmt, source=fmt, start_seq=seq))
                    rel = path.relative_to(root).as_posix()
                    for rec in recs:
                        rec.origin = rel
                        rec.host = canon_host(rec.host)
                    if fmt == "raw" and recs:
                        anchor_raw_records(
                            recs, datetime.fromtimestamp(path.stat().st_mtime)
                        )
                    records.extend(recs)
                    seq += len(recs)
                    progress = 8 + int(47 * (i + 1) / max(1, len(files)))
                    self.store.update_batch(
                        batch_id,
                        progress=progress,
                        message=f"解析 {rel}（{len(recs)} 条）",
                    )

                if not records:
                    raise RuntimeError("日志文件里没有解析到有效记录")

                self.store.update_batch(
                    batch_id, progress=58, message="正在合并实时流/补漏流"
                )
                assign_backfill_times(records)
                unique = merge_records(records)
                if not unique:
                    raise RuntimeError("去重后没有有效记录")

                self.store.update_batch(
                    batch_id,
                    progress=68,
                    message=f"正在提取指标（{len(unique)} 条）",
                )
                raw_metrics: list[MetricSample] = []
                for rec in unique:
                    raw_metrics.extend(extract_metrics(rec))
                rates = compute_rates(raw_metrics)
                metrics = select_chart_metrics(raw_metrics + rates)
                exchanges = pair_at(unique)

                self.store.update_batch(
                    batch_id, status="storing", progress=78, message="正在写入日志库"
                )
                inserted = self.store.insert_events(batch_id, unique)
                self.store.insert_metrics(batch_id, metrics)
                self.store.insert_at(batch_id, exchanges)

                times = [r.ts or r.local_ts for r in unique if (r.ts or r.local_ts)]
                first_ts = min(times).isoformat(sep=" ", timespec="seconds") if times else None
                last_ts = max(times).isoformat(sep=" ", timespec="seconds") if times else None
                self.store.update_batch(
                    batch_id,
                    status="done",
                    progress=100,
                    message="导入完成",
                    total=len(records),
                    unique_count=inserted,
                    metric_count=len(metrics),
                    at_count=len(exchanges),
                    first_ts=first_ts,
                    last_ts=last_ts,
                )
                logger.success(
                    f"日志导入完成: {name} | {len(records)} -> {len(unique)} 条（入库 {inserted}） | "
                    f"{len(metrics)} 指标 | {len(exchanges)} 组 AT"
                )
        except Exception as e:  # noqa: BLE001
            logger.error(f"日志导入失败: {name} | {e}")
            self.store.update_batch(
                batch_id,
                status="error",
                progress=100,
                message=str(e),
            )
        finally:
            if cleanup:
                try:
                    source_path.unlink(missing_ok=True)
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # 输入准备
    # ------------------------------------------------------------------
    def _prepare_source(self, source: Path, tmp: Path) -> Path:
        if source.is_dir():
            return source
        if not source.exists():
            raise RuntimeError(f"文件不存在: {source}")

        # tar.gz / tgz
        if tarfile.is_tarfile(source):
            dest = tmp / "extract"
            dest.mkdir(parents=True, exist_ok=True)
            self._safe_extract(source, dest)
            for candidate in (dest / "syslog", dest):
                logs = candidate / "logs"
                if logs.exists():
                    return candidate
            return dest

        # 单文件 .gz（不是 tar）
        if source.suffix.lower() == ".gz":
            dest = tmp / "single"
            dest.mkdir(parents=True, exist_ok=True)
            target = dest / (source.stem or "upload.log")
            with gzip.open(source, "rb") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            return dest

        # 普通 .log / .txt
        dest = tmp / "single"
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest / source.name)
        return dest

    @staticmethod
    def _safe_extract(source: Path, dest: Path) -> None:
        with tarfile.open(source, "r:*") as tf:
            members = []
            root = dest.resolve()
            for m in tf.getmembers():
                if not m.isfile():
                    continue
                # 只解日志和说明，跳过 Linux 二进制
                low = m.name.lower()
                if not (
                    low.endswith((".log", ".txt", ".prev"))
                    or m.name.startswith("logs/")
                    or "/logs/" in m.name
                    or low.endswith("readme.md")
                ):
                    continue
                target = (dest / m.name).resolve()
                if root not in target.parents and target != root:
                    continue
                members.append(m)
            if not members:
                raise RuntimeError("压缩包里没有 logs 目录")
            import sys

            if sys.version_info >= (3, 12):
                tf.extractall(dest, members=members, filter="data")
            else:
                tf.extractall(dest, members=members)

    def _collect_files(self, root: Path) -> list[tuple[Path, str]]:
        files: list[tuple[Path, str]] = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            fmt = classify_file(path, rel)
            if fmt == "skip":
                continue
            if fmt == "unknown":
                # 单文件上传时按内容判断
                try:
                    first = read_lines(path)[:3]
                except OSError:
                    continue
                for line in first:
                    guess = detect_format(line)
                    if guess not in ("unknown", "monitor"):
                        fmt = guess
                        break
                if fmt == "unknown":
                    continue
            files.append((path, fmt))
        return files


__all__ = ["SyslogImporter", "canon_host", "classify_file"]
