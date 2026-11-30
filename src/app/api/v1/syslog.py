"""日志诊断工作区 API。"""

from __future__ import annotations

import asyncio
import csv
import io
import socket
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.dependencies import (
    SettingsDep,
    SyslogBackfillDep,
    SyslogImporterDep,
    SyslogReceiverDep,
    SyslogStorageDep,
    SyslogStoreDep,
)
from app.config import Settings
from app.services.syslog_device import CPEWebClient, CPEWebError, local_ip_for
from app.utils.crypto import encrypt_password

router = APIRouter(prefix="/syslog", tags=["syslog"])


class BookmarkRequest(BaseModel):
    """新增收藏。"""

    event_id: int = Field(gt=0)
    note: str = ""


class ImportPathRequest(BaseModel):
    """按本地路径导入 syslog 的请求体（桌面窗口模式，绕过 <input type="file">）。"""

    path: str = Field(description="syslog 文件（.tar.gz/.tgz/.log/.txt）的本地绝对路径")


class BookmarkNote(BaseModel):
    """修改收藏备注。"""

    note: str = ""


class LiveStartRequest(BaseModel):
    """启动实时监听。"""

    bind_ip: str = Field(default="0.0.0.0", description="本机监听 IP")
    port: int = Field(default=5515, ge=1, le=65535, description="UDP/TCP 端口")
    name: str = Field(default="", description="批次名称，可空")


class AutoConfigRequest(BaseModel):
    """自动配置 CPE 远程日志。"""

    host: str = Field(default="", description="CPE IP；空则用路测页配置")
    username: str = Field(default="", description="CPE 账号；空则用路测页配置")
    password: str = Field(default="", description="CPE 明文密码；空则用已保存密文")
    bind_ip: str = Field(default="0.0.0.0", description="本机监听 IP；0.0.0.0 时自动解析")
    server_ip: str = Field(
        default="", description="写到 CPE 的日志服务器 IP；空则自动解析本机地址"
    )
    port: int = Field(default=5515, ge=1, le=65535, description="写入 CPE 的端口")
    protocol: str = Field(default="UDP", description="UDP 或 TCP")


class BackfillStartRequest(BaseModel):
    """启动 HTTP 补漏。"""

    host: str = Field(default="", description="CPE IP")
    username: str = Field(default="", description="CPE 账号")
    password: str = Field(default="", description="CPE 明文密码；空则用已保存密文")
    interval: int = Field(default=30, ge=5, le=3600, description="拉取间隔（秒）")
    batch_id: int | None = Field(default=None, description="并入哪个批次；空则新建")


class StorageRequest(BaseModel):
    """自定义日志库目录。"""

    path: str = Field(description="新目录，必须可写")


class ExportPathRequest(BaseModel):
    """按本地路径导出日志批次（桌面窗口模式）。"""

    path: str = Field(description="导出文件的本地绝对路径")
    format: str = Field(default="txt", description="txt 或 xlsx")


# openpyxl 用于日志 xlsx 导出；缺包时降级为友好报错。
try:
    from openpyxl import Workbook
except ImportError:  # noqa: BLE001
    Workbook = None  # type: ignore[assignment]

_EXPORT_HEADER = ["时间", "主机", "级别", "进程", "方向", "AT命令", "消息", "来源"]


def _export_txt(events: list[dict]) -> str:
    """把日志批次序列化成可读的 txt 文本。

    每行：时间 主机 [级别] [进程] 消息。与 syslog 原始形态接近，
    可直接用文本工具打开，也便于再次导入（若按日志格式解析）。
    """
    lines: list[str] = []
    for e in events:
        ts = e.get("ts") or ""
        host = e.get("host") or ""
        level = (e.get("level") or "").upper()
        proc = e.get("proc") or ""
        direction = e.get("direction") or ""
        at_cmd = e.get("at_cmd") or ""
        message = (e.get("message") or "").replace("\n", " ").strip()

        segs = [ts, host]
        if level:
            segs.append(f"[{level}]")
        if proc:
            segs.append(f"{proc}:")
        if direction == "W" and at_cmd:
            segs.append(f"AT> {at_cmd}")
        elif direction == "R" and at_cmd:
            segs.append(f"AT< {at_cmd}")
        segs.append(message)
        lines.append(" ".join(x for x in segs if x))
    return "\n".join(lines) + ("\n" if lines else "")


def _export_xlsx(events: list[dict]) -> bytes:
    """把日志批次序列化成单 sheet 的 xlsx 字节流。"""
    if Workbook is None:
        raise RuntimeError("缺少 openpyxl 依赖，无法生成 Excel 文件")
    wb = Workbook()
    ws = wb.active
    ws.title = "日志"
    ws.append(_EXPORT_HEADER)
    for e in events:
        ws.append([
            e.get("ts") or "",
            e.get("host") or "",
            e.get("level") or "",
            e.get("proc") or "",
            e.get("direction") or "",
            e.get("at_cmd") or "",
            e.get("message") or "",
            e.get("source") or "",
        ])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.get("/status", summary="日志工作区状态")
