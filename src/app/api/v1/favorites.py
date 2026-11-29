"""路测轨迹点收藏接口。

收藏独立于路测会话保存：切换设备、开始新路测或重启软件后仍可查看。
坐标由前端统一转换为 WGS84，距离是收藏时到参考点的快照。
"""

from __future__ import annotations

import csv
import io
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.dependencies import RepoDep
from app.schemas.api import (
    FavoriteCreateRequest,
    FavoriteInfo,
    FavoriteListResponse,
    FavoriteNoteRequest,
    OkResponse,
)

router = APIRouter(prefix="/favorites", tags=["favorites"])


class ImportPathRequest(BaseModel):
    """按本地绝对路径导入收藏 CSV 的请求体。"""

    path: str

# 收藏导出 CSV 表头：独立于轨迹 CSV，额外带备注 note 列，便于导入还原备注。
_FAVORITE_HEADER = [
    "created_at", "t", "lon", "lat", "rsrp", "sinr", "pci", "dist_m", "note",
]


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


@router.get("/export.csv", summary="导出收藏为 CSV")
async def export_favorites(repo: RepoDep) -> StreamingResponse:
    """把全部收藏导出为 CSV 下载（含备注 note），可导入到本机或他人环境。"""
    items = await repo.list_favorites()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(_FAVORITE_HEADER)
    for f in items:
        w.writerow([
            f.get("created_at", ""),
            f.get("t") or "",
            f.get("lon", ""),
            f.get("lat", ""),
            "" if f.get("rsrp") is None else f["rsrp"],
            "" if f.get("sinr") is None else f["sinr"],
            "" if f.get("pci") is None else f["pci"],
            "" if f.get("dist_m") is None else f["dist_m"],
            f.get("note", ""),
        ])
    buf.seek(0)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="favorites_export_{stamp}.csv"'
        },
    )


async def _parse_favorite_csv(text: str, repo: RepoDep) -> int:
    """解析收藏 CSV 文本并逐条落库，返回导入条数。

    与轨迹导入不同，收藏导入会落库（收藏本身就是持久化数据）。重复导入
    同一文件会新增记录（不做去重），如需去重请先清空或人工删除。
    """
    imported = 0
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        try:
            lon = float((row.get("lon") or "").strip())
            lat = float((row.get("lat") or "").strip())
        except (TypeError, ValueError):
            continue

        def _num(key: str) -> float | None:
            v = (row.get(key) or "").strip()
            try:
                return float(v)
            except ValueError:
                return None

        def _int(key: str) -> int | None:
            n = _num(key)
            return int(n) if n is not None else None

        await repo.add_favorite({
            "t": (row.get("t") or "").strip() or None,
            "lon": lon,
            "lat": lat,
            "rsrp": _num("rsrp"),
            "sinr": _num("sinr"),
            "pci": _int("pci"),
            "dist_m": _num("dist_m"),
            "note": (row.get("note") or "").strip(),
        })
        imported += 1
    return imported


def _decode_csv(raw: bytes) -> str:
    """按常见编码顺序解码 CSV 字节，失败则抛 400。"""
    if not raw:
        raise HTTPException(status_code=400, detail="文件为空")
    for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise HTTPException(status_code=400, detail="无法识别文件编码")


@router.post("/import", response_model=FavoriteListResponse, summary="导入收藏 CSV")
async def import_favorites(
    repo: RepoDep,
    file: UploadFile = File(description="收藏导出的 CSV 文件"),
) -> FavoriteListResponse:
    """解析上传的收藏 CSV 并写入数据库，返回导入后的完整列表。"""
    text = _decode_csv(await file.read())
    imported = await _parse_favorite_csv(text, repo)
    if imported == 0:
        raise HTTPException(status_code=400, detail="未解析到有效收藏（检查 lon/lat 列）")
    return FavoriteListResponse(items=await repo.list_favorites())


@router.post("/import-path", response_model=FavoriteListResponse, summary="按本地路径导入收藏 CSV")
async def import_favorites_by_path(
    req: ImportPathRequest,
    repo: RepoDep,
) -> FavoriteListResponse:
    """按本地绝对路径导入收藏 CSV，供桌面窗口模式使用。

    WebKitGTK 后端不支持 <input type="file"> 触发文件选择框，桌面窗口下
    前端改用 pywebview 的 OPEN_DIALOG 拿到路径后调用本接口，直接读本地文件。
    解析与落库逻辑与 /import 一致。
    """
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少文件路径")
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取文件：{exc}") from exc

    text = _decode_csv(raw)
    imported = await _parse_favorite_csv(text, repo)
    if imported == 0:
        raise HTTPException(status_code=400, detail="未解析到有效收藏（检查 lon/lat 列）")
    return FavoriteListResponse(items=await repo.list_favorites())

