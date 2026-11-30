"""统一导入导出：收藏 / 轨迹 / 扇区 合并到一个 xlsx 的多 sheet 中。

设计要点：
- 导出生成一个 .xlsx，内含三个工作表：收藏（favorites）、轨迹（track）、扇区（sectors）。
- 导入识别各 sheet 并按需还原：收藏落库、扇区整体替换、轨迹仅解析返回前端渲染
  （与既有轨迹导入语义一致——复盘查看，不污染实采数据）。
- 桌面窗口（WebKitGTK）不支持 <input type="file"> 与 <a download>，前端统一走
  系统「另存为 / 打开」对话框 + 本地路径接口，这里提供对应的 path 版本。
"""

from __future__ import annotations

import csv
import io
import logging
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from app.dependencies import RepoDep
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

# 统一备份的 CSV 版：CSV 是单表，无法像 xlsx 那样放三个 sheet，这里用一列
# kind（track / favorite / sector）区分行类型，字段取三者的并集。各行只填
# 自己类型用到的列，其余留空。导入时按 kind 分流还原。
_BACKUP_CSV_HEADER = [
    "kind",
    "timestamp", "longitude", "latitude", "altitude", "pci", "freq",
    "rsrp", "sinr", "rsrq", "rssi", "accuracy_m", "valid", "gap",
    "session_id", "device_sn", "crs",
    "dist_m", "note", "name", "azimuth", "angle", "radius_m",
]


class ImportPathRequest(BaseModel):
    """按本地绝对路径导入统一备份文件的请求体。"""

    path: str


class ExportPathRequest(BaseModel):
    """按本地绝对路径导出统一备份的请求体。

    favorites / tracks / sectors 由前端把「当前地图上正在显示的数据」直接
    传上来（而非后端查数据库），保证导出内容 == 页面可见内容，不残留历史。
    format 决定输出格式（xlsx 默认 / csv），三者任一为空则对应部分只有表头。
    """

    path: str
    format: str = "xlsx"
    favorites: list[dict] = []
    tracks: list[dict] = []
    sectors: list[dict] = []


class ExportDataRequest(BaseModel):
    """浏览器模式导出统一备份的请求体（同 ExportPathRequest，去掉 path）。"""

    format: str = "xlsx"
    favorites: list[dict] = []
    tracks: list[dict] = []
    sectors: list[dict] = []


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
        # 兼容前端 engine.sectors 的 radiusM 与数据库的 radius_m 两种键名
        radius = s.get("radius_m", s.get("radiusM", ""))
        ws_sector.append([
            s.get("name", ""),
            s.get("lon", ""),
            s.get("lat", ""),
            s.get("azimuth", ""),
            s.get("angle", ""),
            radius,
        ])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _csv_cell(v) -> str:
    """把值转成 CSV 单元格字符串；None 转为空串。"""
    if v is None:
        return ""
    return "" if isinstance(v, str) and v == "" else str(v)


def _build_csv(repo_favs: list[dict], track_points: list[dict], sectors: list[dict]) -> str:
    """把三份数据组装成「kind 列区分」的统一备份 CSV 文本。

    用 DictWriter 按表头列名逐行写，避免手工拼逗号导致列错位。
    """
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=_BACKUP_CSV_HEADER)
    w.writeheader()

    for p in track_points:
        w.writerow({
            "kind": "track",
            "timestamp": p.get("t", ""),
            "longitude": _csv_cell(p.get("lon")),
            "latitude": _csv_cell(p.get("lat")),
            "altitude": _csv_cell(p.get("alt")),
            "pci": _csv_cell(p.get("pci")),
            "freq": p.get("freq") or "",
            "rsrp": _csv_cell(p.get("rsrp")),
            "sinr": _csv_cell(p.get("sinr")),
            "rsrq": _csv_cell(p.get("rsrq")),
            "rssi": _csv_cell(p.get("rssi")),
            "accuracy_m": _csv_cell(p.get("acc")),
            "valid": 1 if p.get("valid", True) else 0,
            "gap": 1 if p.get("gap", False) else 0,
            "session_id": p.get("sid", ""),
            "device_sn": p.get("sn", ""),
            "crs": p.get("crs", ""),
        })

    for f in repo_favs:
        w.writerow({
            "kind": "favorite",
            "timestamp": f.get("t") or "",
            "longitude": _csv_cell(f.get("lon")),
            "latitude": _csv_cell(f.get("lat")),
            "pci": _csv_cell(f.get("pci")),
            "rsrp": _csv_cell(f.get("rsrp")),
            "sinr": _csv_cell(f.get("sinr")),
            "dist_m": _csv_cell(f.get("dist_m")),
            "note": f.get("note", ""),
        })

    for s in sectors:
        radius = s.get("radius_m", s.get("radiusM", ""))
        w.writerow({
            "kind": "sector",
            "longitude": _csv_cell(s.get("lon")),
            "latitude": _csv_cell(s.get("lat")),
            "name": s.get("name", ""),
            "azimuth": _csv_cell(s.get("azimuth")),
            "angle": _csv_cell(s.get("angle")),
            "radius_m": _csv_cell(radius),
        })

    return buf.getvalue()


