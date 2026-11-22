"""地图瓦片服务。

支撑需求③④：无外网可用 + 本地/联网地图自由切换。

三层能力：
1. **本地目录瓦片** —— `tiles/<源名>/{z}/{x}/{y}.png`，纯静态文件，零依赖。
2. **mbtiles** —— 单文件 SQLite 瓦片包，注意其行号是 TMS 方案（y 轴翻转）。
3. **在线瓦片代理** —— 联网时代理转发，并可落盘缓存，跑过一遍的区域下次断网仍可用。

外网探测带 30 秒结果缓存：离线环境下不会每次请求都去戳超时，避免界面卡顿。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx

from app.config import Settings
from app.schemas.api import ProbeAttempt, ProbeResult, TileSourceInfo
from app.utils.logging import logger

# 内置在线瓦片源。注意坐标系差异：高德系是 GCJ02，OSM 系是 WGS84，
# 前端渲染前必须按此做坐标转换，否则会出现几百米的系统性偏移。
ONLINE_SOURCES: list[dict[str, str | int]] = [
    {
        "id": "amap_vector",
        "name": "高德矢量图",
        "crs": "gcj02",
        "url": "https://webrd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}",
        "max_zoom": 18,
    },
    {
        "id": "amap_satellite",
        "name": "高德卫星图",
        "crs": "gcj02",
        "url": "https://webst0{s}.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}",
        "max_zoom": 18,
    },
    {
        "id": "osm",
        "name": "OpenStreetMap",
        "crs": "wgs84",
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "max_zoom": 19,
    },
]

_EMPTY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080600000"
    "01f15c4890000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082"
)
"""1x1 透明 PNG，瓦片缺失时返回它而不是 404，避免前端满屏报错。"""


class MBTilesReader:
    """mbtiles 单文件瓦片包读取器。"""

    def __init__(self, path: Path) -> None:
        """打开 mbtiles 文件。

        Args:
            path: .mbtiles 文件路径

        Raises:
            FileNotFoundError: 文件不存在
        """
        if not path.exists():
            raise FileNotFoundError(path)
        self.path = path
        self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self._lock = asyncio.Lock()
        self.meta = self._read_meta()
        logger.info(f"mbtiles 已加载: {path.name} ({self.meta.get('name', '未命名')})")

    def _read_meta(self) -> dict[str, str]:
        """读取 metadata 表。"""
        try:
            rows = self._conn.execute("SELECT name, value FROM metadata").fetchall()
            return {k: v for k, v in rows}
        except sqlite3.Error:
            return {}

    def _get_sync(self, z: int, x: int, y: int) -> bytes | None:
        """同步读取一块瓦片（内部完成 XYZ -> TMS 行号翻转）。"""
        tms_y = (1 << z) - 1 - y
        row = self._conn.execute(
            "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
            (z, x, tms_y),
        ).fetchone()
        return bytes(row[0]) if row else None

    async def get(self, z: int, x: int, y: int) -> bytes | None:
        """读取瓦片。

        Args:
            z: 缩放级
            x: 列号（XYZ 方案）
            y: 行号（XYZ 方案）

        Returns:
            瓦片二进制；不存在返回 None。
        """
        try:
            async with self._lock:
                return await asyncio.to_thread(self._get_sync, z, x, y)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"mbtiles 读取失败 {z}/{x}/{y}: {e}")
            return None

    def close(self) -> None:
        """关闭连接。"""
        self._conn.close()


class TileService:
    """瓦片统一入口。"""

    def __init__(self, settings: Settings) -> None:
        """初始化瓦片服务。

        Args:
            settings: 全局配置
        """
        self._s = settings
        self._mbtiles: MBTilesReader | None = None
        self._online: bool = False
        self._probed_at: float = 0.0
        self._probe_lock = asyncio.Lock()
        self._client: httpx.AsyncClient | None = None
        self._rr = 0  # 在线瓦片子域轮询计数

        if settings.mbtiles_path:
            try:
                self._mbtiles = MBTilesReader(settings.mbtiles_path)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"mbtiles 加载失败，忽略: {e}")

    # ------------------------------------------------------------------
    # 外网探测
    # ------------------------------------------------------------------
    def _probe_urls(self) -> list[str]:
        """探测地址清单：首选在前，备用依次在后（去重且保持顺序）。"""
        urls = [self._s.online_probe_url, *self._s.online_probe_fallback_urls]
        seen: set[str] = set()
        return [u for u in urls if u and not (u in seen or seen.add(u))]

    async def _probe_one(self, client: httpx.AsyncClient, url: str, idx: int, total: int) -> ProbeAttempt:
        """探测单个地址，完整记录过程与失败原因。

        判定为「在线」需同时满足：HTTP 状态 < 400、响应体非空，
        且（当 online_probe_require_image 开启时）Content-Type 是图片。
        最后一条用于识别门户劫持——返回 200 却是 HTML 登录页。

        Args:
            client: 复用的 HTTP 客户端
            url: 探测地址
            idx: 当前序号（从 1 起，仅用于日志）
            total: 候选总数（仅用于日志）

        Returns:
            本次尝试的结构化结果。
        """
        host = httpx.URL(url).host
        logger.debug(f"[netprobe]   ({idx}/{total}) GET {host} ... {url}")

        t0 = time.perf_counter()
        try:
            r = await client.get(url)
        except Exception as e:  # noqa: BLE001 - 需要把具体异常类型暴露给用户诊断
            ms = (time.perf_counter() - t0) * 1000
            reason = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            logger.debug(f"[netprobe]   ({idx}/{total}) ✗ 连接失败 {ms:.0f}ms — {reason}")
            return ProbeAttempt(url=url, ok=False, elapsed_ms=round(ms, 1), reason=reason)

        ms = (time.perf_counter() - t0) * 1000
        ctype = r.headers.get("content-type", "").split(";")[0].strip()
        size = len(r.content)

        reason = ""
        if r.status_code >= 400:
            # 最常见的坑：瓦片 URL 参数不对，服务端回 404 HTML 错误页
            reason = f"HTTP {r.status_code}（服务端拒绝，通常是探测地址参数不正确）"
        elif size == 0:
            reason = "响应体为空"
        elif self._s.online_probe_require_image and not ctype.startswith("image/"):
            reason = f"Content-Type 为 {ctype or '未知'} 而非图片（疑似门户/运营商劫持页）"

        ok = not reason
        mark = "✓" if ok else "✗"
        detail = f"HTTP {r.status_code} {ctype or '?'} {size}B {ms:.0f}ms"
        if ok:
            logger.debug(f"[netprobe]   ({idx}/{total}) {mark} {detail}")
        else:
            logger.debug(f"[netprobe]   ({idx}/{total}) {mark} {detail} — {reason}")

        return ProbeAttempt(
            url=url,
            ok=ok,
            status_code=r.status_code,
            content_type=ctype,
            bytes_len=size,
            elapsed_ms=round(ms, 1),
            reason=reason,
        )

    async def probe(self, *, force: bool = False) -> ProbeResult:
        """执行外网可达性探测，返回含全过程明细的结果。

        依次尝试首选与备用地址，任一成功即判定在线并短路返回。
        全过程写入日志：状态发生变化或首次探测记 INFO，其余记 DEBUG，
        既能诊断问题又不会每 30 秒刷屏。

        Args:
            force: 忽略缓存强制重探

        Returns:
            探测结果（含逐地址明细）。
        """
        age = time.monotonic() - self._probed_at
        if not force and self._probed_at > 0 and age < self._s.online_probe_interval_sec:
            return ProbeResult(
                online=self._online,
                from_cache=True,
                cache_age_sec=round(age, 1),
                conclusion=(
                    f"命中缓存（{age:.0f} 秒前探测，有效期 "
                    f"{self._s.online_probe_interval_sec:.0f} 秒），未重新发起请求"
                ),
            )

        async with self._probe_lock:
            # 双检：并发请求下只让第一个真正去探测
            age = time.monotonic() - self._probed_at
            if not force and self._probed_at > 0 and age < self._s.online_probe_interval_sec:
                return ProbeResult(
                    online=self._online,
                    from_cache=True,
                    cache_age_sec=round(age, 1),
                    conclusion="命中缓存（并发探测已由其他请求完成）",
                )

            urls = self._probe_urls()
            was_online = self._online
            first_probe = self._probed_at == 0.0

            logger.debug(
                f"[netprobe] 开始探测外网 — 候选 {len(urls)} 个，"
                f"单个超时 {self._s.online_probe_timeout}s，force={force}"
            )

            t0 = time.perf_counter()
            attempts: list[ProbeAttempt] = []
            async with httpx.AsyncClient(
                timeout=self._s.online_probe_timeout,
                headers={"User-Agent": "CPE-Tracker/2.0"},
                follow_redirects=True,
            ) as client:
                # 并发探测：离线时每个候选都要等满超时，串行 3 个就是 3×3=9 秒，
                # 而 /map/config 要等这个结果、前端又会等 /map/config——串起来就是
                # 「打开程序要转圈十秒」。并发后总耗时等于单个超时。
                attempts = list(
                    await asyncio.gather(
                        *(
                            self._probe_one(client, url, i, len(urls))
                            for i, url in enumerate(urls, start=1)
                        )
                    )
                )

            total_ms = (time.perf_counter() - t0) * 1000
            online = any(a.ok for a in attempts)
            self._online = online
            self._probed_at = time.monotonic()

        if online:
            hit = next(a for a in attempts if a.ok)
            conclusion = (
                f"在线 — 第 {attempts.index(hit) + 1}/{len(attempts)} 个地址可达 "
                f"({httpx.URL(hit.url).host}, {hit.elapsed_ms:.0f}ms)"
            )
        else:
            why = "; ".join(f"{httpx.URL(a.url).host} → {a.reason}" for a in attempts)
            conclusion = f"离线 — {len(attempts)} 个候选地址全部失败：{why}"

        # 首次探测、状态翻转、或显式 force 时用 INFO 输出完整过程（默认日志级别即可见）；
        # 其余常态复检降到 DEBUG，避免每 30 秒刷屏。
        line = f"[netprobe] 结论: {conclusion}（总耗时 {total_ms:.0f}ms）"
        if first_probe or online != was_online or force:
            logger.info(
                f"[netprobe] 外网探测开始 — 候选 {len(attempts)} 个，"
                f"单个超时 {self._s.online_probe_timeout}s"
            )
            for i, a in enumerate(attempts, start=1):
                head = f"[netprobe]   ({i}/{len(attempts)}) {'✓' if a.ok else '✗'} {httpx.URL(a.url).host}"
                if a.status_code is None:
                    logger.info(f"{head} 连接失败 {a.elapsed_ms:.0f}ms — {a.reason}")
                else:
                    body = (
                        f" HTTP {a.status_code} {a.content_type or '?'} "
                        f"{a.bytes_len}B {a.elapsed_ms:.0f}ms"
                    )
                    logger.info(head + body + (f" — {a.reason}" if a.reason else ""))
            logger.info(line)
            if not online:
                logger.info(
                    "[netprobe] 提示: 若本机确实能上网，请检查代理设置，"
                    "或用 GET /api/v1/map/probe?verbose=1 查看逐地址明细"
                )
        else:
            logger.debug(line)

        return ProbeResult(
            online=online,
            from_cache=False,
            cache_age_sec=0.0,
            total_ms=round(total_ms, 1),
            attempts=attempts,
            conclusion=conclusion,
        )

    async def is_online(self, *, force: bool = False) -> bool:
        """检测外网瓦片服务是否可达（带结果缓存）。

        Args:
            force: 忽略缓存强制重探

        Returns:
            True 表示可访问在线瓦片。
        """
        return (await self.probe(force=force)).online

    def invalidate_probe(self, reason: str) -> None:
        """作废探测缓存，使下次查询立即重探。

        用于在线瓦片实际拉取失败时纠正状态——否则错误的「离线」判定
        会被 30 秒缓存锁住，网络恢复后界面迟迟不刷新。

        Args:
            reason: 作废原因，写入日志便于回溯
        """
        self._online = False
        self._probed_at = 0.0
        logger.debug(f"[netprobe] 探测缓存已作废，下次访问将立即重探 — {reason}")

    # ------------------------------------------------------------------
    # 本地瓦片源发现
    # ------------------------------------------------------------------
    @staticmethod
    def _coverage_detail(d: Path, z0: int, z1: int) -> str:
        """底图源的覆盖说明。

        下载脚本会在瓦片目录里写一份 `_coverage.json`（各级张数 + 总体积），
        有就直接读，让用户一眼看到「级别 4-17，共 17.3 万张」；没有则退化成级别区间。

        Args:
            d: 瓦片源目录
            z0: 最小级别
            z1: 最大级别

        Returns:
            人类可读的覆盖描述。
        """
        base = f"级别 {z0}-{z1}"
        try:
            meta = json.loads((d / "_coverage.json").read_text(encoding="utf-8"))
            n = int(meta.get("tiles") or 0)
            if n >= 10000:
                return f"{base}，共 {n / 10000:.1f} 万张"
            if n:
                return f"{base}，共 {n} 张"
        except (OSError, ValueError, TypeError):
            pass
        return base

    def _scan_local_dirs(self) -> list[TileSourceInfo]:
        """扫描本地瓦片目录，每个含数字子目录的一级子目录视为一个瓦片源。

        Returns:
            本地瓦片源信息列表。
        """
        out: list[TileSourceInfo] = []
        root = self._s.tiles_dir
        if not root.exists():
            return out

        for d in sorted(root.iterdir()):
            if not d.is_dir() or d.name.startswith("_"):
                continue
            zooms = [int(z.name) for z in d.iterdir() if z.is_dir() and z.name.isdigit()]
            if not zooms:
                continue
            # 目录名带 -wgs84 后缀则按 WGS84 处理，默认按 GCJ02（国内瓦片包居多）
            crs = "wgs84" if d.name.lower().endswith(("-wgs84", "_wgs84", "-osm")) else "gcj02"
            out.append(
                TileSourceInfo(
                    id=f"local:{d.name}",
                    name=f"本地 · {d.name}",
                    kind="offline",
                    crs=crs,  # type: ignore[arg-type]
                    url_template=f"/api/v1/tiles/local/{d.name}/{{z}}/{{x}}/{{y}}.png",
                    min_zoom=min(zooms),
                    max_zoom=max(zooms),
                    available=True,
                    detail=self._coverage_detail(d, min(zooms), max(zooms)),
                )
            )
        # 级别跨度大的排前面（矢量图通常 z7-18，卫星图只有几级），
        # 这样「第一个本地源」天然是最完整的那份。
        out.sort(key=lambda s: (s.max_zoom - s.min_zoom, s.max_zoom), reverse=True)
        return out

    def has_local_sources(self) -> bool:
        """是否存在可用的本地瓦片源（目录瓦片包或 mbtiles）。

        Returns:
            True 表示离线模式下确实有底图可渲染。
        """
        return bool(self._scan_local_dirs()) or self._mbtiles is not None

    async def list_sources(self) -> list[TileSourceInfo]:
        """列出全部可选瓦片源及其当前可用性。

        Returns:
            瓦片源列表，顺序为：网格 -> 本地 -> 在线。
        """
        online_ok = await self.is_online()

        sources: list[TileSourceInfo] = [
            TileSourceInfo(
                id="grid",
                name="无底图 · 坐标网格",
                kind="grid",
                crs="wgs84",
                url_template="",
                min_zoom=1,
                max_zoom=22,
                available=True,
                detail="零数据依赖，任何环境可用",
            )
        ]

        sources.extend(self._scan_local_dirs())

        if self._mbtiles is not None:
            meta = self._mbtiles.meta
            sources.append(
                TileSourceInfo(
                    id="mbtiles",
                    name=f"本地 · {meta.get('name', 'mbtiles')}",
                    kind="offline",
                    crs="wgs84" if meta.get("crs", "wgs84") == "wgs84" else "gcj02",
                    url_template="/api/v1/tiles/mbtiles/{z}/{x}/{y}.png",
                    min_zoom=int(meta.get("minzoom", 1) or 1),
                    max_zoom=int(meta.get("maxzoom", 18) or 18),
                    available=True,
                    detail=meta.get("description", "mbtiles 瓦片包"),
                )
            )

        for src in ONLINE_SOURCES:
            sources.append(
                TileSourceInfo(
                    id=str(src["id"]),
                    name=str(src["name"]),
                    kind="online",
                    crs=str(src["crs"]),  # type: ignore[arg-type]
                    url_template=f"/api/v1/tiles/online/{src['id']}/{{z}}/{{x}}/{{y}}.png",
                    min_zoom=1,
                    max_zoom=int(src["max_zoom"]),
                    available=online_ok,
                    detail="" if online_ok else "当前无外网连接",
                )
            )

        return sources

    # ------------------------------------------------------------------
    # 瓦片读取
    # ------------------------------------------------------------------
    @staticmethod
    def _safe_name(name: str) -> str:
        """过滤目录名，防止路径穿越。

        Args:
            name: 用户传入的源名

        Returns:
            安全的名字。

        Raises:
            ValueError: 含非法字符。
        """
        if not name or "/" in name or "\\" in name or ".." in name:
            raise ValueError(f"非法瓦片源名: {name!r}")
        return name

    async def get_local(self, source: str, z: int, x: int, y: int) -> bytes | None:
        """读取本地目录瓦片。

        Args:
            source: 瓦片源目录名
            z: 缩放级
            x: 列号
            y: 行号

        Returns:
            瓦片二进制；不存在返回 None。
        """
        try:
            safe = self._safe_name(source)
        except ValueError as e:
            logger.warning(str(e))
            return None

        base = self._s.tiles_dir / safe / str(z) / str(x)
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            p = base / f"{y}{ext}"
            if p.exists():
                try:
                    return await asyncio.to_thread(p.read_bytes)
                except OSError as e:
                    logger.warning(f"瓦片读取失败 {p}: {e}")
                    return None
        return None

    async def get_mbtiles(self, z: int, x: int, y: int) -> bytes | None:
        """读取 mbtiles 瓦片。

        Args:
            z: 缩放级
            x: 列号
            y: 行号（XYZ）

        Returns:
            瓦片二进制；未配置或不存在返回 None。
        """
        if self._mbtiles is None:
            return None
        return await self._mbtiles.get(z, x, y)

    def _cache_path(self, source: str, z: int, x: int, y: int) -> Path:
        """在线瓦片的本地缓存路径。"""
        return self._s.tile_cache_dir / source / str(z) / str(x) / f"{y}.png"

    async def get_online(self, source: str, z: int, x: int, y: int) -> bytes | None:
        """获取在线瓦片，命中缓存优先。

        缓存的意义：出勤前在有网环境把测区扫一遍，现场断网也有底图。

        Args:
            source: 在线源 id
            z: 缩放级
            x: 列号
            y: 行号

        Returns:
            瓦片二进制；获取失败返回 None。
        """
        cfg = next((s for s in ONLINE_SOURCES if s["id"] == source), None)
        if cfg is None:
            return None

        cache = self._cache_path(source, z, x, y)
        if self._s.tile_cache_enabled and cache.exists():
            try:
                return await asyncio.to_thread(cache.read_bytes)
            except OSError:
                pass

        if not await self.is_online():
            return None

        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=6.0, headers={"User-Agent": "CPE-Tracker/2.0"}
            )

        self._rr = (self._rr % 4) + 1
        url = str(cfg["url"]).format(s=self._rr, x=x, y=y, z=z)
        try:
            r = await self._client.get(url)
            if r.status_code != 200 or not r.content:
                logger.debug(
                    f"[tile] 在线瓦片未取到 {source} {z}/{x}/{y}: "
                    f"HTTP {r.status_code}, {len(r.content)}B — {url}"
                )
                return None
            data = r.content
        except Exception as e:  # noqa: BLE001
            logger.warning(f"在线瓦片拉取失败 {source} {z}/{x}/{y}: {type(e).__name__}: {e}")
            # 必须同时作废时间戳，否则这个「离线」判定会被缓存锁住 30 秒，
            # 网络其实正常时也会持续拿不到瓦片。
            self.invalidate_probe(f"在线瓦片拉取失败: {type(e).__name__}")
            return None

        if self._s.tile_cache_enabled:
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(cache.write_bytes, data)
            except OSError as e:
                logger.debug(f"瓦片缓存写入失败: {e}")

        return data

    @staticmethod
    def empty_tile() -> bytes:
        """缺失瓦片的占位图。

        Returns:
            1x1 透明 PNG 字节。
        """
        return _EMPTY_PNG

    async def close(self) -> None:
        """释放资源。"""
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._mbtiles is not None:
            self._mbtiles.close()
            self._mbtiles = None
