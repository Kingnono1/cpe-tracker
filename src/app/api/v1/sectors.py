"""辐射扇区接口。

扇区独立于路测会话保存：切换设备、开始新路测或重启软件后仍可查看。
坐标统一使用 WGS84。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.dependencies import RepoDep
from app.schemas.api import (
    OkResponse,
    SectorCreateRequest,
    SectorInfo,
    SectorListResponse,
)

router = APIRouter(prefix="/sectors", tags=["sectors"])


@router.get("", response_model=SectorListResponse, summary="读取辐射扇区")
async def list_sectors(repo: RepoDep) -> SectorListResponse:
    """按创建时间倒序返回全部扇区。"""
    return SectorListResponse(items=await repo.list_sectors())


@router.post("", response_model=SectorInfo, summary="保存辐射扇区")
async def create_sector(body: SectorCreateRequest, repo: RepoDep) -> SectorInfo:
    """保存一个扇区并返回完整记录。"""
    return SectorInfo(**await repo.save_sector(body.model_dump()))


@router.delete("/{sector_id}", response_model=OkResponse, summary="删除辐射扇区")
async def delete_sector(sector_id: int, repo: RepoDep) -> OkResponse:
    """删除指定扇区；记录不存在时返回 404。"""
    if not await repo.delete_sector(sector_id):
        raise HTTPException(status_code=404, detail="扇区不存在或已删除")
    return OkResponse(message="扇区已删除")
