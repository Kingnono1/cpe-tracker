"""路测轨迹点收藏接口。

收藏独立于路测会话保存：切换设备、开始新路测或重启软件后仍可查看。
坐标由前端统一转换为 WGS84，距离是收藏时到参考点的快照。
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from app.dependencies import RepoDep
from app.schemas.api import (
    FavoriteCreateRequest,
    FavoriteInfo,
    FavoriteListResponse,
    FavoriteNoteRequest,
    OkResponse,
)

# openpyxl 用于收藏的 xlsx 导入导出；缺包时降级为友好报错。
try:
    from openpyxl import Workbook, load_workbook
except ImportError:  # noqa: BLE001
    Workbook = None  # type: ignore[assignment]
    load_workbook = None  # type: ignore[assignment]

router = APIRouter(prefix="/favorites", tags=["favorites"])

logger = logging.getLogger(__name__)


class ImportPathRequest(BaseModel):
    """按本地绝对路径导入收藏文件的请求体。"""

    path: str


class ExportRequest(BaseModel):
    """按前端「当前收藏列表」导出收藏的请求体。"""

    format: str = "xlsx"
    items: list[dict] = []


class ExportPathRequest(BaseModel):
    """桌面窗口模式按本地路径导出收藏的请求体。"""

    path: str
    format: str = "xlsx"
    items: list[dict] = []


# 收藏导出表头：独立于轨迹 CSV，额外带备注 note 列，便于导入还原备注。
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


def _parse_favorite_rows(text: str) -> list[dict]:
    """解析收藏 CSV 文本，返回收藏字典列表（不落库）。"""
    items: list[dict] = []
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

        items.append({
            "t": (row.get("t") or "").strip() or None,
            "lon": lon,
            "lat": lat,
            "rsrp": _num("rsrp"),
            "sinr": _num("sinr"),
            "pci": _int("pci"),
            "dist_m": _num("dist_m"),
            "note": (row.get("note") or "").strip(),
        })
    return items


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


def _fav_row(f: dict) -> list[object]:
    """把收藏字典转成表头顺序的一行。"""
    return [
        f.get("created_at", ""),
        f.get("t") or "",
        f.get("lon", ""),
        f.get("lat", ""),
        "" if f.get("rsrp") is None else f["rsrp"],
        "" if f.get("sinr") is None else f["sinr"],
        "" if f.get("pci") is None else f["pci"],
        "" if f.get("dist_m") is None else f["dist_m"],
        f.get("note", ""),
    ]


def _build_fav_csv(items: list[dict]) -> str:
    """把收藏列表组装成 CSV 文本。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(_FAVORITE_HEADER)
    for f in items:
        w.writerow(_fav_row(f))
    return buf.getvalue()


def _build_fav_xlsx(items: list[dict]) -> bytes:
    """把收藏列表组装成单 sheet 的 xlsx 字节流。"""
    if Workbook is None:
        raise RuntimeError("缺少 openpyxl 依赖，无法生成 Excel 文件")
    wb = Workbook()
    ws = wb.active
    ws.title = "收藏"
    ws.append(_FAVORITE_HEADER)
    for f in items:
        ws.append(_fav_row(f))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _parse_fav_xlsx(data: bytes) -> list[dict]:
    """解析收藏 xlsx，返回收藏字典列表。"""
    if load_workbook is None:
        raise RuntimeError("缺少 openpyxl 依赖，无法解析 Excel 文件")
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    try:
        header = [str(h) if h is not None else "" for h in next(rows)]
    except StopIteration:
        return []
    items: list[dict] = []
    for row in rows:
        if row is None:
            continue
        rec = dict(zip(header, row))
        try:
            lon = float(rec.get("lon"))
            lat = float(rec.get("lat"))
        except (KeyError, TypeError, ValueError):
            continue

        def _num(key: str) -> float | None:
            v = rec.get(key)
            if v in (None, ""):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        items.append({
            "t": (str(rec.get("t") or "").strip()) or None,
            "lon": lon,
            "lat": lat,
            "rsrp": _num("rsrp"),
            "sinr": _num("sinr"),
            "pci": int(_num("pci")) if _num("pci") is not None else None,
            "dist_m": _num("dist_m"),
            "note": (str(rec.get("note") or "").strip()),
        })
    return items