async def status(
    store: SyslogStoreDep,
    receiver: SyslogReceiverDep,
    backfill: SyslogBackfillDep,
) -> dict:
    """返回当前日志库状态；实时接收在后续版本接入。"""
    batches = await asyncio.to_thread(store.list_batches)
    live = receiver.status()
    return {
        "ok": True,
        "live": bool(live.get("running")),
        "message": "支持离线导入与 UDP/TCP 实时接收",
        "batches": len(batches),
        "receiver": live,
        "backfill": backfill.status(),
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


def _resolve_credentials(
    settings: Settings,
    host: str,
    username: str,
    password: str,
) -> tuple[str, str, str]:
    """合并请求参数和路测页已保存的 CPE 凭据。"""
    use_host = (host or settings.cpe_host).strip()
    use_user = (username or settings.cpe_username or "admin").strip() or "admin"
    if password:
        try:
            use_pass = encrypt_password(password)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    else:
        use_pass = settings.cpe_password_enc.strip()
    if not use_pass:
        raise HTTPException(
            status_code=400,
            detail="还没有 CPE 密码，请填一次设备登录密码（会按设备登录页规则加密）",
        )
    return use_host, use_user, use_pass


@router.post("/live/autoconfig", summary="自动配置 CPE 远程日志")
async def live_autoconfig(
    req: AutoConfigRequest,
    settings: SettingsDep,
) -> dict:
    """登录 CPE，把远程日志改成本机 ``IP:端口`` 并回读确认。

    对应原版 ``point_device_to_us``：页面没有端口字段时，仍可把
    ``IP:5515`` 写进后端保存接口。
    """
    host, user, password_enc = _resolve_credentials(
        settings, req.host, req.username, req.password
    )
    bind_ip = (req.bind_ip or "0.0.0.0").strip()
    server = (req.server_ip or "").strip()
    if not server or server == "0.0.0.0":
        server = bind_ip
        if not server or server == "0.0.0.0":
            server = local_ip_for(host)
    if not server:
        raise HTTPException(
            status_code=400,
            detail=f"无法确定本机到 CPE {host} 的网卡地址，请手动指定监听 IP",
        )
    protocol = (req.protocol or "UDP").upper()
    if protocol not in ("UDP", "TCP"):
        raise HTTPException(status_code=400, detail="协议只能是 UDP 或 TCP")

    def _do() -> dict:
        client = CPEWebClient(host, user, password_enc)
        client.login()
        return client.point_remote_log(server, req.port, protocol)

    try:
        result = await asyncio.to_thread(_do)
    except CPEWebError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"自动配置失败：{e}") from e
    return {
        "ok": bool(result.get("ok")),
        "host": host,
        "server": server,
        "port": req.port,
        "protocol": protocol,
        **result,
    }


@router.get("/backfill/status", summary="HTTP 补漏状态")
async def backfill_status(backfill: SyslogBackfillDep) -> dict:
    """返回 HTTP 拉取状态。"""
    return {"ok": True, **backfill.status()}


@router.post("/backfill/start", summary="启动 HTTP 补漏")
async def backfill_start(
    req: BackfillStartRequest,
    settings: SettingsDep,
    backfill: SyslogBackfillDep,
) -> dict:
    """通过 ``/goform/down?filetype=sys_log`` 定时增量拉取日志。"""
    if backfill.status().get("running"):
        raise HTTPException(status_code=409, detail="HTTP 补漏已在运行")
    host, user, password_enc = _resolve_credentials(
        settings, req.host, req.username, req.password
    )
    try:
        batch_id = await asyncio.to_thread(
            backfill.start,
            host,
            user,
            password_enc,
            req.interval,
            req.batch_id,
        )
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"ok": True, "batch_id": batch_id, "status": backfill.status()}


@router.post("/backfill/stop", summary="停止 HTTP 补漏")
async def backfill_stop(backfill: SyslogBackfillDep) -> dict:
    """停止 HTTP 拉取；已入库日志保留。"""
    await asyncio.to_thread(backfill.stop)
    return {"ok": True, "status": backfill.status()}


@router.get("/storage", summary="日志存储目录")
async def storage_info(
    store: SyslogStoreDep,
    storage: SyslogStorageDep,
) -> dict:
    """返回当前日志库目录和默认目录。"""
    current = storage.current_dir()
    return {
        "ok": True,
        "dir": str(current),
        "default_dir": str(storage.default_dir),
        "db_path": str(store.db_path),
    }


@router.post("/storage", summary="设置日志存储目录")
async def storage_set(
    req: StorageRequest,
    store: SyslogStoreDep,
    storage: SyslogStorageDep,
) -> dict:
    """保存新目录，并把当前数据库备份过去（目标不存在时）。"""
    raw = (req.path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="目录不能为空")
    try:
        new_dir = await asyncio.to_thread(storage.set_dir, raw)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(e)) from e
    target_db = new_dir / "syslog.db"
    copied = await asyncio.to_thread(store.backup_to, target_db)
    return {
        "ok": True,
        "dir": str(new_dir),
        "default_dir": str(storage.default_dir),
        "db_path": str(target_db),
        "copied": bool(copied),
        "restart_required": str(new_dir) != str(store.db_path.parent),
        "message": (
            f"已备份当前日志库到 {target_db}，重启软件后生效"
            if copied else f"目标已有日志库 {target_db}，重启软件后使用该库"
        ),
    }


