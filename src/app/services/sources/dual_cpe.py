"""双 CPE 数据源：主 CPE 提供信号，从 CPE 提供 GPS。

场景：有些 CPE 模块不带 GPS（或 GPS 失效），但现场有另一台带 GPS 的
同型号 CPE。此时主 CPE 负责采集 RSRP/SINR/PCI 等信号指标，从 CPE 负责
提供经纬度坐标，软件按「主优先用自己的 GPS」策略融合：

1. 每轮先读主 CPE 完整数据（信号 + 主 CPE 自己的 GPS）。
2. 若主 CPE 有坐标 → 直接用主 CPE 的点（等价于单 CPE）。
3. 若主 CPE 无坐标 → 读从 CPE 的 GPS，把从 CPE 的最新坐标赋给主 CPE
   的信号点（最近坐标复用，从 CPE 坐标更新慢也能对齐）。

从 CPE 与主 CPE 是同型号设备（BetterLTE），复用主 CPE 的登录路径与接口
路径，只需不同的地址与凭据。
"""

from __future__ import annotations

import asyncio

from app.config import CRS, Settings
from app.models.track import TrackPoint
from app.services.sources.base import DataSource, SourceError
from app.services.sources.cpe import CPESource
from app.utils.logging import logger


class DualCPESource(DataSource):
    """主 CPE（信号）+ 从 CPE（GPS）融合数据源。"""

    name = "dual_cpe"

    def __init__(self, settings: Settings) -> None:
        """初始化。

        Args:
            settings: 全局配置，含主/从 CPE 的地址与凭据。
        """
        self._s = settings
        self._primary = CPESource(settings)
        # 从 CPE：沿用主 CPE 的登录/接口路径，仅换地址与凭据。
        # 密码留空时沿用主 CPE 密码。
        self._secondary = CPESource(
            settings,
            host=settings.cpe2_host,
            username=settings.cpe2_username,
            password_enc=settings.cpe2_password_enc or settings.cpe_password_enc,
        )
        self._secondary_ready = False
        # 最近一次从 CPE 提供的坐标（无则 None）
        self._last_gps: tuple[float, float, float | None] | None = None

    @property
    def device_sn(self) -> str:
        """主 CPE 的序列号作为对外标识。"""
        return self._primary.device_sn

    @property
    def gps_no_fix_streak(self) -> int:
        """主 CPE 的 GPS 未定位次数（对外提示沿用主 CPE 语义）。"""
        return self._primary.gps_no_fix_streak

    async def probe(self) -> bool:
        """探测主 CPE 是否在线。"""
        return await self._primary.probe()

    async def open(self) -> None:
        """建立主/从两个 CPE 的会话。

        主 CPE 登录失败即失败；从 CPE 登录失败仅告警、不阻断（降级为
        「无 GPS 只记信号」）。
        """
        await self._primary.open()
        if not self._s.cpe2_host:
            logger.warning("双 CPE 模式：未配置从 CPE 地址（cpe2_host），仅采集信号")
            self._secondary_ready = False
            return
        try:
            await self._secondary.open()
            self._secondary_ready = True
            logger.info(f"从 CPE 已连接：{self._secondary.device_sn} @ {self._secondary.host}")
        except SourceError as e:
            self._secondary_ready = False
            logger.error(f"从 CPE 连接失败，降级为仅采集信号（无 GPS）：{e}")

    async def read(self) -> TrackPoint | None:
        """采集一个融合点。

        Returns:
            主 CPE 信号点；主 CPE 有 GPS 用主坐标，否则用从 CPE 坐标。
            通信异常时抛 SourceError。

        Raises:
            SourceError: 主 CPE 通信失败。
        """
        # 主 CPE 完整数据（信号 + 主自己的 GPS）
        point = await self._primary.read()

        # 主 CPE 已有坐标，直接用（等价单 CPE），不需要从 CPE
        if point is not None and point.longitude is not None and point.latitude is not None:
            return point

        # 主 CPE 无坐标：尝试从 CPE 补 GPS
        if not self._secondary_ready:
            return point  # 从 CPE 未就绪，保持无坐标（仅信号）

        try:
            sp = await self._secondary.read()
        except SourceError as e:
            logger.warning(f"从 CPE 读取失败，本轮不补坐标：{e}")
            return point

        if sp is not None and sp.longitude is not None and sp.latitude is not None:
            self._last_gps = (sp.longitude, sp.latitude, sp.altitude)

        if point is None:
            return point

        # 用从 CPE 最近坐标补全主 CPE 的信号点
        if self._last_gps is not None:
            lon, lat, alt = self._last_gps
            point = point.model_copy(
                update={"longitude": lon, "latitude": lat, "altitude": alt, "crs": CRS.WGS84}
            )
        return point

    async def close(self) -> None:
        """关闭两个 CPE 会话。可重复调用。"""
        await self._primary.close()
        await self._secondary.close()
        self._secondary_ready = False
        self._last_gps = None
