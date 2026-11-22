"""按需下载在线瓦片 —— 界面里「下载当前区域」的后端。

为什么需要它
------------
全国铺到 z17 是几十亿张、几个 TB，不可能预置。实际路测只关心几个项目点，
所以做成「地图上看到哪片就下哪片」：以当前地图中心为圆心、给个半径和级别范围，
后台并发拉下来直接落到 `tiles/<源名>/` 里，下完立刻能离线用。

设计要点
--------
* **写盘位置就是离线源目录**：`tiles/<源名>/{z}/{x}/{y}.png`，与 `_scan_local_dirs`
  认的路径一致，所以不需要再跑 `link_offline_tiles.sh`，下完即生效。
* **单任务**：同一时间只允许跑一个，避免把带宽和高德都打满；重复下同一区域只补缺。
* **可取消**：worker 每领一张瓦片前检查一次取消标志，几百毫秒内就能停。
* **边下边报进度**：`status()` 返回 done/total/速率/剩余时间，前端 1 秒轮询一次。
* **有界并发**：用固定数量的 worker 共享一个迭代器，几十万张也不会把内存撑爆。
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.services.tiles import ONLINE_SOURCES
from app.utils.coord import lonlat_to_tile, wgs84_to_gcj02
from app.utils.logging import logger

_UA = "CPE-Tracker/2.3 (offline tile prefetch)"
_WORKERS = 16
_RETRY = 3
# 各级别平均瓦片体积（KB），用于下载前的容量预估；来自实际下载后的统计。
_AVG_KB = {0: 3, 1: 3, 2: 3, 3: 3, 4: 3, 5: 3, 6: 3, 7: 4, 8: 4, 9: 3,
           10: 3, 11: 2, 12: 9, 13: 7, 14: 6, 15: 5, 16: 4, 17: 6, 18: 7}
_RATE_HINT = 28.0          # 预估速度（张/秒），仅用于给用户一个时间概念
_HARD_LIMIT = 200_000      # 单次任务上限，超过就提示缩小半径


def tile_range(lon: float, lat: float, zoom: int, radius_km: float) -> tuple[int, int, int, int]:
    """以某点为圆心、给定半径的方块，返回该级别覆盖的瓦片行列范围。

    Args:
        lon: 中心经度（GCJ02）
        lat: 中心纬度（GCJ02）
        zoom: 缩放级别
        radius_km: 半径（半边长），单位公里

    Returns:
        (x0, y0, x1, y1) 含端点。
    """
    dlat = radius_km / 111.32
    dlon = radius_km / (111.32 * max(0.2, math.cos(math.radians(lat))))
    x0, y0 = lonlat_to_tile(lon - dlon, lat + dlat, zoom)
    x1, y1 = lonlat_to_tile(lon + dlon, lat - dlat, zoom)
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


class TileDownloader:
    """在线瓦片按需下载器（单任务）。"""

    def __init__(self, settings: Settings) -> None:
        """初始化。

        Args:
            settings: 全局配置
        """
        self._s = settings
        self._task: asyncio.Task[None] | None = None
        self._cancel = False
        self._job: dict[str, Any] = {
            "state": "idle",
            "message": "还没有下载过",
            "total": 0,
            "done": 0,
            "ok": 0,
            "skip": 0,
            "fail": 0,
            "bytes": 0,
        }
        self._t0 = 0.0

    # ------------------------------------------------------------------
    # 任务规划
    # ------------------------------------------------------------------
    def plan(
        self,
        *,
        lat: float,
        lon: float,
        radius_km: float,
        zoom_min: int,
        zoom_max: int,
        source: str = "amap_vector",
    ) -> dict[str, Any]:
        """计算这片区域要下多少张、大概多大，不真正下载。

        Args:
            lat: 中心纬度（WGS84）
            lon: 中心经度（WGS84）
            radius_km: 半径（半边长），公里
            zoom_min: 起始级别
            zoom_max: 结束级别
            source: 瓦片源

        Returns:
            含 total / per_zoom / est_bytes / est_sec 的字典。

        Raises:
            ValueError: 参数不合法
        """
        if source not in {str(s["id"]) for s in ONLINE_SOURCES}:
            raise ValueError(f"不支持的瓦片源: {source}")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("经纬度超出范围")
        if not 0.5 <= radius_km <= 300:
            raise ValueError("半径需在 0.5 ~ 300 公里之间")
        zmin = max(1, min(19, int(zoom_min)))
        zmax = max(zmin, min(19, int(zoom_max)))

        glon, glat = wgs84_to_gcj02(lon, lat)
        per: dict[int, int] = {}
        for z in range(zmin, zmax + 1):
            x0, y0, x1, y1 = tile_range(glon, glat, z, radius_km)
            per[z] = (x1 - x0 + 1) * (y1 - y0 + 1)
        total = sum(per.values())
        est = sum(per[z] * _AVG_KB.get(z, 6) * 1024 for z in per)
        return {
            "total": total,
            "per_zoom": {str(z): per[z] for z in sorted(per)},
            "est_bytes": est,
            "est_sec": round(total / _RATE_HINT),
            "center": [lat, lon],
            "radius_km": radius_km,
            "zooms": f"{zmin}-{zmax}",
            "source": source,
            "too_big": total > _HARD_LIMIT,
        }

    # ------------------------------------------------------------------
    # 任务控制
    # ------------------------------------------------------------------
    async def start(
        self,
        *,
        lat: float,
        lon: float,
        radius_km: float,
        zoom_min: int,
        zoom_max: int,
        source: str = "amap_vector",
    ) -> dict[str, Any]:
        """启动下载任务。

        Args:
            lat: 中心纬度（WGS84）
            lon: 中心经度（WGS84）
            radius_km: 半径（半边长），公里
            zoom_min: 起始级别
            zoom_max: 结束级别
            source: 瓦片源

        Returns:
            任务状态快照。

        Raises:
            RuntimeError: 已有任务在跑，或规模超过上限
            ValueError: 参数不合法
        """
        if self._task is not None and not self._task.done():
            raise RuntimeError("已经有一个下载任务在跑，等它跑完或先取消")

        p = self.plan(lat=lat, lon=lon, radius_km=radius_km,
                      zoom_min=zoom_min, zoom_max=zoom_max, source=source)
        if p["too_big"]:
            raise RuntimeError(
                f"这次要下 {p['total']} 张，超过单次上限 {_HARD_LIMIT} 张。"
                "把半径调小或级别降一档再试。"
            )

        zmin, zmax = (int(v) for v in p["zooms"].split("-"))
        self._cancel = False
        self._t0 = time.time()
        self._job = {
            "state": "running",
            "message": f"正在下载 {p['total']} 张",
            "total": p["total"],
            "done": 0,
            "ok": 0,
            "skip": 0,
            "fail": 0,
            "bytes": 0,
            "per_zoom": p["per_zoom"],
            "zooms": p["zooms"],
            "radius_km": radius_km,
            "center": [lat, lon],
            "source": source,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
        }
        self._task = asyncio.create_task(
            self._run(lat=lat, lon=lon, radius_km=radius_km,
                      zmin=zmin, zmax=zmax, source=source)
        )
        logger.info(
            f"[tiledl] 开始下载 中心({lat:.4f},{lon:.4f}) 半径{radius_km}km "
            f"级别{zmin}-{zmax} 共 {p['total']} 张 -> tiles/{source}"
        )
        return await self.status()

    async def status(self) -> dict[str, Any]:
        """返回当前任务状态快照（含速率与剩余时间）。"""
        job = dict(self._job)
        if job.get("state") == "running":
            el = max(0.001, time.time() - self._t0)
            rate = job["done"] / el
            job["elapsed_sec"] = round(el, 1)
            job["rate"] = round(rate, 1)
            left = job["total"] - job["done"]
            job["eta_sec"] = round(left / rate) if rate > 0 else 0
        return job

    async def cancel(self) -> dict[str, Any]:
        """请求取消当前任务（worker 会在下一次领图时退出）。"""
        if self._job.get("state") == "running":
            self._cancel = True
            self._job["message"] = "正在停止…"
            logger.info("[tiledl] 收到取消请求")
        return await self.status()

    # ------------------------------------------------------------------
    # 实际下载
    # ------------------------------------------------------------------
    def _jobs(self, glon: float, glat: float, radius_km: float,
              zmin: int, zmax: int) -> Iterator[tuple[int, int, int]]:
        """惰性产出待下载瓦片坐标。"""
        for z in range(zmin, zmax + 1):
            x0, y0, x1, y1 = tile_range(glon, glat, z, radius_km)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    yield z, x, y

    async def _run(self, *, lat: float, lon: float, radius_km: float,
                   zmin: int, zmax: int, source: str) -> None:
        """跑完整个任务。异常一律收敛成 error 状态，不让后台任务静默死掉。"""
        tmpl = next(str(s["url"]) for s in ONLINE_SOURCES if s["id"] == source)
        out = self._s.tiles_dir / source
        glon, glat = wgs84_to_gcj02(lon, lat)
        it = self._jobs(glon, glat, radius_km, zmin, zmax)
        lock = asyncio.Lock()
        new_by_zoom: dict[int, int] = {}

        async def worker(client: httpx.AsyncClient) -> None:
            while True:
                if self._cancel:
                    return
                async with lock:
                    try:
                        z, x, y = next(it)
                    except StopIteration:
                        return
                dest = out / str(z) / str(x) / f"{y}.png"
                try:
                    if await asyncio.to_thread(_has_tile, dest):
                        self._job["skip"] += 1
                        continue
                    data = await self._fetch(client, tmpl, z, x, y)
                    if data is None:
                        self._job["fail"] += 1
                        continue
                    await asyncio.to_thread(_write_tile, dest, data)
                    self._job["ok"] += 1
                    self._job["bytes"] += len(data)
                    new_by_zoom[z] = new_by_zoom.get(z, 0) + 1
                except Exception as e:  # noqa: BLE001 - 单张失败不影响整批
                    self._job["fail"] += 1
                    logger.debug(f"[tiledl] {z}/{x}/{y} 失败: {type(e).__name__}: {e}")
                finally:
                    self._job["done"] += 1

        try:
            limits = httpx.Limits(max_connections=_WORKERS * 2, max_keepalive_connections=_WORKERS)
            async with httpx.AsyncClient(timeout=12.0, limits=limits,
                                         headers={"User-Agent": _UA}) as client:
                await asyncio.gather(*(worker(client) for _ in range(_WORKERS)))

            if new_by_zoom:
                await asyncio.to_thread(self._update_coverage, source, new_by_zoom, self._job["bytes"])

            if self._cancel:
                self._job["state"] = "cancelled"
                self._job["message"] = (
                    f"已取消，已下 {self._job['ok']} 张（已下部分可以直接用）"
                )
            elif self._job["fail"] and not self._job["ok"]:
                self._job["state"] = "error"
                self._job["message"] = "全部失败，检查网络或代理设置"
            else:
                self._job["state"] = "done"
                self._job["message"] = (
                    f"完成：新增 {self._job['ok']} 张，已有 {self._job['skip']} 张，"
                    f"失败 {self._job['fail']} 张，共 {self._job['bytes']/1048576:.1f} MB"
                )
        except asyncio.CancelledError:
            self._job["state"] = "cancelled"
            self._job["message"] = "任务被取消"
            raise
        except Exception as e:  # noqa: BLE001
            self._job["state"] = "error"
            self._job["message"] = f"下载失败：{type(e).__name__}: {e}"
            logger.warning(f"[tiledl] 任务异常: {type(e).__name__}: {e}")
        finally:
            self._job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            if self._job["state"] != "running":
                logger.info(f"[tiledl] {self._job['state']} — {self._job['message']}")

    async def _fetch(self, client: httpx.AsyncClient, tmpl: str,
                     z: int, x: int, y: int) -> bytes | None:
        """取一张瓦片，重试 3 次；返回 None 表示失败。"""
        url = tmpl.format(s=(x + y) % 4 + 1, x=x, y=y, z=z)
        for attempt in range(_RETRY):
            if self._cancel:      # 重试之间也要能停下来，否则取消要等满超时
                return None
            try:
                r = await client.get(url, headers={"Referer": "https://www.amap.com/"})
                data = r.content
                # 高德对无数据格子返回 179B 纯色图，是合法瓦片，要存下来；
                # 真正的失败是 HTML 错误页 / 空响应。
                if r.status_code == 200 and len(data) > 100 and (
                    data.startswith(b"\x89PNG") or data.startswith(b"\xff\xd8")
                ):
                    return data
            except Exception:  # noqa: BLE001 - 网络抖动一律重试
                pass
            await asyncio.sleep(0.4 * (attempt + 1))
        return None

    # ------------------------------------------------------------------
    # 覆盖统计
    # ------------------------------------------------------------------
    def _update_coverage(self, source: str, new_by_zoom: dict[int, int], add_bytes: int) -> None:
        """把这次新增的张数并进 `_coverage.json`，底图源下拉能立刻显示新体量。

        Args:
            source: 瓦片源名
            new_by_zoom: 本次各级别新增张数
            add_bytes: 本次新增字节数
        """
        out = self._s.tiles_dir / source
        path = out / "_coverage.json"
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {"zooms": {}, "tiles": 0, "bytes": 0}
        zooms = {str(k): int(v) for k, v in (meta.get("zooms") or {}).items()}
        for z, n in new_by_zoom.items():
            zooms[str(z)] = zooms.get(str(z), 0) + n
        meta["zooms"] = dict(sorted(zooms.items(), key=lambda kv: int(kv[0])))
        meta["tiles"] = int(meta.get("tiles", 0)) + sum(new_by_zoom.values())
        meta["bytes"] = int(meta.get("bytes", 0)) + add_bytes
        meta["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as e:
            logger.debug(f"[tiledl] 覆盖统计写入失败: {e}")


def _has_tile(dest: Path) -> bool:
    """本地是否已有这张瓦片（>100 字节才算，排除半截文件）。"""
    try:
        return dest.stat().st_size > 100
    except OSError:
        return False


def _write_tile(dest: Path, data: bytes) -> None:
    """原子写入瓦片，避免半截文件被当成有效瓦片。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
