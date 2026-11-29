"""API 请求/响应模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.config import MapMode, SourceType


class OkResponse(BaseModel):
    """通用成功响应。"""

    ok: bool = True
    message: str = ""


class IntervalRequest(BaseModel):
    """设置采集间隔。"""

    seconds: float = Field(ge=0.5, le=3600, description="采集间隔（秒）")


class PauseRequest(BaseModel):
    """暂停/恢复采集。"""

    paused: bool = Field(description="True 暂停，False 恢复")


class SourceRequest(BaseModel):
    """切换数据源。"""

    source: SourceType


class CollectorStatus(BaseModel):
    """采集器运行状态。"""

    running: bool = Field(description="调度循环是否在跑")
    paused: bool = Field(description="是否处于暂停")
    interval_sec: float = Field(description="当前采集间隔")
    source: SourceType = Field(description="当前生效的数据源")
    source_healthy: bool = Field(description="数据源是否健康")
    last_error: str | None = Field(default=None, description="最近一次错误信息")
    device_sn: str = Field(default="unknown_sn")
    total_points: int = Field(default=0, description="本次运行累计采集点数")
    last_point_at: str | None = Field(default=None, description="最近一个点的时间戳")
    session_id: str = Field(default="", description="当前路测会话 ID")
    session_name: str = Field(default="", description="当前路测会话名称")
    session_started_at: str | None = Field(default=None, description="本次路测开始时间")
    session_points: int = Field(default=0, description="当前会话累计点数")
    session_active: bool = Field(default=False, description="当前会话是否仍在进行")
    gps_no_fix_streak: int = Field(
        default=0,
        description="CPE 已连上但 GPS 未定位的连续次数；>0 表示设备正常但没有坐标可采",
    )
    dual: dict[str, Any] | None = Field(
        default=None,
        description="双 CPE 模式下从 CPE 的状态（配置/连接/最近坐标/补坐标次数）；单 CPE 为 None",
    )


class TileSourceInfo(BaseModel):
    """一个可选的瓦片源。"""

    id: str
    name: str
    kind: Literal["online", "offline", "grid"]
    crs: Literal["wgs84", "gcj02"]
    url_template: str = Field(default="", description="前端拼接用的瓦片 URL 模板")
    min_zoom: int = 1
    max_zoom: int = 18
    available: bool = Field(default=True, description="当前是否可用")
    detail: str = Field(default="", description="可用性说明")


class ProbeAttempt(BaseModel):
    """单个探测地址的尝试结果（用于诊断「联网却判离线」）。"""

    url: str = Field(description="被探测的地址")
    ok: bool = Field(description="本次尝试是否判定成功")
    status_code: int | None = Field(default=None, description="HTTP 状态码，连接失败为 None")
    content_type: str = Field(default="", description="响应 Content-Type")
    bytes_len: int = Field(default=0, description="响应体字节数")
    elapsed_ms: float = Field(default=0.0, description="本次尝试耗时（毫秒）")
    reason: str = Field(default="", description="失败原因；成功时为空")


class ProbeResult(BaseModel):
    """一次完整外网探测的结果与全过程明细。"""

    online: bool = Field(description="最终判定是否在线")
    from_cache: bool = Field(default=False, description="是否直接命中缓存结果，未真正发起请求")
    cache_age_sec: float = Field(default=0.0, description="缓存结果的年龄（秒）")
    total_ms: float = Field(default=0.0, description="探测总耗时（毫秒）")
    attempts: list[ProbeAttempt] = Field(default_factory=list, description="逐个地址的尝试明细")
    conclusion: str = Field(default="", description="人类可读的结论说明")


class MapConfigResponse(BaseModel):
    """前端地图初始化所需的全部配置。"""

    runtime_mode: str = Field(description="dev / source / portable / packaged")
    version: str = Field(default="", description="程序版本号，用于顶部标题/角标显示")
    data_dir: str = Field(description="当前实际数据目录")
    default_mode: MapMode
    online_available: bool = Field(description="外网瓦片当前是否可达")
    sources: list[TileSourceInfo]
    store_crs: str
    rsrp_thresholds: list[float]
    sinr_thresholds: list[float]
    weak_rsrp_alarm: float
    pass_rsrp_min: float = Field(description="通过/不通过模式的 RSRP 最低门限")
    pass_sinr_min: float = Field(description="通过/不通过模式的 SINR 最低门限")
    map_default_center_lat: float = Field(description="地图初始默认定位纬度（WGS84）")
    map_default_center_lon: float = Field(description="地图初始默认定位经度（WGS84）")


class SessionInfo(BaseModel):
    """一次路测会话的状态。"""

    id: str
    name: str = ""
    started_at: str | None = None
    active: bool = False
    paused: bool = False
    points: int = 0


class SessionStartRequest(BaseModel):
    """开始一次新路测。"""

    name: str = Field(default="", max_length=128, description="会话名称，可留空")


class HistoryResponse(BaseModel):
    """历史轨迹点。"""

    total: int
    points: list[dict[str, Any]]


class FavoriteCreateRequest(BaseModel):
    """收藏一个轨迹点；经纬度统一使用 WGS84。"""

    t: str | None = Field(default=None, description="采样时间")
    lon: float = Field(ge=-180, le=180, description="经度")
    lat: float = Field(ge=-90, le=90, description="纬度")
    rsrp: float | None = None
    sinr: float | None = None
    pci: int | None = None
    dist_m: float | None = Field(default=None, ge=0, description="到参考点的直线距离（米）")
    note: str = Field(default="", max_length=1000, description="用户备注")


class FavoriteNoteRequest(BaseModel):
    """更新收藏备注。"""

    note: str = Field(default="", max_length=1000)


class FavoriteInfo(FavoriteCreateRequest):
    """一条已持久化的轨迹点收藏。"""

    id: int
    created_at: str


class FavoriteListResponse(BaseModel):
    """收藏列表。"""

    items: list[FavoriteInfo]


class SectorCreateRequest(BaseModel):
    """保存一个辐射扇区；经纬度统一使用 WGS84。"""

    name: str = Field(default="", max_length=128, description="扇区名称")
    lon: float = Field(ge=-180, le=180, description="基点经度")
    lat: float = Field(ge=-90, le=90, description="基点纬度")
    azimuth: float = Field(ge=0, le=360, description="朝向角（度）")
    angle: float = Field(gt=0, le=360, description="夹角（度）")
    radius_m: float = Field(gt=0, description="辐射半径（米）")


class SectorInfo(SectorCreateRequest):
    """一条已持久化的辐射扇区。"""

    id: int
    created_at: str


class SectorListResponse(BaseModel):
    """扇区列表。"""

    items: list[SectorInfo]


class HealthResponse(BaseModel):
    """健康检查。"""

    status: Literal["ok", "degraded"]
    app: str
    version: str
    runtime_mode: str = Field(description="dev / source / portable / packaged")
    online: bool = Field(description="外网可达性")
    collector: CollectorStatus


class CpeConfigResponse(BaseModel):
    """CPE 连接配置（不含明文密码）。"""

    host: str = Field(description="设备 IP 或主机名")
    username: str = Field(description="登录用户名")
    has_password: bool = Field(description="是否已保存登录密码（密文形式）")
    password_hint: str = Field(default="", description="密文打码展示，便于确认保存的是哪一版")
    source_type: SourceType = Field(description="当前数据源设置")
    device_sn: str = Field(default="", description="最近一次识别到的设备序列号")
    source_healthy: bool = Field(default=False, description="数据源当前是否正常")
    last_error: str | None = Field(default=None, description="最近一次采集错误")
    cpe2_host: str = Field(default="", description="从 CPE 设备 IP（双 CPE 模式）")
    cpe2_username: str = Field(default="admin", description="从 CPE 登录用户名")
    cpe2_has_password: bool = Field(default=False, description="从 CPE 是否已单独保存密码")


class CpeConfigRequest(BaseModel):
    """提交新的 CPE 连接参数。

    ``password`` 留空表示「沿用已保存的密码」，这样用户可以只改 IP 而不必重输密码。
    """

    host: str = Field(min_length=1, max_length=255, description="设备 IP 或主机名")
    username: str = Field(default="admin", min_length=1, max_length=64, description="登录用户名")
    password: str | None = Field(
        default=None, max_length=32, description="明文密码；留空则沿用已保存的密码"
    )
    connect: bool = Field(default=True, description="保存后是否立即测试连接并切换到该设备")


class Cpe2ConfigRequest(BaseModel):
    """提交从 CPE 的连接参数（双 CPE 模式）。

    ``password`` 留空表示「沿用主 CPE 的密码」。
    """

    host: str = Field(min_length=1, max_length=255, description="从 CPE 设备 IP 或主机名")
    username: str = Field(default="admin", min_length=1, max_length=64, description="登录用户名")
    password: str | None = Field(
        default=None, max_length=32, description="明文密码；留空则沿用主 CPE 密码"
    )
    connect: bool = Field(default=True, description="保存后是否立即测试连接")


class CpeTestResponse(BaseModel):
    """连接测试结果。"""

    ok: bool = Field(description="是否成功登录并拿到设备信息")
    reachable: bool = Field(description="设备端口是否可达")
    message: str = Field(description="给用户看的一句话结论")
    device_sn: str = Field(default="", description="登录成功后读到的设备序列号")
    elapsed_ms: float = Field(default=0.0, description="本次测试耗时（毫秒）")


class TileDownloadRequest(BaseModel):
    """按需下载离线瓦片的区域与级别。

    以 (lat, lon) 为圆心、radius_km 为半径的方块范围，把 zoom_min~zoom_max
    各级瓦片存到本地，之后离线也能看这一片。
    """

    lat: float = Field(ge=-90, le=90, description="中心纬度（WGS84）")
    lon: float = Field(ge=-180, le=180, description="中心经度（WGS84）")
    radius_km: float = Field(default=10, gt=0, le=300, description="半径（半边长），公里")
    zoom_min: int = Field(default=12, ge=1, le=19, description="起始级别")
    zoom_max: int = Field(default=17, ge=1, le=19, description="结束级别")
    source: str = Field(default="amap_vector", description="瓦片源 id")


class TileDownloadPlan(BaseModel):
    """下载前的规模预估，用于让用户确认「要下多少、多大、多久」。"""

    total: int = Field(description="总张数")
    per_zoom: dict[str, int] = Field(default_factory=dict, description="各级别张数")
    est_bytes: int = Field(default=0, description="预估体积（字节）")
    est_sec: int = Field(default=0, description="预估耗时（秒）")
    center: list[float] = Field(default_factory=list, description="中心 [lat, lon]")
    radius_km: float = Field(default=0.0, description="半径（公里）")
    zooms: str = Field(default="", description="级别范围，如 12-17")
    source: str = Field(default="", description="瓦片源 id")
    too_big: bool = Field(default=False, description="是否超过单次上限")


class TileDownloadStatus(BaseModel):
    """下载任务状态。"""

    state: str = Field(description="idle / running / done / cancelled / error")
    message: str = Field(default="", description="给用户看的一句话")
    total: int = Field(default=0)
    done: int = Field(default=0)
    ok: int = Field(default=0)
    skip: int = Field(default=0, description="本地已有、跳过的张数")
    fail: int = Field(default=0)
    bytes: int = Field(default=0)
    elapsed_sec: float | None = Field(default=None)
    rate: float | None = Field(default=None, description="张/秒")
    eta_sec: int | None = Field(default=None, description="预计剩余秒数")
    per_zoom: dict[str, int] | None = Field(default=None)
    zooms: str | None = Field(default=None)
    radius_km: float | None = Field(default=None)
    center: list[float] | None = Field(default=None)
    source: str | None = Field(default=None)
    started_at: str | None = Field(default=None)
    finished_at: str | None = Field(default=None)
