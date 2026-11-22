"""采集控制接口。"""

from __future__ import annotations

from fastapi import APIRouter

from app.dependencies import CollectorDep, SettingsDep, TilesDep
from app.schemas.api import (
    CollectorStatus,
    HealthResponse,
    IntervalRequest,
    OkResponse,
    PauseRequest,
    SourceRequest,
)

router = APIRouter(tags=["control"])


@router.get("/health", response_model=HealthResponse, summary="健康检查")
async def health(settings: SettingsDep, collector: CollectorDep, tiles: TilesDep) -> HealthResponse:
    """返回服务整体健康状况。

    注意：外网不可达不算故障——离线本就是被支持的工作模式。

    Args:
        settings: 全局配置
        collector: 采集调度器
        tiles: 瓦片服务

    Returns:
        健康状态响应。
    """
    st = collector.status()
    return HealthResponse(
        status="ok" if st.running else "degraded",
        app=settings.app_name,
        version=settings.app_version,
        runtime_mode=settings.runtime_mode,
        online=await tiles.is_online(),
        collector=st,
    )


@router.get("/collector/status", response_model=CollectorStatus, summary="采集器状态")
async def collector_status(collector: CollectorDep) -> CollectorStatus:
    """查询采集器当前状态。

    Args:
        collector: 采集调度器

    Returns:
        状态快照。
    """
    return collector.status()


@router.post("/collector/interval", response_model=OkResponse, summary="设置采集间隔")
async def set_interval(body: IntervalRequest, collector: CollectorDep) -> OkResponse:
    """热更新采集间隔，立即生效。

    Args:
        body: 含 seconds 字段的请求体
        collector: 采集调度器

    Returns:
        操作结果。
    """
    collector.set_interval(body.seconds)
    return OkResponse(message=f"采集间隔已设为 {body.seconds}s")


@router.post("/collector/pause", response_model=OkResponse, summary="暂停/恢复采集")
async def set_pause(body: PauseRequest, collector: CollectorDep) -> OkResponse:
    """暂停或恢复采集。

    Args:
        body: 含 paused 字段的请求体
        collector: 采集调度器

    Returns:
        操作结果。
    """
    collector.set_paused(body.paused)
    return OkResponse(message="已暂停采集" if body.paused else "已恢复采集")


@router.post("/collector/source", response_model=OkResponse, summary="切换数据源")
async def switch_source(body: SourceRequest, collector: CollectorDep) -> OkResponse:
    """在真实设备与模拟数据源之间切换。

    Args:
        body: 含 source 字段的请求体
        collector: 采集调度器

    Returns:
        操作结果。
    """
    await collector.switch_source(body.source)
    return OkResponse(message=f"数据源已切换为 {body.source.value}")