def _parse_backup_csv(text: str) -> tuple[list[dict], list[dict], list[dict]]:
    """解析统一备份 CSV 文本，返回 (favorites, track_points, sectors)。"""
    favs: list[dict] = []
    tracks: list[dict] = []
    sectors: list[dict] = []

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return favs, tracks, sectors

    def _num(v) -> float | None:
        s = (v or "").strip()
        if s == "":
            return None
        try:
            return float(s)
        except ValueError:
            return None

    def _int(v) -> int | None:
        n = _num(v)
        return int(n) if n is not None else None

    for row in reader:
        kind = (row.get("kind") or "").strip()
        if kind == "track":
            lon = _num(row.get("longitude"))
            lat = _num(row.get("latitude"))
            if lon is None or lat is None:
                continue
            tracks.append({
                "t": (row.get("timestamp") or "").strip(),
                "lon": lon,
                "lat": lat,
                "alt": _num(row.get("altitude")),
                "pci": _int(row.get("pci")),
                "freq": (row.get("freq") or "").strip() or None,
                "rsrp": _num(row.get("rsrp")),
                "sinr": _num(row.get("sinr")),
                "rsrq": _num(row.get("rsrq")),
                "rssi": _num(row.get("rssi")),
                "acc": _num(row.get("accuracy_m")),
                "valid": (row.get("valid") or "1").strip() not in ("0", "false", "False"),
                "gap": (row.get("gap") or "0").strip() in ("1", "true", "True"),
                "sid": (row.get("session_id") or "").strip() or "imported",
                "sn": (row.get("device_sn") or "").strip() or "imported",
                "crs": (row.get("crs") or "").strip() or "wgs84",
            })
        elif kind == "favorite":
            lon = _num(row.get("longitude"))
            lat = _num(row.get("latitude"))
            if lon is None or lat is None:
                continue
            favs.append({
                "t": (row.get("timestamp") or "").strip() or None,
                "lon": lon,
                "lat": lat,
                "rsrp": _num(row.get("rsrp")),
                "sinr": _num(row.get("sinr")),
                "pci": _int(row.get("pci")),
                "dist_m": _num(row.get("dist_m")),
                "note": (row.get("note") or "").strip(),
            })
        elif kind == "sector":
            lon = _num(row.get("longitude"))
            lat = _num(row.get("latitude"))
            azimuth = _num(row.get("azimuth"))
            angle = _num(row.get("angle"))
            radius_m = _num(row.get("radius_m"))
            if lon is None or lat is None or azimuth is None or angle is None or radius_m is None:
                continue
            sectors.append({
                "name": (row.get("name") or "").strip(),
                "lon": lon,
                "lat": lat,
                "azimuth": azimuth,
                "angle": angle,
                "radius_m": radius_m,
            })

    return favs, tracks, sectors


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


def _parse_backup_bytes(data: bytes) -> tuple[list[dict], list[dict], list[dict]]:
    """按文件内容自动识别 xlsx / csv 并解析，返回 (favorites, tracks, sectors)。

    识别规则：xlsx 是 ZIP 压缩包（以 PK 开头），其余按 CSV 文本解析。
    """
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    # xlsx 实为 zip，魔数 "PK\x03\x04"
    if data[:2] == b"PK":
        return _parse_workbook(data)
    # 否则按 CSV 文本解析（兼容多种编码）
    text: str | None = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise HTTPException(status_code=400, detail="无法识别文件编码")
    return _parse_backup_csv(text)


async def _restore_into_repo(
    repo,
    favs: list[dict],
    sectors: list[dict],
) -> None:
    """把解析出的收藏整体替换、扇区整体替换。

    收藏与扇区都按「文件内容 == 导入后结果」的整体替换语义处理：导入前
    库里已有的收藏/扇区应被文件内容覆盖，而不是在旧数据上追加，否则
    重复导入会翻倍、导入空文件也无法清空残留数据。
    """
    await repo.replace_favorites(favs)
    await repo.replace_sectors(sectors)


