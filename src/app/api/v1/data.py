"""历史数据查询与导入导出。"""

from __future__ import annotations

import csv
import io
import logging
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from app.dependencies import CollectorDep, RepoDep, SettingsDep
from app.models.track import CSV_HEADER
from app.repositories.csv_repo import CSVRepository
from app.schemas.api import HistoryResponse

# openpyxl 用于轨迹的 xlsx 导入导出；缺包时降级为友好报错。
try:
    from openpyxl import Workbook, load_workbook
except ImportError:  # noqa: BLE001
    Workbook = None  # type: ignore[assignment]
    load_workbook = None  # type: ignore[assignment]


class ImportPathRequest(BaseModel):
    """按本地路径导入轨迹的请求体（桌面窗口模式，绕过 <input type="file">）。"""

    path: str = Field(description="文件（CSV 或 xlsx）的本地绝对路径")


class ExportRequest(BaseModel):
    """按前端「当前地图上的点」导出轨迹的请求体。"""

    format: str = "xlsx"
    points: list[dict] = []


class ExportPathRequest(BaseModel):
    """桌面窗口模式按本地路径导出轨迹的请求体。"""

    path: str
    format: str = "xlsx"
    points: list[dict] = []


router = APIRouter(prefix="/data", tags=["data"])

logger = logging.getLogger(__name__)


@router.get("/history", response_model=HistoryResponse, summary="查询历史轨迹")
async def history(
    repo: RepoDep,
    settings: SettingsDep,
    limit: int = Query(default=0, ge=0, le=100_000, description="返回条数，0 用配置默认值"),
    minutes: int = Query(default=0, ge=0, description="只取最近 N 分钟，0 不限"),
    device_sn: str | None = Query(default=None, description="按设备序列号过滤"),
    session_id: str | None = Query(default=None, description="按路测会话过滤"),
) -> HistoryResponse:
    """查询历史轨迹点，用于页面刷新后恢复现场。

    Args:
        repo: SQLite 仓储
        settings: 全局配置
        limit: 条数上限
        minutes: 时间窗口（分钟）
        device_sn: 设备过滤
        session_id: 会话过滤

    Returns:
        时间升序的轨迹点集合。
    """
    n = limit or settings.history_limit
    since = datetime.now() - timedelta(minutes=minutes) if minutes else None
    points = await repo.recent(n, device_sn=device_sn, since=since, session_id=session_id)
    return HistoryResponse(total=len(points), points=points)


@router.get("/export.csv", summary="导出轨迹为 CSV")
async def export_csv(
    repo: RepoDep,
    collector: CollectorDep,
    limit: int = Query(default=100_000, ge=1, le=1_000_000),
    minutes: int = Query(default=0, ge=0),
    session_id: str | None = Query(default=None, description="按路测会话导出"),
) -> StreamingResponse:
    """把历史轨迹导出为 CSV 下载。

    列顺序与旧版一致，导出的文件可被旧版程序直接读取。

    Args:
        repo: SQLite 仓储
        collector: 采集调度器（导出前先冲刷未落盘点）
        limit: 条数上限
        minutes: 时间窗口（分钟）
        session_id: 会话 ID；指定时导出该会话的全部点

    Returns:
        CSV 流式响应。
    """
    since = datetime.now() - timedelta(minutes=minutes) if minutes else None
    # 导出前把队列里的点刷进 DB，保证“每个节点”都在文件里
    await collector.flush_pending()
    if session_id:
        points = await repo.all_for_session(session_id)
    else:
        points = await repo.recent(limit, since=since)

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEADER)
    for p in points:
        w.writerow(_csv_row(p))
    buf.seek(0)

    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    suffix = f"_{session_id}" if session_id else ""
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="track_export{suffix}_{stamp}.csv"'
        },
    )


def _csv_row(p: dict[str, object]) -> list[object]:
    """把 wire 字典按 CSV_HEADER 顺序转成一行。"""
    return [
        p.get("t", ""),
        p.get("lon") if p.get("lon") is not None else "",
        p.get("lat") if p.get("lat") is not None else "",
        p.get("alt") if p.get("alt") is not None else "",
        p.get("pci") if p.get("pci") is not None else "",
        p.get("freq") or "",
        p.get("rsrp") if p.get("rsrp") is not None else "",
        p.get("sinr") if p.get("sinr") is not None else "",
        p.get("rsrq") if p.get("rsrq") is not None else "",
        p.get("rssi") if p.get("rssi") is not None else "",
        p.get("acc") if p.get("acc") is not None else "",
        1 if p.get("valid", True) else 0,
        1 if p.get("gap", False) else 0,
        p.get("sid", ""),
        p.get("sn") if p.get("sn") is not None else "",
        p.get("crs") if p.get("crs") is not None else "",
    ]


