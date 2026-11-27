"""日志诊断工作区 API。"""

from __future__ import annotations

import asyncio
import socket
import uuid
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from app.dependencies import SyslogImporterDep, SyslogReceiverDep, SyslogStoreDep

router = APIRouter(prefix="/syslog", tags=["syslog"])


class BookmarkRequest(BaseModel):
    """新增收藏。"""

    event_id: int = Field(gt=0)
    note: str = ""


class BookmarkNote(BaseModel):
    """修改收藏备注。"""

    note: str = ""


class LiveStartRequest(BaseModel):
    """启动实时监听。"""

    bind_ip: str = Field(default="0.0.0.0", description="本机监听 IP")
    port: int = Field(default=5515, ge=1, le=65535, description="UDP/TCP 端口")
    name: str = Field(default="", description="批次名称，可空")


@router.get("/status", summary="日志工作区状态")
async def status(store: SyslogStoreDep, receiver: SyslogReceiverDep) -> dict:
    """返回当前日志库状态；实时接收在后续版本接入。"""
    batches = await asyncio.to_thread(store.list_batches)
    live = receiver.status()
    return {
        "ok": True,
        "live": bool(live.get("running")),
        "message": "支持离线导入与 UDP/TCP 实时接收",
        "batches": len(batches),
        "receiver": live,
    }


@router.get("/interfaces", summary="本机可监听地址")
async def interfaces() -> dict:
    """枚举本机 IPv4 地址，供后续实时接收选择监听 IP。"""
    addresses: set[str] = {"127.0.0.1"}
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.add(item[4][0])
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            addresses.add(ip)
    except OSError:
        pass
    try:
        for item in socket.getaddrinfo("localhost", None, socket.AF_INET):
            addresses.add(item[4][0])
    except OSError:
        pass
    return {
        "ok": True,
        "addresses": ["0.0.0.0"] + sorted(addresses),
        "default_port": 5515,
    }


@router.get("/live/status", summary="实时监听状态")
async def live_status(receiver: SyslogReceiverDep) -> dict:
    """返回 UDP/TCP 监听状态、收包数和当前批次。"""
    return {"ok": True, **receiver.status()}


@router.post("/live/start", summary="开始实时监听")
async def live_start(
    req: LiveStartRequest,
    receiver: SyslogReceiverDep,
) -> dict:
    """绑定本机 IP/端口，创建实时批次并开始收包。"""
    if receiver.status().get("running"):
        raise HTTPException(status_code=409, detail="实时接收已在运行，请先停止")
    try:
        batch_id = await asyncio.to_thread(
            receiver.start, req.bind_ip, req.port, req.name
        )
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"ok": True, "batch_id": batch_id, "status": receiver.status()}


@router.post("/live/stop", summary="停止实时监听")
async def live_stop(receiver: SyslogReceiverDep) -> dict:
    """停止收包；已收到的日志保留在当前批次里。"""
    await asyncio.to_thread(receiver.stop)
    return {"ok": True, "status": receiver.status()}


@router.post("/import", summary="导入 syslog 压缩包或日志文件")
async def import_logs(
    store: SyslogStoreDep,
    importer: SyslogImporterDep,
    file: UploadFile = File(description="syslog.tar.gz / .tgz / .log / .txt"),
) -> dict:
    """保存上传文件并启动后台导入。

    文件先落到应用数据目录，导入线程完成后自动删除，避免临时文件堆积。
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="缺少文件名")
    suffix = "".join(Path(file.filename).suffixes) or ".log"
    target = importer.base_dir / f"upload-{uuid.uuid4().hex}{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("wb") as fh:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
    except Exception as e:  # noqa: BLE001
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"保存上传文件失败: {e}") from e
    finally:
        await file.close()

    if target.stat().st_size == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="上传文件为空")

    batch_id = importer.start_import(target, file.filename, cleanup=True)
    return {"ok": True, "batch_id": batch_id, "name": file.filename}


@router.get("/batches", summary="日志批次列表")
async def batches(store: SyslogStoreDep) -> dict:
    """返回所有导入批次，新的在前。"""
    return {"ok": True, "batches": await asyncio.to_thread(store.list_batches)}


@router.get("/batches/{batch_id}", summary="单个批次状态")
async def batch(batch_id: int, store: SyslogStoreDep) -> dict:
    """返回批次状态，导入时前端轮询此接口。"""
    row = await asyncio.to_thread(store.get_batch, batch_id)
    if row is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    return {"ok": True, "batch": row}


@router.delete("/batches/{batch_id}", summary="删除批次")
async def delete_batch(batch_id: int, store: SyslogStoreDep) -> dict:
    """删除批次及其日志、指标、AT、收藏。"""
    if await asyncio.to_thread(store.get_batch, batch_id) is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    await asyncio.to_thread(store.delete_batch, batch_id)
    return {"ok": True}


@router.get("/batches/{batch_id}/snapshot", summary="批次完整快照")
async def snapshot(
    batch_id: int,
    store: SyslogStoreDep,
    limit: int = Query(default=30000, ge=100, le=100000),
    at_limit: int = Query(default=5000, ge=100, le=20000),
) -> dict:
    """一次性返回日志、指标、AT、收藏，供工作区首次加载。"""
    data = await asyncio.to_thread(store.snapshot, batch_id, limit, at_limit)
    if not data:
        raise HTTPException(status_code=404, detail="批次不存在")
    return {"ok": True, **data}


@router.get("/batches/{batch_id}/events", summary="分页查询日志")
async def events(
    batch_id: int,
    store: SyslogStoreDep,
    limit: int = Query(default=2000, ge=1, le=50000),
    offset: int = Query(default=0, ge=0),
    level: str = Query(default=""),
    proc: str = Query(default=""),
    q: str = Query(default=""),
) -> dict:
    """按级别/进程/关键字分页查询；快照接口不够用时使用。"""
    if await asyncio.to_thread(store.get_batch, batch_id) is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    data = await asyncio.to_thread(
        store.events, batch_id, limit, offset, level, proc, q
    )
    return {"ok": True, **data}


@router.get("/bookmarks", summary="收藏列表")
async def bookmarks(
    store: SyslogStoreDep,
    batch_id: int | None = Query(default=None),
) -> dict:
    """按批次或全局查询收藏。"""
    return {
        "ok": True,
        "bookmarks": await asyncio.to_thread(store.list_bookmarks, batch_id),
    }


@router.post("/bookmarks", summary="新增收藏")
async def add_bookmark(req: BookmarkRequest, store: SyslogStoreDep) -> dict:
    """收藏一条日志；重复收藏返回已有记录。"""
    row = await asyncio.to_thread(store.add_bookmark, req.event_id, req.note)
    if row is None:
        raise HTTPException(status_code=404, detail="日志不存在")
    return {"ok": True, "bookmark": row}


@router.patch("/bookmarks/{bookmark_id}", summary="修改收藏备注")
async def update_bookmark(
    bookmark_id: int, req: BookmarkNote, store: SyslogStoreDep
) -> dict:
    """更新备注。"""
    row = await asyncio.to_thread(store.update_bookmark, bookmark_id, req.note)
    if row is None:
        raise HTTPException(status_code=404, detail="收藏不存在")
    return {"ok": True, "bookmark": row}


@router.delete("/bookmarks/{bookmark_id}", summary="删除收藏")
async def delete_bookmark(bookmark_id: int, store: SyslogStoreDep) -> dict:
    """取消收藏。"""
    await asyncio.to_thread(store.delete_bookmark, bookmark_id)
    return {"ok": True}


__all__ = ["router"]
