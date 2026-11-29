"""历史数据查询与导入导出。"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.dependencies import CollectorDep, RepoDep, SettingsDep
from app.models.track import CSV_HEADER
from app.repositories.csv_repo import CSVRepository
from app.schemas.api import HistoryResponse


class ImportPathRequest(BaseModel):
    """按本地路径导入 CSV 的请求体（桌面窗口模式，绕过 <input type="file">）。"""

    path: str = Field(description="CSV 文件的本地绝对路径")

router = APIRouter(prefix="/data", tags=["data"])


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


@router.post("/import", response_model=HistoryResponse, summary="导入 CSV 轨迹")
async def import_csv(file: UploadFile = File(description="CSV 文件")) -> HistoryResponse:
    """解析上传的 CSV 并返回轨迹点，供前端直接渲染。

    只做解析不落库——导入通常是为了复盘查看，不该污染实采数据。

    Args:
        file: 上传的 CSV 文件

    Returns:
        解析出的轨迹点。

    Raises:
        HTTPException: 文件为空或编码无法识别。
    """
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="文件为空")

    text: str | None = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise HTTPException(status_code=400, detail="无法识别文件编码")

    points = CSVRepository.parse(text)
    if not points:
        raise HTTPException(status_code=400, detail="未解析到有效数据（检查列名是否匹配）")

    return HistoryResponse(total=len(points), points=points)


@router.post("/import-path", response_model=HistoryResponse, summary="按本地路径导入 CSV 轨迹")
async def import_csv_by_path(req: ImportPathRequest) -> HistoryResponse:
    """按本地绝对路径解析 CSV 并返回轨迹点，供桌面窗口模式导入。

    WebKitGTK 后端不支持 <input type="file"> 触发文件选择框，桌面窗口下
    前端改用 pywebview 的 OPEN_DIALOG 拿到路径后调用本接口，直接读本地文件。
    解析逻辑与 /import 一致，只解析不落库。
    """
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少文件路径")

    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取文件：{exc}") from exc
    if not raw:
        raise HTTPException(status_code=400, detail="文件为空")

    text: str | None = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise HTTPException(status_code=400, detail="无法识别文件编码")

    points = CSVRepository.parse(text)
    if not points:
        raise HTTPException(status_code=400, detail="未解析到有效数据（检查列名是否匹配）")

    return HistoryResponse(total=len(points), points=points)
