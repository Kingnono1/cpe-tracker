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
        # 从 CPE 的可观察状态（供状态上报/前端诊断，避免「地图没点」却无任何线索）
        self._secondary_error: str | None = None
        self._secondary_gps_fix_count = 0
        self._secondary_last_lat: float | None = None
        self._secondary_last_lon: float | None = None
        # 融合后仍无坐标的连续次数：双 CPE 下主 CPE 本就不提供 GPS，
        # 「GPS 未定位」应指「主+从都没拿到坐标」，而非主 CPE 单方未定位。
        self._no_fix_streak = 0

    @property
    def device_sn(self) -> str:
        """主 CPE 的序列号作为对外标识。"""
        return self._primary.device_sn

    @property
    def gps_no_fix_streak(self) -> int:
        """融合后仍无坐标的连续次数（对外「等待 GPS 定位」提示据此判断）。

        双 CPE 下主 CPE 天然无 GPS（由从 CPE 提供），若沿用主 CPE 的
        gps_no_fix_streak 会永远 >0，导致前端误报「等待定位」。这里改为
        反映「本轮融合结果是否有坐标」：有坐标清零，无坐标累加。
        """
        return self._no_fix_streak

    @property
    def secondary_status(self) -> dict[str, object]:
        """从 CPE 的可观察状态（供状态上报与前端诊断）。

        Returns:
            含配置、连接、最近坐标、补坐标计数等信息的字典。
        """
        return {
            "configured": bool(self._s.cpe2_host),
            "host": self._s.cpe2_host,
            "ready": self._secondary_ready,
            "error": self._secondary_error,
            "gps_fix_count": self._secondary_gps_fix_count,
            "last_lon": self._secondary_last_lon,
            "last_lat": self._secondary_last_lat,
        }

    async def probe(self) -> bool:
        """探测主 CPE 是否在线。"""
        return await self._primary.probe()

    async def open(self) -> None:
        """建立主/从两个 CPE 的会话。

        主 CPE 登录失败即失败；从 CPE 登录失败仅告警、不阻断（降级为
        「无 GPS 只记信号」）。
        """
        await self._primary.open()
        self._secondary_error = None
        if not self._s.cpe2_host:
            self._secondary_error = "未配置从 CPE 地址（cpe2_host）"
            logger.warning(f"双 CPE 模式：{self._secondary_error}，仅采集信号")
            self._secondary_ready = False
            return
        try:
            await self._secondary.open()
            self._secondary_ready = True
            self._secondary_error = None
            logger.info(f"从 CPE 已连接：{self._secondary.device_sn} @ {self._secondary.host}")
        except SourceError as e:
            self._secondary_ready = False
            self._secondary_error = str(e)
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
            self._no_fix_streak = 0
            return point

        # 主 CPE 无坐标：尝试从 CPE 补 GPS
        if not self._secondary_ready:
            self._no_fix_streak += 1
            return point  # 从 CPE 未就绪，保持无坐标（仅信号）

        try:
            sp = await self._secondary.read()
        except SourceError as e:
            self._secondary_error = str(e)
            logger.warning(f"从 CPE 读取失败，本轮不补坐标：{e}")
            self._no_fix_streak += 1
            return point

        if sp is not None and sp.longitude is not None and sp.latitude is not None:
            self._last_gps = (sp.longitude, sp.latitude, sp.altitude)
            self._secondary_last_lon = sp.longitude
            self._secondary_last_lat = sp.latitude
            self._secondary_gps_fix_count += 1
            self._secondary_error = None

        if point is None:
            return point

        # 用从 CPE 最近坐标补全主 CPE 的信号点
        if self._last_gps is not None:
            lon, lat, alt = self._last_gps
            point = point.model_copy(
                update={"longitude": lon, "latitude": lat, "altitude": alt, "crs": CRS.WGS84}
            )
            self._no_fix_streak = 0
        else:
            self._no_fix_streak += 1
        return point

    async def close(self) -> None:
        """关闭两个 CPE 会话。可重复调用。"""
        await self._primary.close()
        await self._secondary.close()
        self._secondary_ready = False
        self._last_gps = None
        self._secondary_error = None