@router.post("/export", summary="统一导出收藏/轨迹/扇区（前端传当前页面数据，xlsx/csv）")
async def export_backup(
    req: ExportDataRequest,
) -> Response:
    """把收藏、轨迹、扇区合并导出为 xlsx（默认，三个 sheet）或 csv（kind 列区分）。

    数据由前端把「当前地图上正在显示」的轨迹/收藏/扇区通过请求体传上来，
    后端仅负责组装文件——保证导出内容与页面可见内容一致，不残留历史。
    format 取值 xlsx / csv。
    """
    fmt = (req.format or "xlsx").strip().lower()
    try:
        if fmt == "csv":
            data = _build_csv(req.favorites, req.tracks, req.sectors).encode("utf-8-sig")
            media = "text/csv; charset=utf-8"
            filename = "cpe_backup.csv"
        else:
            data = _build_workbook(req.favorites, req.tracks, req.sectors)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            filename = "cpe_backup.xlsx"
    except Exception as exc:  # noqa: BLE001
        logger.exception("统一导出失败：组装文件时异常")
        raise HTTPException(status_code=500, detail=f"生成文件失败：{exc}") from exc

    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/export-path", summary="按本地路径直接导出统一备份（桌面窗口模式，xlsx/csv）")
async def export_backup_by_path(
    req: ExportPathRequest,
) -> dict:
    """把统一备份直接写到前端选定的本地路径。

    桌面窗口（WebKitGTK）上 JS 处理二进制 blob/base64 不可靠（栈溢出、
    大字符串桥接截断等），这里改为后端直接落盘，前端只负责弹「另存为」
    拿路径。与收藏的 import-path 对称。

    导出数据由前端把「当前地图上正在显示」的轨迹 / 收藏 / 扇区通过请求体
    直接传上来，而非后端查数据库——保证导出内容与页面可见内容一致，
    不残留历史数据。format 取值 xlsx（默认）/ csv。
    """
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少保存路径")

    fmt = (req.format or "xlsx").strip().lower()
    try:
        if fmt == "csv":
            data = _build_csv(req.favorites, req.tracks, req.sectors).encode("utf-8-sig")
        else:
            data = _build_workbook(req.favorites, req.tracks, req.sectors)
    except Exception as exc:  # noqa: BLE001
        logger.exception("统一导出失败：组装文件时异常")
        raise HTTPException(status_code=500, detail=f"生成文件失败：{exc}") from exc

    try:
        Path(path).write_bytes(data)
    except OSError as exc:
        logger.exception("统一导出：写入文件失败")
        raise HTTPException(status_code=500, detail=f"写入文件失败：{exc}") from exc

    return {
        "ok": True,
        "path": path,
        "format": fmt,
        "favorites": len(req.favorites),
        "track_count": len(req.tracks),
        "sector_count": len(req.sectors),
    }


@router.post("/import", summary="导入统一备份（自动识别 xlsx/csv）")
async def import_backup(
    repo: RepoDep,
    file: UploadFile = File(description="统一导出的 xlsx 或 csv 文件"),
) -> dict:
    """解析上传的备份文件，还原收藏与扇区，返回轨迹点供前端渲染。

    按文件内容自动识别 xlsx / csv，二者均可导入。
    """
    raw = await file.read()
    favs, tracks, sectors = _parse_backup_bytes(raw)
    await _restore_into_repo(repo, favs, sectors)

    return {
        "favorites": len(favs),
        "tracks": tracks,
        "track_count": len(tracks),
        "sectors": sectors,
        "sector_count": len(sectors),
    }


@router.post("/import-path", summary="按本地路径导入统一备份（自动识别 xlsx/csv）")
async def import_backup_by_path(
    req: ImportPathRequest,
    repo: RepoDep,
) -> dict:
    """按本地绝对路径解析备份并还原（桌面窗口模式），自动识别 xlsx/csv。"""
    path = (req.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="缺少文件路径")
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取文件：{exc}") from exc

    favs, tracks, sectors = _parse_backup_bytes(raw)
    await _restore_into_repo(repo, favs, sectors)

    return {
        "favorites": len(favs),
        "tracks": tracks,
        "track_count": len(tracks),
        "sectors": sectors,
        "sector_count": len(sectors),
    }
