"""CPE syslog 解析核心。

这个模块只做纯文本解析，不依赖 FastAPI / 数据库，便于：

* 命令行离线分析历史日志包；
* 实时接收时复用同一套规则；
* 单元测试直接用一段文本验证，不需要起服务。

日志包里实际出现了四种格式：

1. 实时流（``*.live.log``）
   ``本机时间 来源IP 级别 设备时间 进程[pid]: 正文``
2. 补漏流（``*.backfill.log``）
   ``本机时间 | 设备时间 [年份] 主机 [facility.level] 进程[pid]: 正文``
   补漏流会按设备原文的换行拆成多行，没有前缀的行是上一条的续行。
3. 设备原始快照（``snapshots/*.log``）
   ``Feb 16 12:35:21 主机 user.debug 进程[pid]: 正文``
4. 早期接收器（``by-host/*.log``、``all.log``）
   ``本机时间 来源IP [级别] <udp|tcp> 正文``

时间说明：设备时钟不可信（出现过 1970-01-01 和 2 月 16 日），
因此图表/回放优先使用本机接收时间；补漏流再用设备时间在批次内还原先后顺序。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Iterator, Optional

LEVELS = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")
"""syslog 严重级别，从高到低。"""

LEVEL_RANK = {name: i for i, name in enumerate(LEVELS)}
"""级别到排序值的映射；数字越小越严重。"""

LEVEL_ALIASES = {
    "emergency": "emerg",
    "panic": "emerg",
    "error": "err",
    "warn": "warning",
    "critical": "crit",
}

_MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
_DEV_TS = (
    r"((?:" + _MONTHS + r")\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})"
    r"(?:\s+(\d{4}))?"
)
_FACILITY = r"(?:user|daemon|kern|syslog|auth|local[0-7])"

_LIVE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+"
    r"(\S+)\s+([A-Za-z]+)\s+(.*)$",
    re.S,
)
_BACKFILL_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*\|\s?(.*)$",
    re.S,
)
_LEGACY_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(\S+)\s+"
    r"\[([A-Za-z]+)\]\s+<(\w+)>\s+(.*)$",
    re.S,
)
_RAW_RE = re.compile(
    r"^((?:" + _MONTHS + r")\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\s+(\S+)\s+(.*)$",
    re.S,
)
_MONITOR_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(.*)$",
    re.S,
)
_PROC_RE = re.compile(r"^([A-Za-z0-9_.\-]+)\[(\d+)\]:\s?(.*)$", re.S)
_PROC_NOPID_RE = re.compile(r"^([A-Za-z0-9_.\-]+):\s?(.*)$", re.S)
_DEV_TS_RE = re.compile(r"^" + _DEV_TS + r"\s+(.*)$", re.S)
_FACILITY_LEVEL_RE = re.compile(r"^(" + _FACILITY + r"\.\w+)\s+(.*)$", re.S)

_WRITE_RE = re.compile(r"^Write:\s?(.*)$", re.S)
_READ_RE = re.compile(r"^Read(?:\[(\d+)\])?:\s?(.*)$", re.S)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class SyslogRecord:
    """一条归一化后的日志。"""

    seq: int = 0
    """原始读取顺序，用于同一秒内的稳定排序。"""
    ts: Optional[datetime] = None
    """用于图表/回放的事件时间。"""
    local_ts: Optional[datetime] = None
    """采集端收到日志的本机时间。"""
    device_ts: str = ""
    """设备原文时间，保留未解析字符串（设备时钟可能错误）。"""
    host: str = ""
    level: str = ""
    """归一化级别；空字符串表示日志本身没有级别。"""
    facility: str = ""
    proc: str = ""
    pid: str = ""
    direction: str = ""
    """AT 方向：``W`` 写入、``R`` 读取，普通日志为空。"""
    at_cmd: str = ""
    """AT 命令名或响应前缀，例如 ``AT^HCSQ`` / ``^HCSQ``。"""
    message: str = ""
    """进程名之后的完整正文，保留换行。"""
    raw: str = ""
    """原始整行（补漏流含续行）。"""
    source: str = ""
    """来源类别：live / backfill / raw / legacy / monitor。"""
    origin: str = ""
    """来源文件（分析多个文件时用于分批，不参与去重）。"""
    frags: int = 0
    """补漏流中拼进来的续行数量。"""

    def to_dict(self) -> dict[str, Any]:
        """转成可直接 JSON 序列化的字典。"""
        return {
            "seq": self.seq,
            "ts": self.ts.isoformat(sep=" ") if self.ts else None,
            "local_ts": self.local_ts.isoformat(sep=" ") if self.local_ts else None,
            "device_ts": self.device_ts,
            "host": self.host,
            "level": self.level,
            "facility": self.facility,
            "proc": self.proc,
            "pid": self.pid,
            "direction": self.direction,
            "at_cmd": self.at_cmd,
            "message": self.message,
            "source": self.source,
            "origin": self.origin,
            "frags": self.frags,
        }


@dataclass
class AtExchange:
    """一组 AT 写入/读取。"""

    ts: Optional[datetime]
    command: str
    response: str = ""
    status: str = ""
    """``OK`` / ``ERROR`` / ``TIMEOUT`` / ``URC``。"""
    unsolicited: bool = False
    duration_ms: Optional[int] = None
    host: str = ""


@dataclass
class MetricSample:
    """从日志里提取出的一个数值指标。"""

    ts: Optional[datetime]
    host: str
    kind: str
    value: float
    unit: str = ""
    source: str = ""
    raw: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def decode_line(raw: bytes) -> str:
    """按 UTF-8 → GB18030 → Latin-1 的顺序解码一行。

    实时流里的中文事件标记（``--- 设备静默 ---``）是 GBK 编码，
    其余大多是 UTF-8，必须逐行兜底，不能整文件用一种编码。
    """
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def normalize_level(raw: str) -> str:
    """把 ``warn`` / ``user.debug`` / ``ERROR`` 统一成标准级别名。"""
    text = (raw or "").strip().lower()
    if not text:
        return ""
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    text = LEVEL_ALIASES.get(text, text)
    return text if text in LEVEL_RANK else ""


def normalize_controls(text: str) -> str:
    """把日志里转义过的换行统一成 ``\\n``，便于后续正则。"""
    text = (
        text.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    # 只把“独立的 ^M”（后面是空白/结尾/另一个 ^M）当回车；
    # ^MONSC、^HCSQ 这类命令名不能被误伤。
    return re.sub(r"\^[Mm](?=\s|$|\^)", "\n", text)


def mask_sensitive(text: str) -> str:
    """日志展示/入库前遮盖明显的口令字段。

    这个 CPE 的 goahead 会把网页登录写成 ``UserLogin, input=admin,密码``；
    密码不应该出现在界面、收藏、导出或分享出去的日志里。
    """
    if not text:
        return text
    text = re.sub(
        r"(?i)(UserLogin,\s*input=[^,\s]+,)([^,\s]+)",
        r"\1******",
        text,
    )
    text = re.sub(
        r"(?i)\b(password|passwd|pwd)\s*[=:]\s*[^\s,;]+",
        r"\1=******",
        text,
    )
    return text


def detect_format(line: str) -> str:
    """判断一行属于哪种日志格式。"""
    text = line.lstrip("\ufeff").strip()
    if _LEGACY_RE.match(text):
        return "legacy"
    # backfill 有明确的 `|` 分隔符，比 live 更特异，需先判断：
    # live 的 host 段放宽为 `\S+` 后，会误吞 `时间 | 正文` 的 `|`。
    if _BACKFILL_RE.match(text):
        return "backfill"
    if _LIVE_RE.match(text):
        return "live"
    if _RAW_RE.match(text):
        return "raw"
    if _MONITOR_RE.match(text):
        return "monitor"
    return "unknown"


def _to_dt(text: str) -> Optional[datetime]:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _split_proc(text: str) -> tuple[str, str, str]:
    """从正文里拆出进程名、pid 和消息。"""
    m = _PROC_RE.match(text)
    if m:
        return m.group(1), m.group(2), m.group(3)
    m = _PROC_NOPID_RE.match(text)
    if m and not text.startswith(("+", "^")):
        return m.group(1), "", m.group(2)
    return "", "", text


def _strip_device_ts(text: str) -> tuple[str, str]:
    """拆出设备时间前缀，返回 ``(device_ts, 剩余正文)``。"""
    m = _DEV_TS_RE.match(text)
    if not m:
        return "", text
    dev = m.group(1)
    if m.group(2):
        dev += " " + m.group(2)
    return dev, m.group(3)


def _apply_at(rec: SyslogRecord) -> None:
    """识别 Write / Read 并填充方向与 AT 命令名。"""
    m = _WRITE_RE.match(rec.message)
    if m:
        body = normalize_controls(m.group(1)).strip()
        rec.direction = "W"
        rec.at_cmd = body.split("?", 1)[0].split("=", 1)[0].strip()
        return
    m = _READ_RE.match(rec.message)
    if m:
        body = normalize_controls(m.group(2)).strip()
        rec.direction = "R"
        first = body.split("\n", 1)[0].strip()
        rec.at_cmd = first.split(":", 1)[0].strip() or first[:24]


def apply_at_fields(rec: SyslogRecord) -> None:
    """给手工构造的 SyslogRecord 补上 Write/Read 方向与 AT 命令名。"""
    _apply_at(rec)


def _new_record(**kwargs: Any) -> SyslogRecord:
    rec = SyslogRecord(**kwargs)
    _apply_at(rec)
    return rec


# ---------------------------------------------------------------------------
# 各格式解析
# ---------------------------------------------------------------------------


def parse_line(line: str, fmt: str = "", source: str = "") -> Optional[SyslogRecord]:
    """解析一条**独立**日志行。

    补漏流的续行不能单独调用本函数，请用 :func:`parse_lines`。
    """
    text = line.lstrip("\ufeff").strip()
    fmt = fmt or detect_format(text)
    if not text:
        return None

    if fmt == "live":
        m = _LIVE_RE.match(text)
        if not m:
            return None
        local, host, level, rest = m.groups()
        local_dt = _to_dt(local)
        dev, rest = _strip_device_ts(rest)
        proc, pid, message = _split_proc(rest)
        return _new_record(
            local_ts=local_dt,
            ts=local_dt,
            device_ts=dev,
            host=host,
            level=normalize_level(level),
            proc=proc,
            pid=pid,
            message=message,
            raw=text,
            source=source or "live",
        )

    if fmt == "legacy":
        m = _LEGACY_RE.match(text)
        if not m:
            return None
        local, host, level, _proto, rest = m.groups()
        local_dt = _to_dt(local)
        dev, rest = _strip_device_ts(rest)
        proc, pid, message = _split_proc(rest)
        return _new_record(
            local_ts=local_dt,
            ts=local_dt,
            device_ts=dev,
            host=host,
            level=normalize_level(level),
            proc=proc,
            pid=pid,
            message=message,
            raw=text,
            source=source or "legacy",
        )

    if fmt == "raw":
        m = _RAW_RE.match(text)
        if not m:
            return None
        dev, host, rest = m.groups()
        level = ""
        lm = _FACILITY_LEVEL_RE.match(rest)
        if lm:
            level = normalize_level(lm.group(1))
            rest = lm.group(2)
        proc, pid, message = _split_proc(rest)
        return _new_record(
            ts=None,
            device_ts=dev,
            host=host,
            level=level,
            proc=proc,
            pid=pid,
            message=message,
            raw=text,
            source=source or "raw",
        )

    if fmt == "monitor":
        m = _MONITOR_RE.match(text)
        if not m:
            return None
        local, message = m.groups()
        local_dt = _to_dt(local)
        return _new_record(
            local_ts=local_dt,
            ts=local_dt,
            host="monitor",
            message=message,
            raw=text,
            source=source or "monitor",
        )

    return None


def _parse_backfill_body(local: str, body: str, raw: str, source: str) -> SyslogRecord:
    """解析补漏流正文（已经去掉本地时间和 ``|``）。"""
    local_dt = _to_dt(local)
    dev, body = _strip_device_ts(body)
    host = ""
    level = ""
    facility = ""

    # 形式一：主机 + facility.level + 进程
    m = re.match(r"^(\S+)\s+(" + _FACILITY + r"\.\w+)\s+(.*)$", body, re.S)
    if m:
        host = m.group(1)
        facility, level = m.group(2).split(".", 1)
        level = normalize_level(level)
        body = m.group(3)
    else:
        # 形式二：主机 + 进程[pid]: 正文
        m = re.match(
            r"^(\S+)\s+([A-Za-z0-9_.\-]+)(?:\[\d+\])?:\s?(.*)$", body, re.S
        )
        if m:
            host = m.group(1)
            body = body[len(host) :].lstrip()
        else:
            # 无法识别主机时保留正文，避免丢数据
            body = body

    proc, pid, message = _split_proc(body)
    return _new_record(
        local_ts=local_dt,
        ts=local_dt,
        device_ts=dev,
        host=host,
        level=level,
        facility=facility,
        proc=proc,
        pid=pid,
        message=message,
        raw=raw,
        source=source or "backfill",
    )


def parse_lines(
    lines: Iterable[str],
    fmt: str = "",
    source: str = "",
    start_seq: int = 0,
) -> Iterator[SyslogRecord]:
    """按文件解析多行；自动把补漏流的续行并回上一条。

    Args:
        lines: 文本行迭代器
        fmt: 强制格式；为空时按第一行检测
        source: 来源标签
        start_seq: 起始序号，合并多个文件时保持稳定顺序

    Yields:
        SyslogRecord
    """
    seq = start_seq
    prev: Optional[SyslogRecord] = None
    current_fmt = fmt

    for raw_line in lines:
        text = raw_line.lstrip("\ufeff")
        stripped = text.strip()
        if not stripped:
            continue
        if not current_fmt or current_fmt == "unknown":
            current_fmt = detect_format(stripped)

        if current_fmt == "backfill":
            m = _BACKFILL_RE.match(stripped)
            if not m:
                continue
            local, body = m.groups()
            # 续行：没有设备时间前缀，也没有主机名
            if not re.match(r"^(?:" + _MONTHS + r")\s+\d", body):
                if prev is not None:
                    prev.message += "\n" + body
                    prev.raw += "\n" + stripped
                    prev.frags += 1
                continue
            rec = _parse_backfill_body(local, body, stripped, source or "backfill")
            rec.seq = seq
            seq += 1
            prev = rec
            yield rec
            continue

        rec = parse_line(stripped, current_fmt, source)
        if rec is None:
            continue
        rec.seq = seq
        seq += 1
        prev = rec
        yield rec


# ---------------------------------------------------------------------------
# 时间还原
# ---------------------------------------------------------------------------

_DEV_DT_RE = re.compile(
    r"^(" + _MONTHS + r")\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})"
)


def parse_device_clock(text: str, year: int = 2000) -> Optional[datetime]:
    """解析设备时间（不带时区），用于补漏批次内排序。

    年份经常是 1970 或缺失，这里只借它算相对差值，不参与真实日期。
    """
    m = _DEV_DT_RE.match(text or "")
    if not m:
        return None
    mon = _MONTHS.split("|").index(m.group(1)) + 1
    try:
        return datetime(year, mon, int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)))
    except ValueError:
        return None


def assign_backfill_times(records: list[SyslogRecord]) -> None:
    """用补漏批次内的设备时间还原事件时间。

    补漏流每批的本机时间相同（一次拉取），但设备时间保留了原始先后。
    以每批**最后一条**对齐本机拉到的时间，再向前推算，既不打乱顺序，
    也不会把几小时前的启动日志压缩到同一秒。
    """
    batches: dict[tuple[str, datetime], list[SyslogRecord]] = {}
    for rec in records:
        if rec.source != "backfill" or rec.local_ts is None:
            continue
        batches.setdefault((rec.origin, rec.local_ts), []).append(rec)

    for (_origin, local), batch in batches.items():
        # 按设备时间的单调段切分；设备重启/时钟跳变时重新锚定
        segments: list[list[tuple[SyslogRecord, datetime]]] = []
        segment: list[tuple[SyslogRecord, datetime]] = []
        last_clock: Optional[datetime] = None

        for rec in batch:
            clock = parse_device_clock(rec.device_ts)
            if clock is None:
                rec.ts = local
                continue
            # 设备时钟可能从 1970 跳到 2026，也可能被 NTP 往回调；
            # 跨 7 天或回退超过 30 分钟就视为新分段，避免整批时间被拉飞。
            if last_clock is not None and (
                clock < last_clock - timedelta(minutes=30)
                or clock > last_clock + timedelta(days=7)
            ):
                if segment:
                    segments.append(segment)
                segment = []
            segment.append((rec, clock))
            last_clock = clock
        if segment:
            segments.append(segment)

        # 最后一段对齐本机拉取时间，前面的段依次贴在下一段之前，
        # 既保留先后顺序，也不会让多段全部挤在同一个本机秒。
        next_start = local
        for seg in reversed(segments):
            _anchor_rec, anchor_clock = seg[-1]
            for rec, clock in seg:
                rec.ts = next_start + (clock - anchor_clock)
            next_start = seg[0][0].ts - timedelta(seconds=1) if seg[0][0].ts else next_start


# ---------------------------------------------------------------------------
# AT 解析
# ---------------------------------------------------------------------------


def split_at_payload(message: str) -> list[str]:
    """把一条 Read 正文拆成多行响应（去掉空行和 OK/ERROR）。"""
    text = normalize_controls(message)
    text = re.sub(r"^Read\[\d+\]:\s?", "", text, count=1)
    out: list[str] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line or line in ("OK", "ERROR"):
            continue
        out.append(line)
    return out


def pair_at(records: Iterable[SyslogRecord], timeout: float = 15.0) -> list[AtExchange]:
    """把 Write/Read 按时间顺序配对。

    规则刻意简单：

    * 收到 Write 时记下待应答命令；
    * 该命令之后的第一条 Read 视为应答，超过 ``timeout`` 秒则当作超时；
    * 没有待应答命令的 Read 视为设备主动上报（URC）。

    日志里存在交叉上报，严格按协议配对反而容易错；这个策略对现场足够稳。
    """
    exchanges: list[AtExchange] = []
    pending: Optional[tuple[str, Optional[datetime], str]] = None

    for rec in records:
        if rec.direction == "W" and rec.at_cmd:
            pending = (rec.at_cmd, rec.ts or rec.local_ts, rec.host)
            continue
        if rec.direction != "R":
            continue
        read_ts = rec.ts or rec.local_ts
        body = split_at_payload(rec.message)
        text = "\n".join(body)
        status = ""
        raw = normalize_controls(rec.message)
        if re.search(r"(^|\n)\s*OK\s*($|\n)", raw):
            status = "OK"
        elif re.search(r"(^|\n)\s*ERROR\s*($|\n)", raw):
            status = "ERROR"
        elif "+CME ERROR" in raw:
            status = "ERROR"

        if pending is None:
            exchanges.append(
                AtExchange(
                    ts=read_ts,
                    command=rec.at_cmd or "URC",
                    response=text,
                    status=status or "URC",
                    unsolicited=True,
                    host=rec.host,
                )
            )
            continue

        cmd, started, host = pending
        if started is not None and read_ts is not None:
            duration = int((read_ts - started).total_seconds() * 1000)
            if (read_ts - started).total_seconds() > timeout:
                exchanges.append(
                    AtExchange(ts=started, command=cmd, status="TIMEOUT", host=host)
                )
                pending = None
                # 当前 Read 可能是下一条命令的主动上报
                exchanges.append(
                    AtExchange(
                        ts=read_ts,
                        command=rec.at_cmd or "URC",
                        response=text,
                        status=status or "URC",
                        unsolicited=True,
                        host=rec.host,
                    )
                )
                continue
        else:
            duration = None

        exchanges.append(
            AtExchange(
                ts=started or read_ts,
                command=cmd,
                response=text,
                status=status,
                duration_ms=duration,
                host=host,
            )
        )
        pending = None

    if pending is not None:
        cmd, started, host = pending
        exchanges.append(
            AtExchange(ts=started, command=cmd, status="TIMEOUT", host=host)
        )
    return exchanges


# ---------------------------------------------------------------------------
# 指标提取
# ---------------------------------------------------------------------------


def _ints(text: str) -> list[Optional[int]]:
    out: list[Optional[int]] = []
    for part in text.split(","):
        part = part.strip()
        try:
            out.append(int(part))
        except ValueError:
            out.append(None)
    return out


def _emit(
    out: list[MetricSample],
    rec: SyslogRecord,
    kind: str,
    value: Optional[float],
    unit: str = "",
    raw: str = "",
    **extra: Any,
) -> None:
    if value is None:
        return
    out.append(
        MetricSample(
            ts=rec.ts or rec.local_ts,
            host=rec.host,
            kind=kind,
            value=float(value),
            unit=unit,
            source=rec.source,
            raw=raw,
            extra=extra,
        )
    )


def extract_metrics(rec: SyslogRecord) -> list[MetricSample]:
    """从一条日志中提取所有可绘图的数值指标。"""
    text = normalize_controls(rec.message)
    out: list[MetricSample] = []

    # ---- 服务小区：NR 的最后三个是 RSRP/RSRQ/SINR，LTE 最后一个是 RSSI ----
    for m in re.finditer(r"\^MONSC:\s*([^\n]+)", text):
        raw = m.group(1).strip()
        parts = [p.strip().strip('"') for p in raw.split(",")]
        if len(parts) < 4:
            continue
        rat = parts[0].upper()
        nums: list[float] = []
        for p in parts[1:]:
            try:
                nums.append(float(int(p)))
            except ValueError:
                try:
                    # MONSC 中间的 TAC/ECI 可能是十六进制，保留数值但不参与末三位
                    nums.append(float(int(p, 16)))
                except ValueError:
                    nums.append(float("nan"))
        tail = [x for x in nums[-3:] if x == x]
        if len(tail) < 3:
            continue
        _emit(out, rec, "rsrp", tail[0], "dBm", raw, rat=rat, source_cmd="MONSC")
        _emit(out, rec, "rsrq", tail[1], "dB", raw, rat=rat, source_cmd="MONSC")
        if rat == "NR":
            _emit(out, rec, "sinr", tail[2], "dB", raw, rat=rat, source_cmd="MONSC")
        else:
            _emit(out, rec, "rssi", tail[2], "dBm", raw, rat=rat, source_cmd="MONSC")

    # ---- CERSSI：服务小区信号；NR 的末三位与 MONSC 对应 ----
    for m in re.finditer(r"\^CERSSI:\s*([^\n]+)", text):
        raw = m.group(1).strip()
        nums = _ints(raw)
        vals = [x for x in nums if x is not None]
        if len(vals) >= 21:
            tail = vals[-3:]
            if tail[0] < -30 and -30 <= tail[1] <= 0 and -20 <= tail[2] <= 40:
                _emit(out, rec, "rsrp", tail[0], "dBm", raw, source_cmd="CERSSI")
                _emit(out, rec, "rsrq", tail[1], "dB", raw, source_cmd="CERSSI")
                _emit(out, rec, "sinr", tail[2], "dB", raw, source_cmd="CERSSI")
            # LTE：第 4/5 个字段是主小区的 RSRP/RSRQ
            if len(vals) >= 6 and vals[3] < -30 and -30 <= vals[4] <= 0:
                _emit(out, rec, "rsrp", vals[3], "dBm", raw, source_cmd="CERSSI", cell=0)
                _emit(out, rec, "rsrq", vals[4], "dB", raw, source_cmd="CERSSI", cell=0)

    # ---- ANLEVEL：0,99,<rssi>,<level>,<rsrp_abs>,<rsrq_abs> ----
    for m in re.finditer(r"\^ANLEVEL:\s*([^\n]+)", text):
        raw = m.group(1).strip()
        nums = _ints(raw)
        vals = [x for x in nums if x is not None]
        if (
            len(vals) >= 6
            and 1 <= vals[4] <= 160
            and 0 <= vals[5] <= 30
        ):
            _emit(out, rec, "rsrp", -vals[4], "dBm", raw, source_cmd="ANLEVEL", cell=0)
            _emit(out, rec, "rsrq", -vals[5], "dB", raw, source_cmd="ANLEVEL", cell=0)

    # ---- HCSQ：LTE 的 RSRP 可换算，NR 的原始索引只保留在 AT 面板 ----
    for m in re.finditer(r'\^HCSQ:\s*"([A-Z]+)",([^\n]+)', text):
        rat, raw = m.group(1).upper(), m.group(2).strip()
        nums = [x for x in _ints(raw) if x is not None]
        if rat == "LTE" and len(nums) >= 2 and 1 <= nums[1] <= 97:
            _emit(out, rec, "rsrp", -140 + nums[1], "dBm", raw, source_cmd="HCSQ")
        if rat == "LTE" and len(nums) >= 4 and 0 <= nums[3] <= 34:
            _emit(out, rec, "rsrq", -20 + nums[3] * 0.5, "dB", raw, source_cmd="HCSQ")

    # ---- RSSI 索引 ----
    for m in re.finditer(r"\^RSSI:\s*(-?\d+)", text):
        _emit(out, rec, "rssi_index", int(m.group(1)), "", m.group(0), source_cmd="RSSI")

    # ---- 芯片温度：12 个传感器，单位 0.1℃ ----
    for m in re.finditer(r"\^CHIPTEMP:\s*([^\n]+)", text):
        raw = m.group(1).strip()
        nums = [x for x in _ints(raw) if x is not None]
        if nums:
            _emit(out, rec, "chip_temp_max", max(nums) / 10.0, "℃", raw, source_cmd="CHIPTEMP")
            _emit(out, rec, "chip_temp_avg", sum(nums) / len(nums) / 10.0, "℃", raw, source_cmd="CHIPTEMP")

    # ---- WAN 累计计数器（字节）；速率由 compute_rates 统一处理 ----
    if "cpe_sys_status" in text or "wan rx:" in text:
        m = re.search(
            r"cpuusage:\s*([\d.]+)%.*?memusage:\s*([\d.]+)%.*?"
            r"memfree:\s*(\d+)\s*kB.*?wan rx:\s*(\d+),\s*tx:\s*(\d+)",
            text,
        )
        if m:
            _emit(out, rec, "cpu_pct", float(m.group(1)), "%", m.group(0))
            _emit(out, rec, "mem_pct", float(m.group(2)), "%", m.group(0))
            _emit(out, rec, "mem_free_kb", float(m.group(3)), "kB", m.group(0))
            _emit(out, rec, "wan_rx_bytes", float(m.group(4)), "B", m.group(0))
            _emit(out, rec, "wan_tx_bytes", float(m.group(5)), "B", m.group(0))

    # ---- 注网状态 ----
    for m in re.finditer(r"\+C(?:5G|E)REG:\s*(\d+),(\d+)", text):
        _emit(out, rec, "reg_stat", int(m.group(2)), "", m.group(0), source_cmd="CEREG")

    # ---- PDP / 最大速率 ----
    for m in re.finditer(r"\^NDISSTATQRY:\s*(\d+),(\d+)", text):
        _emit(out, rec, "wan_stat", int(m.group(1)), "", m.group(0), source_cmd="NDISSTATQRY")
        _emit(out, rec, "wan_active", int(m.group(2)), "", m.group(0), source_cmd="NDISSTATQRY")
    for m in re.finditer(r"\^DSAMBR:\s*(\d+),(\d+),(\d+)", text):
        _emit(out, rec, "ul_kbps", float(m.group(2)), "kbps", m.group(0), source_cmd="DSAMBR")
        _emit(out, rec, "dl_kbps", float(m.group(3)), "kbps", m.group(0), source_cmd="DSAMBR")

    return out


# ---------------------------------------------------------------------------
# 速率估算
# ---------------------------------------------------------------------------

_WRAP32 = 2**32


def _counter_delta(prev: float, cur: float) -> Optional[float]:
    """计算 32 位累计计数器的增量；无法判断回绕/复位时返回 None。"""
    delta = cur - prev
    if delta >= 0:
        return delta
    # 典型回绕：上一分钟接近 4.29e9，下一分钟回到小值
    if prev > 3.4e9 and cur < 2.2e9:
        return delta + _WRAP32
    # 其余视为接口重建/计数器复位，不产生速率
    return None


def compute_rates(
    samples: Iterable[MetricSample],
    min_gap: float = 20.0,
    max_gap: float = 180.0,
) -> list[MetricSample]:
    """把 ``wan_rx_bytes`` / ``wan_tx_bytes`` 转成 Mbps。

    日志里这两个值是 **32 位累计字节数**，设备重连会归零，流量大时会回绕。
    这里做了回绕识别和复位丢弃；仍然只是 60 秒粒度的估算，不能当精确测速。
    """
    by_key: dict[tuple[str, datetime], dict[str, MetricSample]] = {}
    for s in samples:
        if s.kind not in ("wan_rx_bytes", "wan_tx_bytes") or s.ts is None:
            continue
        by_key.setdefault((s.host, s.ts), {})[s.kind] = s

    ordered = sorted(by_key.items(), key=lambda kv: (kv[0][1], kv[0][0]))
    out: list[MetricSample] = []
    prev_key: Optional[tuple[str, datetime]] = None
    prev_rx: Optional[float] = None
    prev_tx: Optional[float] = None

    for key, item in ordered:
        _host, ts = key
        rx = item.get("wan_rx_bytes")
        tx = item.get("wan_tx_bytes")
        if rx is None or tx is None:
            continue
        if prev_key is not None and prev_key[0] == key[0]:
            gap = (ts - prev_key[1]).total_seconds()
            if min_gap <= gap <= max_gap and prev_rx is not None and prev_tx is not None:
                drx = _counter_delta(prev_rx, rx.value)
                dtx = _counter_delta(prev_tx, tx.value)
                if drx is not None:
                    out.append(
                        MetricSample(
                            ts=ts,
                            host=rx.host,
                            kind="wan_rx_mbps",
                            value=drx * 8 / gap / 1e6,
                            unit="Mbps",
                            source=rx.source,
                            raw=rx.raw,
                            extra={"gap_s": gap, "estimated": True},
                        )
                    )
                if dtx is not None:
                    out.append(
                        MetricSample(
                            ts=ts,
                            host=tx.host,
                            kind="wan_tx_mbps",
                            value=dtx * 8 / gap / 1e6,
                            unit="Mbps",
                            source=tx.source,
                            raw=tx.raw,
                            extra={"gap_s": gap, "estimated": True},
                        )
                    )
        prev_key, prev_rx, prev_tx = key, rx.value, tx.value
    return out


# ---------------------------------------------------------------------------
# 图表指标筛选
# ---------------------------------------------------------------------------

_CHART_PRIORITY: dict[str, tuple[str, ...]] = {
    "rsrp": ("MONSC", "CERSSI", "ANLEVEL", "HCSQ"),
    "rsrq": ("MONSC", "CERSSI", "ANLEVEL", "HCSQ"),
    "sinr": ("MONSC", "CERSSI"),
}


def select_chart_metrics(
    metrics: Iterable[MetricSample],
    bucket_s: int = 5,
) -> list[MetricSample]:
    """同一指标有多个来源时只保留最可靠的一条，避免曲线互相打架。

    RSRP/RSRQ/SINR 会同时出现在 MONSC、CERSSI、ANLEVEL、HCSQ 里；
    NR 以 MONSC 为准，LTE 以 MONSC/CERSSI 为准。其他指标（温度、CPU、
    速率等）原样保留。
    """
    best: dict[tuple[str, str, datetime], tuple[int, MetricSample]] = {}
    keep: list[MetricSample] = []

    for m in metrics:
        order = _CHART_PRIORITY.get(m.kind)
        if order is None or m.ts is None:
            keep.append(m)
            continue
        cmd = (m.extra or {}).get("source_cmd", "")
        rank = order.index(cmd) if cmd in order else len(order) + 1
        bucket = m.ts.replace(second=(m.ts.second // bucket_s) * bucket_s, microsecond=0)
        key = (m.host, m.kind, bucket)
        old = best.get(key)
        if old is None or rank < old[0]:
            best[key] = (rank, m)

    result = keep + [item[1] for item in best.values()]
    result.sort(key=lambda x: (x.ts or datetime.max, x.kind))
    return result


# ---------------------------------------------------------------------------
# 去重 / 合并
# ---------------------------------------------------------------------------


def normalize_message(text: str) -> str:
    """压掉空白和控制符差异，用于判断两条日志是否同一条。"""
    return re.sub(r"\s+", " ", normalize_controls(text)).strip()


def dedup_key(rec: SyslogRecord) -> tuple[str, str, str, str]:
    """生成跨实时/补漏的去重键。

    设备时间去掉年份：实时流没有年份，补漏流有 1970 或空年份，
    但同一条日志的月日时分秒是一致的。
    """
    dev = re.sub(r"\s+\d{4}$", "", rec.device_ts.strip())
    local = rec.local_ts.isoformat(sep=" ") if rec.local_ts else ""
    message = normalize_message(rec.message)
    # Read 的 OK/ERROR 是帧尾，不算内容；实时流和补漏流可能一个有、一个没有
    message = re.sub(r"(?:\s*(?:OK|ERROR))+\s*$", "", message)
    return (rec.host, dev or local, rec.proc, message[:400])


_SOURCE_PRIORITY = {"live": 0, "legacy": 0, "backfill": 1, "raw": 2, "monitor": 3}


def merge_records(records: Iterable[SyslogRecord]) -> list[SyslogRecord]:
    """去重并按事件时间排序。

    同一事件在实时流和补漏流都出现时，保留实时流（本机时间更准）。
    """
    best: dict[tuple[str, str, str, str], SyslogRecord] = {}
    for rec in records:
        key = dedup_key(rec)
        old = best.get(key)
        if old is None:
            best[key] = rec
            continue
        if _SOURCE_PRIORITY.get(rec.source, 9) < _SOURCE_PRIORITY.get(old.source, 9):
            best[key] = rec

    def sort_key(rec: SyslogRecord) -> tuple[datetime, int]:
        return (rec.ts or rec.local_ts or datetime.max, rec.seq)

    return sorted(best.values(), key=sort_key)


__all__ = [
    "LEVELS",
    "LEVEL_RANK",
    "AtExchange",
    "MetricSample",
    "SyslogRecord",
    "assign_backfill_times",
    "apply_at_fields",
    "compute_rates",
    "decode_line",
    "dedup_key",
    "detect_format",
    "extract_metrics",
    "merge_records",
    "mask_sensitive",
    "normalize_controls",
    "normalize_level",
    "pair_at",
    "parse_device_clock",
    "parse_line",
    "parse_lines",
    "select_chart_metrics",
    "split_at_payload",
]