def _build_track_csv(points: list[dict]) -> str:
    """把轨迹点列表组装成 CSV 文本（列序与 CSV_HEADER 一致）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_HEADER)
    for p in points:
        w.writerow(_csv_row(p))
    return buf.getvalue()


def _build_track_xlsx(points: list[dict]) -> bytes:
    """把轨迹点列表组装成单 sheet 的 xlsx 字节流。"""
    if Workbook is None:
        raise RuntimeError("缺少 openpyxl 依赖，无法生成 Excel 文件")
    wb = Workbook()
    ws = wb.active
    ws.title = "轨迹"
    ws.append(list(CSV_HEADER))
    for p in points:
        ws.append(_csv_row(p))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _parse_track_xlsx(data: bytes) -> list[dict]:
    """解析轨迹 xlsx，返回 wire 格式点列表。"""
    if load_workbook is None:
        raise RuntimeError("缺少 openpyxl 依赖，无法解析 Excel 文件")
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    try:
        header = [str(h) if h is not None else "" for h in next(rows)]
    except StopIteration:
        return []

    points: list[dict] = []
    for row in rows:
        if row is None:
            continue
        rec = dict(zip(header, row))
        try:
            lon = float(rec.get("longitude"))
            lat = float(rec.get("latitude"))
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

        points.append({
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
        })
    return points


def _parse_track_bytes(data: bytes) -> list[dict]:
    """按文件内容自动识别 csv / xlsx 并解析为轨迹点列表。"""
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if data[:2] == b"PK":
        return _parse_track_xlsx(data)

    text: str | None = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise HTTPException(status_code=400, detail="无法识别文件编码")
    points = CSVRepository.parse(text)
    if not points:
        raise HTTPException(status_code=400, detail="未解析到有效数据（检查列名是否匹配）")
    return points


@router.post("/import", response_model=HistoryResponse, summary="导入轨迹（自动识别 CSV/xlsx）")
async def import_track(file: UploadFile = File(description="CSV 或 xlsx 文件")) -> HistoryResponse:
    """解析上传的轨迹文件并返回轨迹点，供前端直接渲染。

    按文件内容自动识别 CSV / xlsx。只做解析不落库——导入通常是为了复盘查看，
    不该污染实采数据。
    """
    raw = await file.read()
    points = _parse_track_bytes(raw)
    if not points:
        raise HTTPException(status_code=400, detail="未解析到有效数据（检查列名是否匹配）")
    return HistoryResponse(total=len(points), points=points)


@router.post("/import-path", response_model=HistoryResponse, summary="按本地路径导入轨迹（自动识别 CSV/xlsx）")
async def import_track_by_path(req: ImportPathRequest) -> HistoryResponse:
    """按本地绝对路径解析轨迹文件并返回轨迹点，供桌面窗口模式导入。

    WebKitGTK 后端不支持 <input type="file"> 触发文件选择框，桌面窗口下
    前端改用 pywebview 的 OPEN_DIALOG 拿到路径后调用本接口，直接读本地文件。
    解析逻辑与 /import 一致，自动识别 CSV / xlsx，只解析不落库。
    """
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少文件路径")

    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取文件：{exc}") from exc

    points = _parse_track_bytes(raw)
    if not points:
        raise HTTPException(status_code=400, detail="未解析到有效数据（检查列名是否匹配）")
    return HistoryResponse(total=len(points), points=points)


@router.post("/export", summary="导出轨迹（前端传当前页面点，xlsx/csv）")
async def export_track(req: ExportRequest) -> Response:
    """把前端「当前地图上正在显示」的轨迹点导出为 xlsx（默认）或 csv。

    数据由前端通过请求体传上来，保证导出内容与页面可见内容一致。
    """
    fmt = (req.format or "xlsx").strip().lower()
    try:
        if fmt == "csv":
            data = _build_track_csv(req.points).encode("utf-8-sig")
            media = "text/csv; charset=utf-8"
            filename = "track_export.csv"
        else:
            data = _build_track_xlsx(req.points)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            filename = "track_export.xlsx"
    except Exception as exc:  # noqa: BLE001
        logger.exception("轨迹导出失败")
        raise HTTPException(status_code=500, detail=f"生成文件失败：{exc}") from exc

    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/export-path", summary="按本地路径导出轨迹（桌面窗口模式，xlsx/csv）")
async def export_track_by_path(req: ExportPathRequest) -> dict:
    """把前端「当前地图上的轨迹点」直接写到选定路径（xlsx/csv）。"""
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少保存路径")

    fmt = (req.format or "xlsx").strip().lower()
    try:
        if fmt == "csv":
            data = _build_track_csv(req.points).encode("utf-8-sig")
        else:
            data = _build_track_xlsx(req.points)
    except Exception as exc:  # noqa: BLE001
        logger.exception("轨迹导出失败")
        raise HTTPException(status_code=500, detail=f"生成文件失败：{exc}") from exc

    try:
        Path(path).write_bytes(data)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"写入文件失败：{exc}") from exc

    return {"ok": True, "path": path, "format": fmt, "total": len(req.points)}
