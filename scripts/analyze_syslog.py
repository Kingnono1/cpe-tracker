#!/usr/bin/env python3
"""离线分析 CPE syslog 包，输出统计、CSV 和曲线图。

用法::

    python scripts/analyze_syslog.py --input ../archive/syslog-analysis/syslog.tar.gz --out ../archive/syslog-analysis/_analysis/report
    python scripts/analyze_syslog.py --input ../archive/syslog-analysis/_analysis/syslog --out ../archive/syslog-analysis/_analysis/report

输出：

* ``summary.json``：格式、级别、主机、时间覆盖、指标范围、可行性结论；
* ``records.csv``：去重后的日志；
* ``metrics.csv``：从日志里提取的数值指标；
* ``at.csv``：AT 写入/应答配对；
* ``*.png``：级别分布、时间覆盖、信号曲线、速率估算、AT 频次。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import tarfile
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from app.services.syslog_parser import (  # noqa: E402
    LEVELS,
    SyslogRecord,
    assign_backfill_times,
    compute_rates,
    decode_line,
    extract_metrics,
    merge_records,
    pair_at,
    parse_lines,
)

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


# ---------------------------------------------------------------------------
# 输入
# ---------------------------------------------------------------------------


def prepare_input(path: Path, workdir: Path) -> Path:
    """接受目录或 tar.gz，返回包含日志的根目录。"""
    if path.is_dir():
        return path
    if not path.exists():
        raise SystemExit(f"输入不存在: {path}")
    workdir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "r:gz") as tf:
        # 只解日志和少量说明，vendor 里的 lnav 二进制没用
        members = [
            m
            for m in tf.getmembers()
            if m.isfile() and ("/logs/" in m.name or m.name.endswith("README.md"))
        ]
        if sys.version_info >= (3, 12):
            tf.extractall(workdir, members=members, filter="data")
        else:  # Python 3.9-3.11 没有 filter 参数
            tf.extractall(workdir, members=members)
    for candidate in (workdir / "syslog" / "logs", workdir / "logs"):
        if candidate.exists():
            return candidate.parent
    return workdir


def classify_file(path: Path, rel: str) -> str:
    """按文件名和相对路径判断格式。"""
    name = path.name
    if "vendor/" in rel or name.startswith("sys_info"):
        return "skip"
    if name.endswith(".live.log"):
        return "live"
    if name.endswith(".backfill.log") or name == "NJ_2W_CPE.log":
        return "backfill"
    if name == "monitor.log":
        return "monitor"
    if "/snapshots/" in rel or name.endswith(".prev"):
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
    last = valid[-1][0]
    last_clock = _device_clock(last.device_ts)
    if last_clock is None:
        return
    for rec in records:
        clock = _device_clock(rec.device_ts)
        if clock is None:
            rec.ts = anchor
        else:
            rec.ts = anchor + (clock - last_clock)


def _device_clock(text: str) -> Optional[datetime]:
    from app.services.syslog_parser import parse_device_clock

    return parse_device_clock(text)


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------


def pick_series(
    metrics: Iterable,
    kind: str,
    order: tuple[str, ...],
    bucket_s: int = 5,
) -> list:
    """同一指标有多个来源时，按优先级挑选，避免曲线互相打架。"""
    best: dict[tuple[str, datetime], tuple[int, object]] = {}
    for m in metrics:
        if m.kind != kind or m.ts is None:
            continue
        cmd = (m.extra or {}).get("source_cmd", "")
        rank = order.index(cmd) if cmd in order else len(order) + 1
        ts = m.ts.replace(second=(m.ts.second // bucket_s) * bucket_s, microsecond=0)
        key = (m.host, ts)
        old = best.get(key)
        if old is None or rank < old[0]:
            best[key] = (rank, m)
    return [item[1] for _, item in sorted(best.items(), key=lambda kv: (kv[0][1], kv[0][0]))]


def series_xy(points, max_gap_s: float = 300.0) -> tuple[list, list]:
    """把点列转成 x/y，并在大空洞处插 NaN，避免曲线跨断点直连。"""
    xs: list = []
    ys: list = []
    prev: Optional[datetime] = None
    for m in points:
        if m.ts is None:
            continue
        if prev is not None and (m.ts - prev).total_seconds() > max_gap_s:
            xs.append(m.ts)
            ys.append(float("nan"))
        xs.append(m.ts)
        ys.append(m.value)
        prev = m.ts
    return xs, ys


def summarize(
    records: list[SyslogRecord],
    metrics: list,
    rates: list,
    exchanges: list,
    files: list[tuple[Path, str]],
) -> dict:
    """生成 summary.json 的内容。"""
    levels = Counter(r.level or "未标注" for r in records)
    hosts = Counter(r.host or "未知" for r in records)
    sources = Counter(r.source for r in records)

    by_host: dict[str, dict] = {}
    for host in sorted({r.host for r in records if r.host}):
        rows = [r for r in records if r.host == host and (r.ts or r.local_ts)]
        if not rows:
            continue
        times = sorted((r.ts or r.local_ts) for r in rows)
        gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
        by_host[host] = {
            "records": len(rows),
            "first": times[0].isoformat(sep=" "),
            "last": times[-1].isoformat(sep=" "),
            "span_hours": round((times[-1] - times[0]).total_seconds() / 3600, 2),
            "gaps_over_60s": sum(1 for g in gaps if g > 60),
            "max_gap_s": round(max(gaps), 1) if gaps else 0,
        }

    metric_counts = Counter(m.kind for m in metrics)
    metric_ranges: dict[str, dict] = {}
    for kind in sorted(metric_counts):
        vals = [m.value for m in metrics if m.kind == kind and math.isfinite(m.value)]
        if not vals:
            continue
        vals.sort()
        metric_ranges[kind] = {
            "count": len(vals),
            "min": round(vals[0], 3),
            "p10": round(vals[int(len(vals) * 0.1)], 3),
            "median": round(vals[len(vals) // 2], 3),
            "p90": round(vals[int(len(vals) * 0.9)], 3),
            "max": round(vals[-1], 3),
            "unit": next(m.unit for m in metrics if m.kind == kind),
        }

    writes = Counter()
    for r in records:
        if r.direction == "W" and r.at_cmd:
            writes[r.at_cmd] += 1

    at_ok = sum(1 for e in exchanges if e.status == "OK")
    at_err = sum(1 for e in exchanges if e.status == "ERROR")
    at_urc = sum(1 for e in exchanges if e.unsolicited)

    nonzero_rates = [r for r in rates if r.value > 0.01]
    rate_peak_tx = max((r.value for r in rates if r.kind == "wan_tx_mbps"), default=0)
    rate_peak_rx = max((r.value for r in rates if r.kind == "wan_rx_mbps"), default=0)

    return {
        "generated_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
        "files": [
            {"path": p.name, "format": f}
            for p, f in files
        ],
        "file_count": len(files),
        "records": {
            "unique": len(records),
            "by_source": dict(sources),
            "by_level": dict(levels),
            "levels_known": sum(v for k, v in levels.items() if k != "未标注"),
            "levels_unknown": levels.get("未标注", 0),
        },
        "hosts": dict(hosts),
        "host_coverage": by_host,
        "metrics": {
            "total": len(metrics),
            "by_kind": dict(metric_counts),
            "ranges": metric_ranges,
        },
        "at": {
            "writes": sum(writes.values()),
            "exchanges": len(exchanges),
            "ok": at_ok,
            "error": at_err,
            "urc": at_urc,
            "top_commands": dict(writes.most_common(20)),
        },
        "rate_estimate": {
            "intervals": len(rates),
            "nonzero": len(nonzero_rates),
            "peak_rx_mbps": round(rate_peak_rx, 2),
            "peak_tx_mbps": round(rate_peak_tx, 2),
            "note": "来自 cpe_sys_status 的 60 秒累计计数器差分，仅作估算",
        },
    }


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


def write_csv(path: Path, header: list[str], rows: Iterable[list]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def write_outputs(
    out: Path,
    records: list[SyslogRecord],
    metrics: list,
    rates: list,
    exchanges: list,
    summary: dict,
) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    write_csv(
        out / "records.csv",
        ["time", "host", "level", "proc", "direction", "at_cmd", "source", "message"],
        (
            [
                (r.ts or r.local_ts).isoformat(sep=" ") if (r.ts or r.local_ts) else "",
                r.host,
                r.level,
                r.proc,
                r.direction,
                r.at_cmd,
                r.source,
                r.message.replace("\n", "\\n"),
            ]
            for r in records
        ),
    )
    write_csv(
        out / "metrics.csv",
        ["time", "host", "kind", "value", "unit", "source", "source_cmd", "raw"],
        (
            [
                m.ts.isoformat(sep=" ") if m.ts else "",
                m.host,
                m.kind,
                m.value,
                m.unit,
                m.source,
                (m.extra or {}).get("source_cmd", ""),
                m.raw,
            ]
            for m in metrics
        ),
    )
    write_csv(
        out / "at.csv",
        ["time", "command", "status", "duration_ms", "unsolicited", "response"],
        (
            [
                e.ts.isoformat(sep=" ") if e.ts else "",
                e.command,
                e.status,
                e.duration_ms if e.duration_ms is not None else "",
                int(e.unsolicited),
                e.response.replace("\n", "\\n"),
            ]
            for e in exchanges
        ),
    )
    write_csv(
        out / "rates.csv",
        ["time", "kind", "mbps", "gap_s", "estimated"],
        (
            [
                r.ts.isoformat(sep=" ") if r.ts else "",
                r.kind,
                round(r.value, 3),
                (r.extra or {}).get("gap_s", ""),
                int((r.extra or {}).get("estimated", False)),
            ]
            for r in rates
        ),
    )


# ---------------------------------------------------------------------------
# 图表
# ---------------------------------------------------------------------------


def make_charts(
    out: Path,
    records: list[SyslogRecord],
    metrics: list,
    rates: list,
    summary: dict,
) -> list[Path]:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 未生成图表（matplotlib 不可用: {exc}）")
        return []

    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["figure.facecolor"] = "#0f172a"
    plt.rcParams["axes.facecolor"] = "#111c31"
    plt.rcParams["axes.edgecolor"] = "#334155"
    plt.rcParams["axes.labelcolor"] = "#cbd5e1"
    plt.rcParams["xtick.color"] = "#94a3b8"
    plt.rcParams["ytick.color"] = "#94a3b8"
    plt.rcParams["text.color"] = "#e2e8f0"
    plt.rcParams["grid.color"] = "#1e293b"

    paths: list[Path] = []

    # ---- 级别分布 ----
    fig, ax = plt.subplots(figsize=(9, 4.2))
    levels = summary["records"]["by_level"]
    order = list(LEVELS) + ["未标注"]
    names = [x for x in order if levels.get(x)]
    values = [levels[x] for x in names]
    colors = {
        "emerg": "#ef4444",
        "alert": "#f97316",
        "crit": "#f59e0b",
        "err": "#ef4444",
        "warning": "#f59e0b",
        "notice": "#38bdf8",
        "info": "#22c55e",
        "debug": "#64748b",
        "未标注": "#475569",
    }
    bars = ax.bar(names, values, color=[colors.get(x, "#64748b") for x in names])
    ax.set_title("日志级别分布")
    ax.set_ylabel("条数")
    ax.grid(axis="y", alpha=0.35)
    for b, v in zip(bars, values):
        ax.text(b.get_x() + b.get_width() / 2, v, f"{v:,}", ha="center", va="bottom", fontsize=9)
    fig.tight_layout()
    p = out / "01_levels.png"
    fig.savefig(p, dpi=150)
    plt.close(fig)
    paths.append(p)

    # ---- 时间覆盖（按小时计数） ----
    fig, ax = plt.subplots(figsize=(11, 4.2))
    buckets: dict[datetime, int] = defaultdict(int)
    for r in records:
        ts = r.ts or r.local_ts
        if ts:
            buckets[ts.replace(minute=0, second=0, microsecond=0)] += 1
    if buckets:
        xs = sorted(buckets)
        ax.bar(xs, [buckets[x] for x in xs], width=timedelta(minutes=50), color="#38bdf8", alpha=0.85)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H:%M"))
        ax.xaxis.set_major_locator(mdates.AutoDateLocator())
    ax.set_title("日志时间覆盖（每小时条数；空白=没有数据）")
    ax.set_ylabel("条数")
    ax.grid(axis="y", alpha=0.35)
    fig.autofmt_xdate()
    fig.tight_layout()
    p = out / "02_coverage.png"
    fig.savefig(p, dpi=150)
    plt.close(fig)
    paths.append(p)

    # ---- 信号曲线 ----
    series = {
        "rsrp": pick_series(metrics, "rsrp", ("MONSC", "CERSSI", "ANLEVEL", "HCSQ")),
        "rsrq": pick_series(metrics, "rsrq", ("MONSC", "CERSSI", "ANLEVEL", "HCSQ")),
        "sinr": pick_series(metrics, "sinr", ("MONSC", "CERSSI")),
    }
    if any(series.values()):
        # 只画指标最多的那台设备，避免 LTE/NR 两台设备混在一条线上
        host_count = Counter(
            m.host for m in metrics if m.kind == "rsrp" and (m.extra or {}).get("source_cmd") == "MONSC"
        )
        primary_host = host_count.most_common(1)[0][0] if host_count else ""
        series = {
            k: [m for m in v if not primary_host or m.host == primary_host]
            for k, v in series.items()
        }
        if not any(series.values()):
            primary_host = ""
            series = {
                "rsrp": pick_series(metrics, "rsrp", ("MONSC", "CERSSI", "ANLEVEL", "HCSQ")),
                "rsrq": pick_series(metrics, "rsrq", ("MONSC", "CERSSI", "ANLEVEL", "HCSQ")),
                "sinr": pick_series(metrics, "sinr", ("MONSC", "CERSSI")),
            }
        fig, axes = plt.subplots(3, 1, figsize=(12, 8.5), sharex=True)
        specs = [
            ("rsrp", "RSRP（接收信号功率）", "dBm", "#22c55e"),
            ("rsrq", "RSRQ（信号质量）", "dB", "#38bdf8"),
            ("sinr", "SINR（信噪比）", "dB", "#f59e0b"),
        ]
        for ax, (kind, title, unit, color) in zip(axes, specs):
            pts = [m for m in series[kind] if m.ts]
            if pts:
                xs, ys = series_xy(pts)
                ax.plot(xs, ys, color=color, lw=1.2)
                ax.fill_between(xs, ys, alpha=0.12, color=color)
            ax.set_title(title)
            ax.set_ylabel(unit)
            ax.grid(alpha=0.35)
        axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H:%M"))
        axes[-1].xaxis.set_major_locator(mdates.AutoDateLocator())
        fig.suptitle(
            f"CPE 信号曲线 · {primary_host or '全部设备'}（来自 MONSC/CERSSI，空白段为采集中断）"
        )
        fig.autofmt_xdate()
        fig.tight_layout()
        p = out / "03_signal.png"
        fig.savefig(p, dpi=150)
        plt.close(fig)
        paths.append(p)

    # ---- 速率估算 ----
    if rates:
        fig, ax = plt.subplots(figsize=(12, 4.5))
        for kind, color, label in (
            ("wan_tx_mbps", "#38bdf8", "TX 估算"),
            ("wan_rx_mbps", "#f59e0b", "RX 估算"),
        ):
            pts = [r for r in rates if r.kind == kind and r.ts]
            pts.sort(key=lambda r: r.ts)
            if pts:
                xs, ys = series_xy(pts, max_gap_s=180)
                ax.step(
                    xs,
                    ys,
                    where="post",
                    color=color,
                    lw=1.4,
                    label=label,
                )
        ax.set_title("WAN 速率估算（60 秒累计计数器差分，含回绕/复位处理）")
        ax.set_ylabel("Mbps")
        ax.grid(alpha=0.35)
        ax.legend(loc="upper right")
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H:%M"))
        ax.xaxis.set_major_locator(mdates.AutoDateLocator())
        fig.autofmt_xdate()
        fig.tight_layout()
        p = out / "04_rate.png"
        fig.savefig(p, dpi=150)
        plt.close(fig)
        paths.append(p)

    # ---- AT 命令频次 ----
    top = summary["at"]["top_commands"]
    if top:
        fig, ax = plt.subplots(figsize=(9, 5))
        items = list(top.items())[:15][::-1]
        ax.barh([k for k, _ in items], [v for _, v in items], color="#a78bfa")
        ax.set_title("AT 写入命令频次（Top 15）")
        ax.set_xlabel("次数")
        ax.grid(axis="x", alpha=0.35)
        fig.tight_layout()
        p = out / "05_at.png"
        fig.savefig(p, dpi=150)
        plt.close(fig)
        paths.append(p)

    return paths


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="离线分析 CPE syslog 包")
    ap.add_argument("--input", required=True, help="tar.gz 或解压后的目录")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--no-charts", action="store_true", help="只输出 CSV/JSON")
    args = ap.parse_args()

    input_path = Path(args.input).expanduser().resolve()
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="cpe-syslog-") as tmp:
        root = prepare_input(input_path, Path(tmp))
        files: list[tuple[Path, str]] = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            fmt = classify_file(path, rel)
            if fmt in ("skip", "unknown"):
                continue
            files.append((path, fmt))

        print(f"输入: {root}")
        print(f"发现 {len(files)} 个日志文件")

        records: list[SyslogRecord] = []
        seq = 0
        for path, fmt in files:
            lines = read_lines(path)
            if not lines:
                continue
            recs = list(parse_lines(lines, fmt=fmt, source=fmt, start_seq=seq))
            rel = path.relative_to(root).as_posix()
            for rec in recs:
                rec.origin = rel
            if fmt == "raw" and recs:
                anchor_raw_records(recs, datetime.fromtimestamp(path.stat().st_mtime))
            for rec in recs:
                rec.host = canon_host(rec.host)
            records.extend(recs)
            seq += len(recs)
            print(f"  {rel:52} {fmt:9} {len(recs):6} 条")

        assign_backfill_times(records)
        unique = merge_records(records)
        print(f"原始 {len(records)} 条 -> 去重后 {len(unique)} 条")

        metrics = []
        for rec in unique:
            metrics.extend(extract_metrics(rec))
        rates = compute_rates(metrics)
        exchanges = pair_at(unique)

        summary = summarize(unique, metrics, rates, exchanges, files)
        write_outputs(out, unique, metrics, rates, exchanges, summary)
        if not args.no_charts:
            charts = make_charts(out, unique, metrics, rates, summary)
            print(f"图表: {len(charts)} 张")

        print("\n=== 关键结论 ===")
        print(f"唯一日志: {len(unique):,} 条 | 有级别: {summary['records']['levels_known']:,} | 无级别: {summary['records']['levels_unknown']:,}")
        for host, info in summary["host_coverage"].items():
            print(
                f"  {host:15} {info['records']:6} 条  {info['first']} → {info['last']}  "
                f"{info['span_hours']}h  最大空洞 {info['max_gap_s']}s"
            )
        for kind in ("rsrp", "rsrq", "sinr", "chip_temp_max", "wan_tx_mbps", "wan_rx_mbps"):
            if kind in summary["metrics"]["ranges"]:
                r = summary["metrics"]["ranges"][kind]
                print(f"  {kind:14} n={r['count']:5}  {r['min']} .. {r['max']} {r['unit']}")
        print(
            f"  AT: {summary['at']['exchanges']} 组 | OK {summary['at']['ok']} / "
            f"ERR {summary['at']['error']} / URC {summary['at']['urc']}"
        )
        print(f"输出目录: {out}")


if __name__ == "__main__":
    main()
