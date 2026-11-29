"""统一导入导出：收藏 / 轨迹 / 扇区 合并到一个 xlsx 的多 sheet 中。

设计要点：
- 导出生成一个 .xlsx，内含三个工作表：收藏（favorites）、轨迹（track）、扇区（sectors）。
- 导入识别各 sheet 并按需还原：收藏落库、扇区整体替换、轨迹仅解析返回前端渲染
  （与既有轨迹导入语义一致——复盘查看，不污染实采数据）。
- 桌面窗口（WebKitGTK）不支持 <input type="file"> 与 <a download>，前端统一走
  系统「另存为 / 打开」对话框 + 本地路径接口，这里提供对应的 path 版本。
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from app.dependencies import CollectorDep, RepoDep
from app.models.track import CSV_HEADER

logger = logging.getLogger(__name__)

# openpyxl 用于生成/解析多 sheet 的 xlsx。顶层导入（而非函数内延迟导入），
# 保证 PyInstaller 静态分析能稳定收集到该依赖；缺包时在导出路径给出明确报错。
try:
    from openpyxl import Workbook, load_workbook
except ImportError:  # noqa: BLE001 - 缺依赖时降级为友好报错而非启动崩溃
    Workbook = None  # type: ignore[assignment]
    load_workbook = None  # type: ignore[assignment]

router = APIRouter(prefix="/backup", tags=["backup"])

_SHEET_FAV = "收藏"
_SHEET_TRACK = "轨迹"
_SHEET_SECTOR = "扇区"

_FAV_HEADER = ["created_at", "t", "lon", "lat", "rsrp", "sinr", "pci", "dist_m", "note"]
_SECTOR_HEADER = ["name", "lon", "lat", "azimuth", "angle", "radius_m"]


class ImportPathRequest(BaseModel):
    """按本地绝对路径导入统一备份文件的请求体。"""

    path: str


def _build_workbook(repo_favs: list[dict], track_points: list[dict], sectors: list[dict]) -> bytes:
    """把三份数据组装成 xlsx 字节流。"""
    if Workbook is None:
        raise RuntimeError("缺少 openpyxl 依赖，无法生成 Excel 文件")

    wb = Workbook()

    # 收藏 sheet
    ws = wb.active
    ws.title = _SHEET_FAV
    ws.append(_FAV_HEADER)
    for f in repo_favs:
        ws.append([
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

    # 轨迹 sheet（列序与 CSV_HEADER 一致）
    ws_track = wb.create_sheet(_SHEET_TRACK)
    ws_track.append(list(CSV_HEADER))
    for p in track_points:
        ws_track.append([
            p.get("t", ""),
            "" if p.get("lon") is None else p["lon"],
            "" if p.get("lat") is None else p["lat"],
            "" if p.get("alt") is None else p["alt"],
            "" if p.get("pci") is None else p["pci"],
            p.get("freq") or "",
            "" if p.get("rsrp") is None else p["rsrp"],
            "" if p.get("sinr") is None else p["sinr"],
            "" if p.get("rsrq") is None else p["rsrq"],
            "" if p.get("rssi") is None else p["rssi"],
            "" if p.get("acc") is None else p["acc"],
            1 if p.get("valid", True) else 0,
            1 if p.get("gap", False) else 0,
            p.get("sid", ""),
            p.get("sn", ""),
            p.get("crs", ""),
        ])

    # 扇区 sheet
    ws_sector = wb.create_sheet(_SHEET_SECTOR)
    ws_sector.append(_SECTOR_HEADER)
    for s in sectors:
        ws_sector.append([
            s.get("name", ""),
            s.get("lon", ""),
            s.get("lat", ""),
            s.get("azimuth", ""),
            s.get("angle", ""),
            s.get("radius_m", ""),
        ])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _row_to_favorite(row: list) -> dict | None:
    """把收藏 sheet 的一行转成收藏字典；非法行返回 None。"""
    try:
        lon = float(row[2])
        lat = float(row[3])
    except (IndexError, TypeError, ValueError):
        return None

    def _num(i: int) -> float | None:
        try:
            v = row[i]
            return float(v) if v not in (None, "") else None
        except (IndexError, ValueError, TypeError):
            return None

    return {
        "t": (row[1] if len(row) > 1 else "") or None,
        "lon": lon,
        "lat": lat,
        "rsrp": _num(4),
        "sinr": _num(5),
        "pci": int(_num(6)) if _num(6) is not None else None,
        "dist_m": _num(7),
        "note": (row[8] if len(row) > 8 else "") or "",
    }


def _row_to_sector(row: list) -> dict | None:
    """把扇区 sheet 的一行转成扇区字典；非法行返回 None。"""
    try:
        lon = float(row[1])
        lat = float(row[2])
        azimuth = float(row[3])
        angle = float(row[4])
        radius_m = float(row[5])
    except (IndexError, TypeError, ValueError):
        return None
    return {
        "name": (row[0] if len(row) > 0 else "") or "",
        "lon": lon,
        "lat": lat,
        "azimuth": azimuth,
        "angle": angle,
        "radius_m": radius_m,
    }


def _row_to_track(row: list, header: list[str]) -> dict | None:
    """把轨迹 sheet 的一行按表头映射成 wire 格式点；非法行返回 None。"""
    rec = dict(zip(header, row))
    try:
        lon = float(rec.get("longitude"))
        lat = float(rec.get("latitude"))
    except (KeyError, TypeError, ValueError):
        return None

    def _num(key: str) -> float | None:
        v = rec.get(key)
        if v in (None, ""):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    return {
        "t": str(rec.get("timestamp") or "").strip(),
        "lon": lon,
        "lat": lat,
        "alt": _num("altitude"),
        "pci": int(_num("pci")) if _num("pci") is not None else None,
        "freq": str(rec.get("freq") or "").strip() or None,
        "rsrp": _num("rsrp"),
        "sinr": _num("sinr"),
        "rsrq": _num("rsrq"),
        "rssi": _num("rssi"),
        "acc": _num("accuracy_m"),
        "valid": str(rec.get("valid") or "1").strip() not in ("0", "false", "False"),
        "gap": str(rec.get("gap") or "0").strip() in ("1", "true", "True"),
        "sid": str(rec.get("session_id") or "").strip() or "imported",
        "sn": str(rec.get("device_sn") or "").strip() or "imported",
        "crs": str(rec.get("crs") or "").strip() or "wgs84",
    }


def _parse_workbook(data: bytes) -> tuple[list[dict], list[dict], list[dict]]:
    """解析 xlsx 字节流，返回 (favorites, track_points, sectors)。"""
    if load_workbook is None:
        raise RuntimeError("缺少 openpyxl 依赖，无法解析 Excel 文件")

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    favs: list[dict] = []
    tracks: list[dict] = []
    sectors: list[dict] = []

    for ws in wb.worksheets:
        title = ws.title.strip()
        rows = ws.iter_rows(values_only=True)
        try:
            header = next(rows)
        except StopIteration:
            continue
        if title == _SHEET_FAV:
            for row in rows:
                if row is None:
                    continue
                f = _row_to_favorite(list(row))
                if f:
                    favs.append(f)
        elif title == _SHEET_TRACK:
            hdr = [str(h) if h is not None else "" for h in header]
            for row in rows:
                if row is None:
                    continue
                p = _row_to_track(list(row), hdr)
                if p:
                    tracks.append(p)
        elif title == _SHEET_SECTOR:
            for row in rows:
                if row is None:
                    continue
                s = _row_to_sector(list(row))
                if s:
                    sectors.append(s)
    return favs, tracks, sectors


async def _collect_backup_data(repo, collector) -> bytes:
    """读取收藏/轨迹/扇区并组装成 xlsx 字节流，供导出接口复用。"""
    try:
        await collector.flush_pending()
        favs = await repo.list_favorites()
        # 轨迹：只导出当前路测会话（当前页面正在展示）的轨迹点，
        # 避免把历史所有会话的数据一起带出。
        session_id = ""
        get_session = getattr(collector, "current_session", None)
        if callable(get_session):
            session_id = str(get_session().get("id") or "")
        tracks = await repo.recent(limit=1_000_000, session_id=session_id or None)
        sectors = await repo.list_sectors()
    except Exception as exc:  # noqa: BLE001 - 导出失败应给出可诊断信息
        logger.exception("统一导出失败：读取数据时异常")
        raise HTTPException(status_code=500, detail=f"读取数据失败：{exc}") from exc

    try:
        return _build_workbook(favs, tracks, sectors)
    except Exception as exc:  # noqa: BLE001
        logger.exception("统一导出失败：组装 xlsx 时异常")
        raise HTTPException(status_code=500, detail=f"生成 Excel 失败：{exc}") from exc


@router.get("/export.xlsx", summary="统一导出收藏/轨迹/扇区为 xlsx")
async def export_xlsx(
    repo: RepoDep,
    collector: CollectorDep,
) -> Response:
    """把收藏、轨迹、扇区合并导出为一个 xlsx（三个 sheet）。"""
    data = await _collect_backup_data(repo, collector)
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="cpe_backup.xlsx"'},
    )


@router.post("/export-path", summary="按本地路径直接导出统一 xlsx（桌面窗口模式）")
async def export_xlsx_by_path(
    req: ImportPathRequest,
    repo: RepoDep,
    collector: CollectorDep,
) -> dict:
    """把统一 xlsx 直接写到前端选定的本地路径。

    桌面窗口（WebKitGTK）上 JS 处理二进制 blob/base64 不可靠（栈溢出、
    大字符串桥接截断等），这里改为后端直接落盘，前端只负责弹「另存为」
    拿路径。与收藏的 import-path 对称。
    """
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少保存路径")

    data = await _collect_backup_data(repo, collector)
    try:
        Path(path).write_bytes(data)
    except OSError as exc:
        logger.exception("统一导出：写入文件失败")
        raise HTTPException(status_code=500, detail=f"写入文件失败：{exc}") from exc

    return {"ok": True, "path": path}


@router.post("/import", summary="导入统一 xlsx 备份")
async def import_xlsx(
    repo: RepoDep,
    file: UploadFile = File(description="统一导出的 xlsx 文件"),
) -> dict:
    """解析上传的 xlsx，还原收藏与扇区，返回轨迹点供前端渲染。"""
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="文件为空")
    favs, tracks, sectors = _parse_workbook(raw)

    # 收藏落库（追加）
    for f in favs:
        await repo.add_favorite(f)
    # 扇区整体替换（文件里有多少就还原成多少）
    if sectors:
        await repo.replace_sectors(sectors)

    return {
        "favorites": len(favs),
        "tracks": tracks,
        "track_count": len(tracks),
        "sectors": sectors,
        "sector_count": len(sectors),
    }


@router.post("/import-path", summary="按本地路径导入统一 xlsx 备份")
async def import_xlsx_by_path(
    req: ImportPathRequest,
    repo: RepoDep,
) -> dict:
    """按本地绝对路径解析 xlsx 并还原（桌面窗口模式）。"""
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少文件路径")
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取文件：{exc}") from exc
    if not raw:
        raise HTTPException(status_code=400, detail="文件为空")

    favs, tracks, sectors = _parse_workbook(raw)
    for f in favs:
        await repo.add_favorite(f)
    if sectors:
        await repo.replace_sectors(sectors)

    return {
        "favorites": len(favs),
        "tracks": tracks,
        "track_count": len(tracks),
        "sectors": sectors,
        "sector_count": len(sectors),
    }
