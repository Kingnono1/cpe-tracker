"""路测轨迹点收藏接口。

收藏独立于路测会话保存：切换设备、开始新路测或重启软件后仍可查看。
坐标由前端统一转换为 WGS84，距离是收藏时到参考点的快照。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.dependencies import RepoDep
from app.schemas.api import (
    FavoriteCreateRequest,
    FavoriteInfo,
    FavoriteListResponse,
    FavoriteNoteRequest,
    OkResponse,
)

router = APIRouter(prefix="/favorites", tags=["favorites"])


@router.get("", response_model=FavoriteListResponse, summary="读取轨迹点收藏")
async def list_favorites(repo: RepoDep) -> FavoriteListResponse:
    """按收藏时间倒序返回全部记录。"""
    return FavoriteListResponse(items=await repo.list_favorites())


@router.post("", response_model=FavoriteInfo, summary="收藏轨迹点")
async def create_favorite(body: FavoriteCreateRequest, repo: RepoDep) -> FavoriteInfo:
    """保存点信息与备注，并返回完整收藏记录。"""
    return FavoriteInfo(**await repo.add_favorite(body.model_dump()))


@router.patch("/{favorite_id}", response_model=FavoriteInfo, summary="更新收藏备注")
async def update_favorite_note(
    favorite_id: int, body: FavoriteNoteRequest, repo: RepoDep
) -> FavoriteInfo:
    """更新备注；记录不存在时返回 404。"""
    if not await repo.update_favorite_note(favorite_id, body.note):
        raise HTTPException(status_code=404, detail="收藏不存在或已删除")
    items = await repo.list_favorites()
    item = next((item for item in items if item["id"] == favorite_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail="收藏不存在或已删除")
    return FavoriteInfo(**item)


@router.delete("/{favorite_id}", response_model=OkResponse, summary="删除轨迹点收藏")
async def delete_favorite(favorite_id: int, repo: RepoDep) -> OkResponse:
    """删除指定收藏；记录不存在时返回 404。"""
    if not await repo.delete_favorite(favorite_id):
        raise HTTPException(status_code=404, detail="收藏不存在或已删除")
    return OkResponse(message="收藏已删除")
