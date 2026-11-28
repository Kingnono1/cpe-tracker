"""CSV 文件仓储。

保持与旧版一致的列顺序和文件命名（cell_data_{sn}_{时间}.csv），
历史数据可直接被新版导入，反之亦然。
"""

from __future__ import annotations

import asyncio
import csv
import io
from datetime import datetime
from pathlib import Path

from app.models.track import CSV_HEADER, TrackPoint
from app.utils.logging import logger


class CSVRepository:
    """按会话切分的 CSV 追加写入器。"""

    def __init__(
        self,
        output_dir: Path,
        device_sn: str = "unknown_sn",
        session_id: str = "",
    ) -> None:
        """创建一个新的会话 CSV 文件。

        Args:
            output_dir: 输出目录
            device_sn: 设备序列号，用于文件命名
            session_id: 路测会话 ID，用于文件命名
        """
        output_dir.mkdir(parents=True, exist_ok=True)
        stamp = session_id or datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = output_dir / f"cell_data_{device_sn}_{stamp}.csv"
        # Python 3.9 的 asyncio.Lock() 在构造时就要求有事件循环；本类在测试或
        # 同步初始化路径里可能先于事件循环创建，因此延迟到第一次写入再建锁。
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

        # 同一 session 可能因断线重连/暂停恢复被多次打开；已有文件时追加，
        # 绝不能再用 "w" 覆盖，否则前面采到的点会丢。
        existed = self.path.exists()
        with self.path.open("a" if existed else "w", newline="", encoding="utf-8") as f:
            if not existed:
                csv.writer(f).writerow(CSV_HEADER)
        logger.info(f"CSV 会话文件: {self.path.name}")

    def _append_sync(self, points: list[TrackPoint]) -> None:
        """同步追加写入。"""
        with self.path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for p in points:
                w.writerow(p.to_csv_row())

    async def append_many(self, points: list[TrackPoint]) -> int:
        """批量追加轨迹点。

        Args:
            points: 待写入的点列表

        Returns:
            写入条数；失败返回 0（不抛出，存储故障不应中断采集）。
        """
        if not points:
            return 0
        try:
            loop = asyncio.get_running_loop()
            if self._lock is None or self._lock_loop is not loop:
                self._lock = asyncio.Lock()
                self._lock_loop = loop
            async with self._lock:
                await asyncio.to_thread(self._append_sync, points)
            return len(points)
        except Exception as e:  # noqa: BLE001
            logger.error(f"CSV 写入失败: {e}")
            return 0

    # 列名别名表：把各种常见 CSV 列名归一化到标准字段名。
    # 覆盖本软件导出的标准列名、其他路测/网优软件导出的 lon/lat、
    # 中文「经度/纬度」、大小写差异等。键为归一化后的小写别名。
    _COLUMN_ALIASES: dict[str, str] = {
        # 经纬度（必填，缺失则整行跳过）
        "longitude": "longitude",
        "lon": "longitude",
        "lng": "longitude",
        "经度": "longitude",
        "long": "longitude",
        "latitude": "latitude",
        "lat": "latitude",
        "纬度": "latitude",
        # 时间
        "timestamp": "timestamp",
        "time": "timestamp",
        "时间": "timestamp",
        "时间戳": "timestamp",
        "datetime": "timestamp",
        "date": "timestamp",
        # 高度
        "altitude": "altitude",
        "alt": "altitude",
        "高度": "altitude",
        "海拔": "altitude",
        # 小区参数
        "pci": "pci",
        "cellid": "pci",
        "cell_id": "pci",
        "小区id": "pci",
        "freq": "freq",
        "frequency": "freq",
        "频点": "freq",
        "频率": "freq",
        "earfcn": "freq",
        # 信号指标
        "rsrp": "rsrp",
        "sinr": "sinr",
        "rsrq": "rsrq",
        "rssi": "rssi",
        # 精度
        "accuracy_m": "accuracy_m",
        "accuracy": "accuracy_m",
        "精度": "accuracy_m",
        # 会话/标记
        "session_id": "session_id",
        "sessionid": "session_id",
        "会话id": "session_id",
        "valid": "valid",
        "gap": "gap",
        # 设备/坐标系（导出->导入完整还原地图显示）
        "device_sn": "device_sn",
        "sn": "device_sn",
        "设备sn": "device_sn",
        "设备序列号": "device_sn",
        "crs": "crs",
        "坐标系": "crs",
    }

    @staticmethod
    def _normalize_columns(row: dict[str, str | None]) -> dict[str, str | None]:
        """把一行的列名归一化到标准字段名（大小写不敏感 + 别名映射）。

        优先用原始列名（保留旧版兼容），找不到再用归一化别名匹配。
        """
        # 先按标准字段名直接命中（DictReader 的字段名是原始表头）
        normalized: dict[str, str | None] = {}
        alias_lookup: dict[str, str | None] = {}
        for key, value in row.items():
            if key is None:
                continue
            nk = key.strip().lower()
            alias_lookup[nk] = value
            # 原始列名直接保留，便于标准列名的精确匹配
            normalized[key] = value

        # 对每个标准字段，优先原始列名，再走别名归一化
        result: dict[str, str | None] = {}
        for field in (
            "longitude", "latitude", "timestamp", "altitude", "pci", "freq",
            "rsrp", "sinr", "rsrq", "rssi", "accuracy_m", "session_id",
            "valid", "gap", "device_sn", "crs",
        ):
            if field in normalized:
                result[field] = normalized[field]
            else:
                # 查找别名：遍历别名表，看该字段的哪些别名出现在表头里
                for alias, target in CSVRepository._COLUMN_ALIASES.items():
                    if target == field and alias in alias_lookup:
                        result[field] = alias_lookup[alias]
                        break
        return result

    @staticmethod
    def parse(content: str) -> list[dict[str, object]]:
        """解析 CSV 文本为 wire 格式点列表（用于前端导入）。

        兼容旧版导出的文件，同时支持常见列名变体（lon/lat、经度/纬度、
        大小写差异等）。缺列或脏值的行会被跳过而非整体失败。

        Args:
            content: CSV 全文

        Returns:
            wire 格式字典列表。
        """
        out: list[dict[str, object]] = []
        reader = csv.DictReader(io.StringIO(content))
        for row in reader:
            r = CSVRepository._normalize_columns(row)
            try:
                lon = float(r["longitude"])
                lat = float(r["latitude"])
            except (KeyError, TypeError, ValueError):
                continue

            def _num(key: str, m: dict[str, str | None] = r) -> float | None:
                v = (m.get(key) or "").strip()
                try:
                    return float(v)
                except ValueError:
                    return None

            out.append(
                {
                    "t": (r.get("timestamp") or "").strip(),
                    "lon": lon,
                    "lat": lat,
                    "alt": _num("altitude"),
                    "pci": int(p) if (p := _num("pci")) is not None else None,
                    "freq": (r.get("freq") or "").strip() or None,
                    "rsrp": _num("rsrp"),
                    "sinr": _num("sinr"),
                    "rsrq": _num("rsrq"),
                    "rssi": _num("rssi"),
                    "acc": _num("accuracy_m"),
                    "valid": (r.get("valid") or "1").strip() not in ("0", "false", "False"),
                    "gap": (r.get("gap") or "0").strip() in ("1", "true", "True"),
                    "sid": (r.get("session_id") or "imported").strip() or "imported",
                    # 设备/坐标系：优先读 CSV 里的值，缺失时回退默认（向后兼容旧导出文件）
                    "sn": (r.get("device_sn") or "").strip() or "imported",
                    "crs": (r.get("crs") or "").strip() or "wgs84",
                }
            )
        return out
