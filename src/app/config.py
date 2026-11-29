"""应用配置层。

使用 pydantic-settings 做强类型配置，所有配置项均可通过环境变量或 .env 覆盖。
相比旧版基于 configparser 的裸字符串读取，这里的每一项都有类型校验和默认值，
启动即失败（fail-fast）优于运行到一半才崩。
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.paths import app_root, data_root, env_path, resource_path, runtime_mode

try:  # Python 3.11+
    from enum import StrEnum
except ImportError:  # pragma: no cover - Debian 11 的 Python 3.9 构建机
    from enum import Enum

    class StrEnum(str, Enum):
        """Python 3.10 兼容的 StrEnum（只需要行为，不需要 3.11 的 auto 语义）。"""

        def __str__(self) -> str:
            return str(self.value)


def _read_version() -> str:
    """从项目根目录的 VERSION 文件读取版本号。"""
    try:
        return (app_root() / "VERSION").read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


APP_VERSION = _read_version()


class SourceType(StrEnum):
    """采集数据源类型。"""

    CPE = "cpe"
    """对接真实 CPE 设备（HTTP 轮询）。"""

    MOCK = "mock"
    """内置模拟数据源，无设备、无外网即可跑通全链路。"""

    AUTO = "auto"
    """优先尝试真实 CPE，探测失败自动降级到 mock。"""

    DUAL_CPE = "dual_cpe"
    """双 CPE：主 CPE 提供信号，从 CPE 提供 GPS（主优先用自己的 GPS）。"""


class MapMode(StrEnum):
    """地图底图模式。"""

    ONLINE = "online"
    """联网瓦片（高德/OSM 等在线瓦片服务）。"""

    OFFLINE = "offline"
    """本地瓦片包（目录瓦片或 mbtiles）。"""

    GRID = "grid"
    """无底图网格模式：纯矢量经纬网格 + 比例尺，零数据依赖。"""


class CRS(StrEnum):
    """坐标参考系。"""

    WGS84 = "wgs84"
    """GPS 原始坐标。OSM 系瓦片使用。"""

    GCJ02 = "gcj02"
    """国测局加密坐标（火星坐标）。高德/腾讯系瓦片使用。"""


class Settings(BaseSettings):
    """全局配置。

    优先级：环境变量 > .env 文件 > 此处默认值。
    """

    model_config = SettingsConfigDict(
        env_file=env_path(),
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    # ------------------------------------------------------------------
    # 应用
    # ------------------------------------------------------------------
    app_name: str = "CPE 实时路测轨迹追踪系统"
    app_version: str = APP_VERSION
    host: str = Field(default="127.0.0.1", description="Web 服务监听地址")
    port: int = Field(default=8080, ge=1, le=65535, description="Web 服务端口（HTTP+WS 统一）")
    open_browser: bool = Field(
        default=True,
        description="服务就绪后自动打开浏览器；无头/服务器部署可置 false",
    )

    # ------------------------------------------------------------------
    # CPE 设备
    # ------------------------------------------------------------------
    cpe_host: str = Field(default="192.168.8.1", description="CPE 设备 IP")
    cpe_username: str = "admin"
    cpe_password_enc: str = Field(
        default="",
        description=(
            "CPE 登录密码密文（不是明文！设备登录页 JS 加密后的串，"
            "旧版存放于 old_version/config.cfg 的 password_enc）。"
            "留空必定登录失败，须在 .env 配置 CPE_PASSWORD_ENC。"
        ),
    )
    cpe_login_path: str = "/goform/UserLogin"
    cpe_sys_path: str = "/frame/main.asp?method=Run&action=SysStatus"
    cpe_gps_path: str = "/frame/ajax_sys_status.asp?bac=sys_status"
    cpe_lte_path: str = "/frame/ajax_sys_status.asp?bac=lte_status"
    cpe_timeout: float = Field(default=3.0, gt=0, description="数据接口单次请求超时（秒）")
    # 登录要走一次 302 重定向并在设备侧生成会话，比数据接口慢，单独放宽（旧版用 5s）
    cpe_login_timeout: float = Field(default=8.0, gt=0, description="登录请求超时（秒）")
    cpe_probe_timeout: float = Field(default=1.5, gt=0, description="设备存活探测超时（秒）")
    cpe_gps_notice_every: int = Field(
        default=20, ge=1, description="GPS 持续未定位时每多少次采集提示一次，避免刷屏"
    )
    cpe_stale_rounds: int = Field(
        default=10,
        ge=3,
        description=(
            "判定设备数据停滞的连续相同轮数：设备掉线/死机时常缓存最后一次数据，"
            "每轮都返回完全相同的 GPS+LTE，连续 N 轮不变即判定停滞并自动重连"
        ),
    )

    # 从 CPE（双 CPE 模式）：主 CPE 提供信号，从 CPE 提供 GPS。
    # 同型号设备复用主 CPE 的登录路径与接口路径，只需填地址与凭据。
    cpe2_host: str = Field(default="", description="从 CPE 设备 IP（双 CPE 模式，空表示未启用）")
    cpe2_username: str = "admin"
    cpe2_password_enc: str = Field(
        default="",
        description="从 CPE 登录密码密文（双 CPE 模式，留空则沿用主 CPE 的密码）",
    )

    # ------------------------------------------------------------------
    # 采集
    # ------------------------------------------------------------------
    source_type: SourceType = Field(
        default=SourceType.CPE,
        description=(
            "数据源：cpe（默认，真实设备）/ mock（模拟，无需设备）/ auto（先探测设备，失败降级 mock）。"
            "界面上的数据源选择会覆盖这里的默认值。"
        ),
    )
    collect_interval_sec: float = Field(
        default=1.0,
        ge=0.5,
        le=3600,
        description="采集与推送间隔，默认 1 秒（路测基本采样率）",
    )
    collect_enabled_on_start: bool = Field(
        default=False,
        description="启动后是否立即开始采集。默认 False：开机待机，点「开始路测」才采集。",
    )
    retry_backoff_max_sec: float = Field(
        default=30.0, gt=0, description="连续失败时的最大退避间隔"
    )
    history_limit: int = Field(default=2000, ge=1, description="前端首屏加载的历史点数上限")
    buffer_size: int = Field(default=5000, ge=100, description="内存环形缓冲区容量")

    # ------------------------------------------------------------------
    # 存储
    # ------------------------------------------------------------------
    data_dir: Path = Field(default=data_root() / "data")
    db_filename: str = "cell_data.db"
    csv_enabled: bool = Field(
        default=False,
        description="是否同时落 CSV（已改用 SQLite 持久化，CSV 为冗余，默认关闭）",
    )
    store_crs: CRS = Field(
        default=CRS.WGS84,
        description="落库坐标系。建议存 WGS84 原始值，前端按底图需要再转换（无损）",
    )

    # ------------------------------------------------------------------
    # 地图
    # ------------------------------------------------------------------
    map_default_mode: MapMode = Field(
        default=MapMode.OFFLINE,
        description="默认底图模式。离线优先：先本地瓦片，缺瓦片自动降级网格（需求③④）",
    )
    # 地图初始默认定位（WGS84）。仅在没有轨迹数据时作为视图中心生效：
    # 一旦有实时点（默认 followLatest）或历史回放，视图会立即跳到真实位置，故此值只是加载占位。
    map_default_center_lat: float = Field(
        default=31.8746, ge=-90.0, le=90.0,
        description="地图初始默认定位纬度（WGS84）。仅无数据时作为视图中心；有实时轨迹后自动跟随",
    )
    map_default_center_lon: float = Field(
        default=118.8183, ge=-180.0, le=180.0,
        description="地图初始默认定位经度（WGS84）",
    )
    tiles_dir: Path = Field(default=data_root() / "tiles", description="本地瓦片根目录")
    mbtiles_path: Path | None = Field(default=None, description="mbtiles 文件路径（可选）")
    tile_cache_enabled: bool = Field(
        default=True, description="在线瓦片是否落盘缓存，供后续离线复用"
    )
    tile_cache_dir: Path = Field(default=data_root() / "tiles" / "_cache")
    online_probe_url: str = Field(
        # 必须与 ONLINE_SOURCES 中高德矢量源用同一套参数。
        # 踩坑记录：曾用 style=7 且缺 lang/size/scale，高德直接返回 404 HTML 错误页，
        # 导致「明明联网却被判离线」。探测地址务必是真实可取到瓦片的 URL。
        default=(
            "https://webrd01.is.autonavi.com/appmaptile"
            "?lang=zh_cn&size=1&scale=1&style=8&x=0&y=0&z=1"
        ),
        description="外网连通性探测地址（首选）",
    )
    online_probe_fallback_urls: list[str] = Field(
        default=[
            "https://webst01.is.autonavi.com/appmaptile?style=6&x=0&y=0&z=1",
            "https://tile.openstreetmap.org/1/0/0.png",
        ],
        description="备用探测地址。首选失败才依次尝试，任一成功即判定在线，避免单点误判",
    )
    online_probe_timeout: float = Field(
        default=3.0, gt=0, description="单个探测地址的超时（秒）。国内首次 TLS 握手可能偏慢"
    )
    online_probe_interval_sec: float = Field(
        default=30.0, gt=0, description="外网状态复检间隔，避免频繁探测拖慢离线场景"
    )
    online_probe_require_image: bool = Field(
        default=True,
        description=(
            "是否要求响应 Content-Type 为图片才算在线。"
            "可拦截「运营商/门户劫持返回 200 HTML 登录页」的假在线"
        ),
    )

    # ------------------------------------------------------------------
    # 信号门限（前端着色与告警共用，集中配置避免前后端各写一套）
    # ------------------------------------------------------------------
    rsrp_thresholds: list[float] = Field(default=[-80, -90, -100, -110])
    sinr_thresholds: list[float] = Field(default=[20, 10, 0, -5])
    weak_rsrp_alarm: float = Field(default=-110, description="弱覆盖告警门限 dBm")
    pass_rsrp_min: float = Field(default=-90.0, description="通过/不通过模式的 RSRP 最低门限 dBm")
    pass_sinr_min: float = Field(default=20.0, description="通过/不通过模式的 SINR 最低门限 dB")

    # ------------------------------------------------------------------
    # GPS 清洗
    # ------------------------------------------------------------------
    gps_max_speed_kmh: float = Field(
        default=200.0, gt=0, description="GPS 合理性检查用的最大速度，超过则视为跳点"
    )
    gps_jump_margin_m: float = Field(
        default=30.0, ge=0, description="GPS 跳点判定的距离余量（米）"
    )
    gps_max_gap_sec: float = Field(
        default=10.0, gt=0, description="相邻点时间超过该值则断开轨迹，不连线"
    )

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    log_level: Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR"] = "INFO"
    log_dir: Path = Field(default=data_root() / "logs")
    log_rotation: str = "10 MB"
    log_retention: str = "7 days"

    # ------------------------------------------------------------------
    # 校验与派生
    # ------------------------------------------------------------------
    @field_validator("rsrp_thresholds", "sinr_thresholds")
    @classmethod
    def _check_descending(cls, v: list[float]) -> list[float]:
        """门限必须严格降序，否则着色分档会错乱。"""
        if len(v) != 4:
            raise ValueError("门限必须为 4 个值（对应 5 个色档）")
        if any(v[i] <= v[i + 1] for i in range(len(v) - 1)):
            raise ValueError(f"门限必须严格降序：{v}")
        return v

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cpe_base_url(self) -> str:
        """CPE 设备根 URL。"""
        return f"http://{self.cpe_host}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cpe_referer(self) -> str:
        """登录请求所需的 Referer，缺失会被设备拒绝。"""
        return f"{self.cpe_base_url}{self.cpe_sys_path}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def db_path(self) -> Path:
        """SQLite 数据库完整路径。"""
        return self.data_dir / self.db_filename

    @computed_field  # type: ignore[prop-decorator]
    @property
    def web_dir(self) -> Path:
        """前端静态资源目录。"""
        return resource_path("web")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def runtime_mode(self) -> str:
        """当前运行模式：dev/source/portable/packaged。"""
        return runtime_mode()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def data_dir_display(self) -> str:
        """给界面显示用的数据目录绝对路径。"""
        return str(self.data_dir.expanduser().resolve())

    def ensure_dirs(self) -> None:
        """创建运行期所需目录。应在应用启动时调用一次。"""
        for d in (self.data_dir, self.log_dir, self.tiles_dir, self.tile_cache_dir):
            d.mkdir(parents=True, exist_ok=True)


# GPS 字符串解析正则。设备返回形如：`W 55.2479,N 5.1242, -18.2m`
GPS_PATTERN = re.compile(
    r"(?P<lon_dir>[EW])\s*(?P<lon>[-\d.]+),\s*"
    r"(?P<lat_dir>[NS])\s*(?P<lat>[-\d.]+),\s*"
    r"(?P<alt>[-\d.]+)\s*m"
)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取全局配置单例。

    Returns:
        已校验的 Settings 实例。lru_cache 保证进程内只解析一次 .env。
    """
    return Settings()


settings = get_settings()
