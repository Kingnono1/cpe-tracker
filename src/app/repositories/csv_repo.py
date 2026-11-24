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

    @staticmethod
    def parse(content: str) -> list[dict[str, object]]:
        """解析 CSV 文本为 wire 格式点列表（用于前端导入）。

        兼容旧版导出的文件。缺列或脏值的行会被跳过而非整体失败。

        Args:
            content: CSV 全文

        Returns:
            wire 格式字典列表。
        """
        out: list[dict[str, object]] = []
        reader = csv.DictReader(io.StringIO(content))
        for row in reader:
            try:
                lon = float(row["longitude"])
                lat = float(row["latitude"])
            except (KeyError, TypeError, ValueError):
                continue

            def _num(key: str, r: dict[str, str] = row) -> float | None:
                v = (r.get(key) or "").strip()
                try:
                    return float(v)
                except ValueError:
                    return None

            out.append(
                {
                    "t": (row.get("timestamp") or "").strip(),
                    "lon": lon,
                    "lat": lat,
                    "alt": _num("altitude"),
                    "pci": int(p) if (p := _num("pci")) is not None else None,
                    "freq": (row.get("freq") or "").strip() or None,
                    "rsrp": _num("rsrp"),
                    "sinr": _num("sinr"),
                    "rsrq": _num("rsrq"),
                    "rssi": _num("rssi"),
                    "acc": _num("accuracy_m"),
                    "valid": (row.get("valid") or "1").strip() not in ("0", "false", "False"),
                    "gap": (row.get("gap") or "0").strip() in ("1", "true", "True"),
                    "sid": (row.get("session_id") or "imported").strip() or "imported",
                    "sn": "imported",
                    "crs": "wgs84",
                }
            )
        return out
