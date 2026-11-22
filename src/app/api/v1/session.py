"""路测会话接口。

一次“开始路测 → 结束路测”对应一个 session_id。采集点、CSV 文件和历史
查询都带这个 ID，避免模拟数据、真实设备和不同日期混在一起。
"""

from __future__ import annotations

from fastapi import APIRouter

from app.dependencies import CollectorDep
from app.schemas.api import SessionInfo, SessionStartRequest

router = APIRouter(prefix="/session", tags=["session"])


@router.get("/current", response_model=SessionInfo, summary="当前路测会话")
async def current_session(collector: CollectorDep) -> SessionInfo:
    """返回当前会话状态。"""
    return SessionInfo(**collector.current_session())


@router.post("/start", response_model=SessionInfo, summary="开始一次新路测")
async def start_session(
    collector: CollectorDep, body: SessionStartRequest | None = None
) -> SessionInfo:
    """开始新会话，并恢复采集。"""
    return SessionInfo(**await collector.start_session(body.name if body else ""))


@router.post("/stop", response_model=SessionInfo, summary="结束当前路测")
async def stop_session(collector: CollectorDep) -> SessionInfo:
    """结束当前会话，并暂停采集。"""
    return SessionInfo(**await collector.stop_session())