@router.post("/storage/reset", summary="恢复默认日志目录")
async def storage_reset(storage: SyslogStorageDep) -> dict:
    """删除自定义目录配置；重启后回默认目录。"""
    default = await asyncio.to_thread(storage.reset)
    return {
        "ok": True,
        "dir": str(default),
        "restart_required": True,
        "message": "已恢复默认目录，重启软件后生效",
    }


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


@router.post("/import-path", summary="按本地路径导入 syslog 压缩包或日志文件")
async def import_logs_by_path(
    req: ImportPathRequest,
    importer: SyslogImporterDep,
) -> dict:
    """按本地绝对路径导入，供桌面窗口模式使用。

    WebKitGTK 后端不支持 <input type="file"> 触发文件选择框，桌面窗口下
    前端改用 pywebview 的 OPEN_DIALOG 拿到路径后调用本接口，直接读本地文件。
    cleanup=False：这是用户自己选的文件，不能导入后删除。
    """
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少文件路径")

    source = Path(path)
    if not source.is_file():
        raise HTTPException(status_code=400, detail=f"文件不存在：{path}")

    batch_id = importer.start_import(source, source.name, cleanup=False)
    return {"ok": True, "batch_id": batch_id, "name": source.name}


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
async def delete_batch(
    batch_id: int,
    store: SyslogStoreDep,
    receiver: SyslogReceiverDep,
    backfill: SyslogBackfillDep,
) -> dict:
    """删除批次及其日志、指标、AT、收藏。

    删除前先停止绑定在该批次上的实时监听 / HTTP 补漏，避免 receiver
    继续往一个已不存在的批次写孤儿日志（那样会导致前端再也看不到日志）。
    """
    if await asyncio.to_thread(store.get_batch, batch_id) is None:
        raise HTTPException(status_code=404, detail="批次不存在")

    stopped_live = False
    if receiver.status().get("running") and receiver.status().get("batch_id") == batch_id:
        await asyncio.to_thread(receiver.stop)
        stopped_live = True
    stopped_backfill = False
    if (
        backfill.status().get("running")
        and backfill.status().get("batch_id") == batch_id
    ):
        await asyncio.to_thread(backfill.stop)
        stopped_backfill = True

    await asyncio.to_thread(store.delete_batch, batch_id)
    return {
        "ok": True,
        "stopped_live": stopped_live,
        "stopped_backfill": stopped_backfill,
    }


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


@router.get("/batches/{batch_id}/export", summary="导出日志批次（txt/xlsx 下载）")
async def export_batch(
    batch_id: int,
    store: SyslogStoreDep,
    format: str = Query(default="txt", description="txt 或 xlsx"),
) -> Response:
    """把某个批次的全部日志导出为 txt（默认）或 xlsx，供浏览器直接下载。

    日志本就存在 SQLite 里，这里把它还原成可读文本，便于离线归档、
    分享或二次分析，不再只能整个 syslog.db 搬走。
    """
    if await asyncio.to_thread(store.get_batch, batch_id) is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    events = await asyncio.to_thread(store.export_events, batch_id)

    fmt = (format or "txt").strip().lower()
    if fmt == "xlsx":
        try:
            data = await asyncio.to_thread(_export_xlsx, events)
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"syslog_batch_{batch_id}.xlsx"
    else:
        data = await asyncio.to_thread(_export_txt, events)
        data = data.encode("utf-8-sig")
        media = "text/plain; charset=utf-8"
        filename = f"syslog_batch_{batch_id}.txt"

    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/batches/{batch_id}/export-path", summary="按本地路径导出日志批次（桌面窗口模式）")
async def export_batch_by_path(
    batch_id: int,
    req: ExportPathRequest,
    store: SyslogStoreDep,
) -> dict:
    """把批次日志写到前端选定的本地路径（桌面窗口模式）。

    桌面窗口（WebKitGTK）的 JS 处理二进制/下载不可靠，这里由后端直接
    落盘，前端只负责弹「另存为」拿路径，与路测数据的 export-path 对称。
    """
    if await asyncio.to_thread(store.get_batch, batch_id) is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少保存路径")

    events = await asyncio.to_thread(store.export_events, batch_id)
    fmt = (req.format or "txt").strip().lower()
    try:
        if fmt == "xlsx":
            data = await asyncio.to_thread(_export_xlsx, events)
        else:
            data = (await asyncio.to_thread(_export_txt, events)).encode("utf-8-sig")
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        Path(path).write_bytes(data)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"写入文件失败：{exc}") from exc

    return {"ok": True, "path": path, "format": fmt, "total": len(events)}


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