def _parse_fav_bytes(data: bytes) -> list[dict]:
    """按文件内容自动识别 csv / xlsx 并解析为收藏字典列表。"""
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if data[:2] == b"PK":
        return _parse_fav_xlsx(data)
    return _parse_favorite_rows(_decode_csv(data))


@router.post("/import", response_model=FavoriteListResponse, summary="导入收藏（自动识别 CSV/xlsx）")
async def import_favorites(
    repo: RepoDep,
    file: UploadFile = File(description="收藏导出的 CSV 或 xlsx 文件"),
) -> FavoriteListResponse:
    """解析上传的收藏文件并写入数据库，返回导入后的完整列表。

    按文件内容自动识别 CSV / xlsx。
    """
    items = _parse_fav_bytes(await file.read())
    if not items:
        raise HTTPException(status_code=400, detail="未解析到有效收藏（检查 lon/lat 列）")
    for item in items:
        await repo.add_favorite(item)
    return FavoriteListResponse(items=await repo.list_favorites())


@router.post("/import-path", response_model=FavoriteListResponse, summary="按本地路径导入收藏（自动识别 CSV/xlsx）")
async def import_favorites_by_path(
    req: ImportPathRequest,
    repo: RepoDep,
) -> FavoriteListResponse:
    """按本地绝对路径导入收藏文件，供桌面窗口模式使用。

    WebKitGTK 后端不支持 <input type="file"> 触发文件选择框，桌面窗口下
    前端改用 pywebview 的 OPEN_DIALOG 拿到路径后调用本接口，直接读本地文件。
    解析与落库逻辑与 /import 一致，自动识别 CSV / xlsx。
    """
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少文件路径")
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取文件：{exc}") from exc

    items = _parse_fav_bytes(raw)
    if not items:
        raise HTTPException(status_code=400, detail="未解析到有效收藏（检查 lon/lat 列）")
    for item in items:
        await repo.add_favorite(item)
    return FavoriteListResponse(items=await repo.list_favorites())


@router.post("/export", summary="导出收藏（前端传当前列表，xlsx/csv）")
async def export_favorites_data(req: ExportRequest) -> Response:
    """把前端「当前收藏列表」导出为 xlsx（默认）或 csv。"""
    fmt = (req.format or "xlsx").strip().lower()
    try:
        if fmt == "csv":
            data = _build_fav_csv(req.items).encode("utf-8-sig")
            media = "text/csv; charset=utf-8"
            filename = "favorites_export.csv"
        else:
            data = _build_fav_xlsx(req.items)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            filename = "favorites_export.xlsx"
    except Exception as exc:  # noqa: BLE001
        logger.exception("收藏导出失败")
        raise HTTPException(status_code=500, detail=f"生成文件失败：{exc}") from exc

    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/export-path", summary="按本地路径导出收藏（桌面窗口模式，xlsx/csv）")
async def export_favorites_by_path(req: ExportPathRequest) -> dict:
    """把前端「当前收藏列表」直接写到选定路径（xlsx/csv）。"""
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少保存路径")

    fmt = (req.format or "xlsx").strip().lower()
    try:
        if fmt == "csv":
            data = _build_fav_csv(req.items).encode("utf-8-sig")
        else:
            data = _build_fav_xlsx(req.items)
    except Exception as exc:  # noqa: BLE001
        logger.exception("收藏导出失败")
        raise HTTPException(status_code=500, detail=f"生成文件失败：{exc}") from exc

    try:
        Path(path).write_bytes(data)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"写入文件失败：{exc}") from exc

    return {"ok": True, "path": path, "format": fmt, "count": len(req.items)}

