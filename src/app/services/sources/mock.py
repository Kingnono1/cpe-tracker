"""模拟数据源。

用途：
1. 无 CPE 设备、无外网时完整跑通采集->存储->推送->渲染全链路（需求③）。
2. 开发调试与功能演示。
3. auto 模式下真实设备探测失败时的兜底，保证界面永远有数据。

支持两种模式：
- 合成轨迹：以起点为中心生成一条带转向的行进路线，信号随机游走并周期性进入弱覆盖。
- CSV 回放：读取历史 CSV 按节奏逐点回放，用于复盘。
"""

from __future__ import annotations

import csv
import math
import random
from datetime import datetime
from pathlib import Path

from app.config import CRS
from app.models.track import TrackPoint
from app.services.sources.base import DataSource
from app.utils.logging import logger


class MockSource(DataSource):
    """合成/回放数据源。"""

    name = "mock"

    def __init__(
        self,
        *,
        start_lon: float = 118.8183000,
        start_lat: float = 31.8746000,
        replay_csv: Path | None = None,
        loop_replay: bool = True,
        seed: int | None = None,
    ) -> None:
        """初始化模拟源。

        Args:
            start_lon: 合成轨迹起点经度（默认南京，与现场采集数据一致）
            start_lat: 合成轨迹起点纬度
            replay_csv: 指定则进入 CSV 回放模式
            loop_replay: 回放到末尾后是否循环
            seed: 随机种子，便于复现
        """
        self._rng = random.Random(seed)
        self._lon = start_lon
        self._lat = start_lat
        self._heading = self._rng.uniform(0, 2 * math.pi)
        self._rsrp = -85.0
        self._sinr = 18.0
        self._pci = self._rng.choice([129, 246, 371, 88])
        self._freq = "727968"
        self._tick = 0

        self._replay: list[TrackPoint] = []
        self._replay_idx = 0
        self._loop_replay = loop_replay
        if replay_csv is not None:
            self._load_replay(replay_csv)

    @property
    def device_sn(self) -> str:
        """模拟设备序列号。"""
        return "MOCK0000000001"

    def _load_replay(self, path: Path) -> None:
        """载入 CSV 回放数据。

        Args:
            path: CSV 文件路径。文件不存在或格式错误时自动退回合成模式。
        """
        if not path.exists():
            logger.warning(f"回放文件不存在，改用合成轨迹: {path}")
            return
        try:
            with path.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    try:
                        self._replay.append(
                            TrackPoint(
                                timestamp=datetime.fromisoformat(row["timestamp"]),
                                longitude=float(row["longitude"]),
                                latitude=float(row["latitude"]),
                                altitude=row.get("altitude"),
                                pci=row.get("pci"),
                                freq=row.get("freq"),
                                rsrp=row.get("rsrp"),
                                sinr=row.get("sinr"),
                                device_sn="REPLAY",
                            )
                        )
                    except Exception:  # noqa: BLE001 - 跳过脏行
                        continue
            logger.info(f"回放数据载入 {len(self._replay)} 点: {path.name}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"回放文件解析失败，改用合成轨迹: {e}")
            self._replay = []

    async def probe(self) -> bool:
        """模拟源永远可用。

        Returns:
            恒为 True。
        """
        return True

    async def open(self) -> None:
        """无需建连。"""
        mode = "CSV 回放" if self._replay else "合成轨迹"
        logger.info(f"模拟数据源已启动（{mode}）")

    async def close(self) -> None:
        """无资源需释放。"""

    def _step_synthetic(self) -> TrackPoint:
        """推进一步合成轨迹。

        Returns:
            新的采样点。
        """
        self._tick += 1

        # 航向做小幅随机游走，形成自然的弯道而非直线
        self._heading += self._rng.gauss(0, 0.12)
        # 每步约 8~18 米，接近城区车速
        step_m = self._rng.uniform(8, 18)
        d_lat = step_m * math.cos(self._heading) / 111_320
        d_lon = (
            step_m
            * math.sin(self._heading)
            / (111_320 * max(0.2, math.cos(math.radians(self._lat))))
        )
        self._lat += d_lat
        self._lon += d_lon

        # 信号随机游走 + 周期性弱覆盖区（每 40 步进入一段，用于验证告警链路）
        in_weak_zone = (self._tick % 40) in range(28, 36)
        target_rsrp = -116.0 if in_weak_zone else -85.0
        self._rsrp += (target_rsrp - self._rsrp) * 0.25 + self._rng.gauss(0, 1.5)
        self._rsrp = max(-125.0, min(-55.0, self._rsrp))

        target_sinr = -6.0 if in_weak_zone else 18.0
        self._sinr += (target_sinr - self._sinr) * 0.25 + self._rng.gauss(0, 1.0)
        self._sinr = max(-10.0, min(30.0, self._sinr))

        # 偶发切换小区
        if self._rng.random() < 0.03:
            self._pci = self._rng.choice([129, 246, 371, 88, 512])

        return TrackPoint(
            timestamp=datetime.now(),
            longitude=self._lon,
            latitude=self._lat,
            altitude=round(self._rng.uniform(100, 150), 1),
            pci=self._pci,
            freq=self._freq,
            rsrp=round(self._rsrp),
            sinr=round(self._sinr),
            rsrq=round(max(-20.0, min(-3.0, -10.0 + (self._sinr - 18.0) * 0.25))),
            rssi=round(self._rsrp + 25.0),
            device_sn=self.device_sn,
            device_type="MOCK",
            crs=CRS.WGS84,
        )

    async def read(self) -> TrackPoint | None:
        """产生一个采样点。

        Returns:
            采样点；回放模式播完且不循环时返回 None。
        """
        if self._replay:
            if self._replay_idx >= len(self._replay):
                if not self._loop_replay:
                    return None
                self._replay_idx = 0
            p = self._replay[self._replay_idx]
            self._replay_idx += 1
            # 回放时用当前时间，前端时间轴才连续
            return p.model_copy(update={"timestamp": datetime.now()})

        return self._step_synthetic()
