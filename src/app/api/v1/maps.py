"""地图配置与瓦片接口。

需求③④的服务端落点：前端不直接访问任何外部域名，
所有瓦片一律经由本服务转发，从而实现「联网/离线」的无缝切换。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Path, Response

from app.dependencies import SettingsDep, TileDlDep, TilesDep
from app.schemas.api import (
    MapConfigResponse,
    TileDownloadPlan,
    TileDownloadRequest,
    TileDownloadStatus,
)
from app.services.collector import default_map_mode

router = APIRouter(tags=["map"])

# 瓦片是不可变资源，给一个较长的浏览器缓存，减少重复请求
_TILE_HEADERS = {"Cache-Control": "public, max-age=604800"}
_MISS_HEADERS = {"Cache-Control": "no-store"}


@router.get("/map/config", response_model=MapConfigResponse, summary="地图初始化配置")
async def map_config(settings: SettingsDep, tiles: TilesDep) -> MapConfigResponse:
    """返回前端初始化地图所需的全部信息。

    包含可用瓦片源清单、外网可达性、信号门限等。
    前端据此决定默认底图，断网时自动落到本地或网格模式。

    Args:
        settings: 全局配置
        tiles: 瓦片服务

    Returns:
        地图配置响应。
    """
    online = await tiles.is_online()
    return MapConfigResponse(
        runtime_mode=settings.runtime_mode,
        version=settings.app_version,
        data_dir=settings.data_dir_display,
        default_mode=default_map_mode(settings, online, tiles.has_local_sources()),
        online_available=online,
        sources=await tiles.list_sources(),
        store_crs=settings.store_crs.value,
        rsrp_thresholds=settings.rsrp_thresholds,
        sinr_thresholds=settings.sinr_thresholds,
        weak_rsrp_alarm=settings.weak_rsrp_alarm,
        pass_rsrp_min=settings.pass_rsrp_min,
        pass_sinr_min=settings.pass_sinr_min,
        map_default_center_lat=settings.map_default_center_lat,
        map_default_center_lon=settings.map_default_center_lon,
    )


@router.get("/map/probe", summary="强制重探外网")
async def probe_online(tiles: TilesDep, verbose: bool = False) -> dict[str, object]:
    """立即重新探测外网可达性（忽略缓存）。

    用户插上网线/切到有网环境后点一下即可刷新状态。
    带 `?verbose=1` 时返回逐个探测地址的明细，用于排查
    「本机能上网但程序判定离线」这类问题。

    Args:
        tiles: 瓦片服务
        verbose: 是否返回探测过程明细

    Returns:
        `{'online': bool}`；verbose 时附带 attempts / conclusion / total_ms。
    """
    result = await tiles.probe(force=True)
    if not verbose:
        return {"online": result.online}
    return result.model_dump()


@router.get("/tiles/local/{source}/{z}/{x}/{y}.png", summary="本地目录瓦片")
async def local_tile(
    tiles: TilesDep,
    source: str = Path(description="瓦片源目录名"),
    z: int = Path(ge=0, le=22),
    x: int = Path(ge=0),
    y: int = Path(ge=0),
) -> Response:
    """读取本地目录瓦片。

    Args:
        tiles: 瓦片服务
        source: 瓦片源目录名
        z: 缩放级
        x: 列号
        y: 行号

    Returns:
        PNG 响应；瓦片缺失时返回透明占位图（避免前端满屏 404）。
    """
    data = await tiles.get_local(source, z, x, y)
    if data is None:
        return Response(tiles.empty_tile(), media_type="image/png", headers=_MISS_HEADERS)
    return Response(data, media_type="image/png", headers=_TILE_HEADERS)


@router.get("/tiles/mbtiles/{z}/{x}/{y}.png", summary="mbtiles 瓦片")
async def mbtiles_tile(
    tiles: TilesDep,
    z: int = Path(ge=0, le=22),
    x: int = Path(ge=0),
    y: int = Path(ge=0),
) -> Response:
    """读取 mbtiles 瓦片包中的瓦片。

    Args:
        tiles: 瓦片服务
        z: 缩放级
        x: 列号
        y: 行号（XYZ 方案，内部自动翻转为 TMS）

    Returns:
        PNG 响应。
    """
    data = await tiles.get_mbtiles(z, x, y)
    if data is None:
        return Response(tiles.empty_tile(), media_type="image/png", headers=_MISS_HEADERS)
    return Response(data, media_type="image/png", headers=_TILE_HEADERS)


@router.get("/tiles/online/{source}/{z}/{x}/{y}.png", summary="在线瓦片代理")
async def online_tile(
    tiles: TilesDep,
    source: str = Path(description="在线源 id"),
    z: int = Path(ge=0, le=22),
    x: int = Path(ge=0),
    y: int = Path(ge=0),
) -> Response:
    """代理在线瓦片并按配置落盘缓存。

    走服务端代理而非前端直连的三个理由：
    1. 断网时可无缝回落到缓存，前端逻辑不用改。
    2. 缓存下来的瓦片可供后续完全离线使用。
    3. 规避浏览器跨域与混合内容限制。

    Args:
        tiles: 瓦片服务
        source: 在线源 id
        z: 缩放级
        x: 列号
        y: 行号

    Returns:
        PNG 响应。
    """
    data = await tiles.get_online(source, z, x, y)
    if data is None:
        return Response(tiles.empty_tile(), media_type="image/png", headers=_MISS_HEADERS)
    return Response(data, media_type="image/png", headers=_TILE_HEADERS)


# ----------------------------------------------------------------------
# 按需下载离线瓦片
# ----------------------------------------------------------------------
@router.post("/map/download/plan", response_model=TileDownloadPlan, summary="估算下载规模")
async def download_plan(dl: TileDlDep, body: TileDownloadRequest) -> TileDownloadPlan:
    """只算不下载：这片区域要下多少张、多大、大概多久。

    Args:
        dl: 按需下载器
        body: 中心点 / 半径 / 级别范围

    Returns:
        规模预估。
    """
    p = dl.plan(
        lat=body.lat, lon=body.lon, radius_km=body.radius_km,
        zoom_min=body.zoom_min, zoom_max=body.zoom_max, source=body.source,
    )
    return TileDownloadPlan(**p)


@router.post("/map/download/start", response_model=TileDownloadStatus, summary="开始下载")
async def download_start(
    dl: TileDlDep, tiles: TilesDep, body: TileDownloadRequest
) -> TileDownloadStatus:
    """开始把这片区域的瓦片存到本地。

    先确认外网可用，避免点了没反应；已经有任务在跑时返回 409。

    Args:
        dl: 按需下载器
        tiles: 瓦片服务（用于判断外网）
        body: 中心点 / 半径 / 级别范围

    Returns:
        任务状态快照。

    Raises:
        HTTPException: 无外网、已有任务、参数越界
    """
    if not await tiles.is_online(force=True):
        raise HTTPException(status_code=400, detail="当前连不上外网，无法下载瓦片；请先联网")
    try:
        return TileDownloadStatus(**await dl.start(
            lat=body.lat, lon=body.lon, radius_km=body.radius_km,
            zoom_min=body.zoom_min, zoom_max=body.zoom_max, source=body.source,
        ))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/map/download/status", response_model=TileDownloadStatus, summary="下载进度")
async def download_status(dl: TileDlDep) -> TileDownloadStatus:
    """查询当前下载任务的进度。

    Args:
        dl: 按需下载器

    Returns:
        任务状态快照（含速率与剩余时间）。
    """
    return TileDownloadStatus(**await dl.status())


@router.post("/map/download/cancel", response_model=TileDownloadStatus, summary="取消下载")
async def download_cancel(dl: TileDlDep) -> TileDownloadStatus:
    """取消正在进行的下载。

    Args:
        dl: 按需下载器

    Returns:
        任务状态快照。
    """
    return TileDownloadStatus(**await dl.cancel())
