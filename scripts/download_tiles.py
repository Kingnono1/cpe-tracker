#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量下载高德离线瓦片（全国铺底 / 城市加密 / 单点深挖），支持断点续传。

设计要点
--------
* **断点续传**：已存在且 >100 字节的文件直接跳过，中断后重跑只补缺失的。
* **三种覆盖模式**（可叠加，最终按 z 取并集）：
  1. `--region china --zooms 4-11`  全国外接矩形铺底，缩放再远也有图；
  2. `--cities --city-zooms 12-14 --city-radius 20`  重点城市加密到街道级；
  3. `--center 31.87,118.82 --tiers 30:15-16,12:17`  单点现场深挖（原有用法）。
* **GCJ-02 换算**：高德瓦片是火星坐标，传入的 WGS84（GPS/设备采集值）必须先换算，
  否则整个图块会偏 500m 左右。
* **失败不致命**：单张失败重试 3 次，仍失败就跳过并计数，不会让整批任务挂掉。
* **内存有界**：任务清单是生成器 + 有界提交（在飞任务数固定），
  几十万张也不会把内存吃满。

用法
----
    # 全国铺底（推荐先跑这个）
    ./scripts/download_tiles.py --region china --zooms 4-11
    # 重点城市加密到街道级
    ./scripts/download_tiles.py --cities --city-zooms 12-14 --city-radius 20
    # 单点深挖（原有用法）
    ./scripts/download_tiles.py --center 31.87,118.82 --name 南京 --tiers 120:12-14,30:15-16
    # 卫星图（体积大，一般只到 z12）
    ./scripts/download_tiles.py --source amap_satellite --region china --zooms 5-10
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "tiles" / "_cache"

SOURCES = {
    "amap_vector": (
        "https://webrd0{s}.is.autonavi.com/appmaptile"
        "?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}"
    ),
    "amap_satellite": (
        "https://webst0{s}.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}"
    ),
}

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"

# 每档：半径 km -> 缩放级别区间（单点模式默认值）
DEFAULT_TIERS = {120: "8-11", 60: "12-14", 30: "15-16", 12: "17-17"}
DEFAULT_SAT = {120: "9-12", 30: "13-14", 12: "15-15"}

# 全国外接矩形（WGS84，含海南/台湾，不含南海诸岛）
CHINA_BBOX = (73.0, 15.0, 136.0, 54.5)

# 重点城市（WGS84 纬度, 经度）：省会 + 计划单列市 + 常出差的地级市
CITIES: list[tuple[str, float, float]] = [
    ("北京", 39.9042, 116.4074), ("天津", 39.0842, 117.2009),
    ("石家庄", 38.0428, 114.5149), ("唐山", 39.6304, 118.1804),
    ("太原", 37.8706, 112.5489), ("呼和浩特", 40.8424, 111.7500),
    ("包头", 40.6574, 109.8404), ("沈阳", 41.8057, 123.4315),
    ("大连", 38.9140, 121.6147), ("长春", 43.8171, 125.3235),
    ("哈尔滨", 45.8038, 126.5349), ("齐齐哈尔", 47.3543, 123.9180),
    ("上海", 31.2304, 121.4737), ("南京", 31.8746, 118.8183),
    ("苏州", 31.2989, 120.5853), ("无锡", 31.4912, 120.3119),
    ("徐州", 34.2044, 117.2858), ("杭州", 30.2741, 120.1551),
    ("宁波", 29.8683, 121.5440), ("温州", 27.9938, 120.6994),
    ("合肥", 31.8206, 117.2272), ("福州", 26.0745, 119.2965),
    ("厦门", 24.4798, 118.0894), ("南昌", 28.6820, 115.8579),
    ("济南", 36.6512, 117.1201), ("青岛", 36.0671, 120.3826),
    ("连云港", 34.5967, 119.2216), ("盐城", 33.3496, 120.1616),
    ("郑州", 34.7466, 113.6254), ("洛阳", 34.6197, 112.4540),
    ("武汉", 30.5928, 114.3055), ("长沙", 28.2282, 112.9388),
    ("广州", 23.1291, 113.2644), ("深圳", 22.5431, 114.0579),
    ("珠海", 22.2707, 113.5767), ("佛山", 23.0219, 113.1214),
    ("东莞", 23.0207, 113.7518), ("南宁", 22.8170, 108.3665),
    ("桂林", 25.2736, 110.2900), ("海口", 20.0444, 110.1999),
    ("三亚", 18.2528, 109.5119), ("重庆", 29.5630, 106.5516),
    ("成都", 30.5728, 104.0668), ("贵阳", 26.6470, 106.6302),
    ("昆明", 25.0389, 102.7183), ("大理", 25.6065, 100.2679),
    ("丽江", 26.8721, 100.2299), ("拉萨", 29.6520, 91.1721),
    ("日喀则", 29.2696, 88.8806), ("林芝", 29.6491, 94.3619),
    ("西安", 34.3416, 108.9398), ("兰州", 36.0611, 103.8343),
    ("西宁", 36.6171, 101.7782), ("海东", 36.5014, 102.1045),
    ("格尔木", 36.4064, 94.9027), ("德令哈", 37.3696, 97.3707),
    ("共和", 36.2842, 100.6200), ("玉树", 33.0050, 97.0088), ("银川", 38.4872, 106.2309),
    ("乌鲁木齐", 43.8256, 87.6168), ("喀什", 39.4704, 75.9898),
    ("伊宁", 43.9092, 81.3243), ("中国香港", 22.3193, 114.1694),
    ("中国澳门", 22.1987, 113.5439), ("中国台湾", 25.0330, 121.5654),
]


# ----------------------------------------------------------------------
# 坐标：WGS84 -> GCJ02（高德用火星坐标）
# ----------------------------------------------------------------------
_A = 6378245.0
_EE = 0.00669342162296594323


def _tf_lat(x: float, y: float) -> float:
    r = (
        -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y
        + 0.2 * math.sqrt(abs(x))
    )
    r += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    r += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return r


def _tf_lon(x: float, y: float) -> float:
    r = (
        300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y
        + 0.1 * math.sqrt(abs(x))
    )
    r += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    r += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return r


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """WGS84 经纬度转 GCJ02。"""
    dlat = _tf_lat(lon - 105.0, lat - 35.0)
    dlon = _tf_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = 1 - _EE * math.sin(radlat) ** 2
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (_A / sqrtmagic * math.cos(radlat) * math.pi)
    return lon + dlon, lat + dlat


def lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    """经纬度 -> 瓦片行列号。"""
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def tile_range(lon: float, lat: float, z: int, radius_km: float):
    """以 (lon,lat) 为中心、半径 radius_km 的方块，返回该级别覆盖的瓦片范围。"""
    dlat = radius_km / 111.32
    dlon = radius_km / (111.32 * max(0.2, math.cos(math.radians(lat))))
    x0, y0 = lonlat_to_tile(lon - dlon, lat + dlat, z)      # 左上
    x1, y1 = lonlat_to_tile(lon + dlon, lat - dlat, z)      # 右下
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    return x0, y0, x1, y1


def bbox_range(lon0: float, lat0: float, lon1: float, lat1: float, z: int):
    """外接矩形 -> 该级别的瓦片范围（lat0 为南界、lat1 为北界）。"""
    x0, y0 = lonlat_to_tile(lon0, lat1, z)
    x1, y1 = lonlat_to_tile(lon1, lat0, z)
    return x0, y0, x1, y1


def parse_zoom_range(s: str) -> tuple[int, int]:
    """解析 ``4-11`` 或 ``12`` 形式的级别范围。"""
    a, _, b = str(s).partition("-")
    z0 = int(a)
    z1 = int(b or a)
    if z1 < z0:
        z0, z1 = z1, z0
    return max(0, z0), min(22, z1)


# ----------------------------------------------------------------------
# 任务清单
# ----------------------------------------------------------------------
class Plan:
    """待下载瓦片清单：按级别保存矩形，必要时展开去重。"""

    def __init__(self) -> None:
        self.rects: dict[int, list[tuple[int, int, int, int]]] = {}

    def add(self, z: int, x0: int, y0: int, x1: int, y1: int) -> None:
        self.rects.setdefault(z, []).append((x0, y0, x1, y1))

    def count(self) -> int:
        """估算总张数（重叠部分不扣，仅用于进度显示）。"""
        return sum(
            (x1 - x0 + 1) * (y1 - y0 + 1)
            for rs in self.rects.values()
            for (x0, y0, x1, y1) in rs
        )

    def per_zoom(self) -> list[tuple[int, int]]:
        out = []
        for z in sorted(self.rects):
            n = sum((x1 - x0 + 1) * (y1 - y0 + 1) for (x0, y0, x1, y1) in self.rects[z])
            out.append((z, n))
        return out

    def jobs(self):
        """惰性产出 (z, x, y)；同一级别多个矩形时用集合去重（城市间会重叠）。"""
        for z in sorted(self.rects):
            rs = self.rects[z]
            if len(rs) == 1:
                x0, y0, x1, y1 = rs[0]
                for x in range(x0, x1 + 1):
                    for y in range(y0, y1 + 1):
                        yield (z, x, y)
            else:
                seen: set[tuple[int, int]] = set()
                for (x0, y0, x1, y1) in rs:
                    for x in range(x0, x1 + 1):
                        for y in range(y0, y1 + 1):
                            if (x, y) in seen:
                                continue
                            seen.add((x, y))
                            yield (z, x, y)


# ----------------------------------------------------------------------
# 下载
# ----------------------------------------------------------------------
_counter_lock = threading.Lock()
_done = 0
_ok = 0
_fail = 0
_skip = 0


def fetch_one(src: str, z: int, x: int, y: int, dest: Path, retries: int = 3) -> str:
    """下载单张瓦片，返回 ok/skip/fail。"""
    global _done, _ok, _fail, _skip
    if dest.exists() and dest.stat().st_size > 100:
        with _counter_lock:
            _done += 1
            _skip += 1
        return "skip"
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = SOURCES[src].format(s=(x + y) % 4 + 1, x=x, y=y, z=z)
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "https://www.amap.com/"}
    )
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                data = r.read()
            # 高德对「该级别没数据」的格子会返回 256x256 的纯色空图（约 179B）。
            # 这种格子是**合法**的（水面、荒地、未测绘区域），要存下来，
            # 否则地图上会出现一格格的空洞；真正的失败是 HTML 错误页或空响应。
            if not (data.startswith(b"\x89PNG") or data.startswith(b"\xff\xd8")) or len(data) < 100:
                # 拿到 HTML 错误页 / 空响应。并发高时源站会间歇性这么回，
                # 属于**可重试**的瞬时失败（实测瞬间重试成功率很高），
                # 不能像以前那样第一次就判死，否则一轮下来会攒下大量空洞。
                if attempt == retries - 1:
                    with _counter_lock:
                        _done += 1
                        _fail += 1
                    return "fail"
                time.sleep(0.4 * (attempt + 1))
                continue
            tmp = dest.with_suffix(".part")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            with _counter_lock:
                _done += 1
                _ok += 1
            return "ok"
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == retries - 1:
                with _counter_lock:
                    _done += 1
                    _fail += 1
                return "fail"
            time.sleep(0.4 * (attempt + 1))
    return "fail"


def parse_tiers(spec: str) -> dict[int, str]:
    """解析 ``120:8-15,60:16-16`` 形式的档位描述。"""
    out: dict[int, str] = {}
    for part in spec.split(","):
        km, zooms = part.split(":")
        out[int(km)] = zooms.strip()
    return out


def clean_junk(lon: float, lat: float, keep_km: float) -> int:
    """删掉远离目标区域（默认 >300km）的旧瓦片，主要是历史遗留的青岛碎片。"""
    dlat = keep_km / 111.32
    dlon = keep_km / (111.32 * max(0.2, math.cos(math.radians(lat))))
    removed = 0
    for zdir in CACHE.glob("*/*"):
        if not zdir.is_dir() or not zdir.name.isdigit():
            continue
        z = int(zdir.name)
        n = 2 ** z
        for xdir in zdir.iterdir():
            if not xdir.is_dir() or not xdir.name.isdigit():
                continue
            x = int(xdir.name)
            tlon = (x + 0.5) / n * 360 - 180
            if abs(tlon - lon) > dlon:
                removed += len(list(xdir.glob("*.png")))
                for f in xdir.glob("*.png"):
                    f.unlink()
                try:
                    xdir.rmdir()
                except OSError:
                    pass
                continue
            for f in xdir.glob("*.png"):
                if not f.stem.isdigit():
                    continue
                y = int(f.stem)
                tlat = math.degrees(math.atan(math.sinh(math.pi - 2 * math.pi * (y + 0.5) / n)))
                if abs(tlat - lat) > dlat:
                    f.unlink()
                    removed += 1
    return removed


def build_plan(args) -> Plan:
    """按命令行参数组装下载清单。"""
    plan = Plan()

    if args.region:
        if args.region == "china":
            lon0, lat0, lon1, lat1 = CHINA_BBOX
        else:
            lon0, lat0, lon1, lat1 = (float(v) for v in args.region.split(","))
        z0, z1 = parse_zoom_range(args.zooms or "4-10")
        # 矩形四角换算 GCJ02 后取外包，避免边界上漏一行
        gl = [wgs84_to_gcj02(lo, la) for lo in (lon0, lon1) for la in (lat0, lat1)]
        gx = [p[0] for p in gl]
        gy = [p[1] for p in gl]
        for z in range(z0, z1 + 1):
            plan.add(z, *bbox_range(min(gx), min(gy), max(gx), max(gy), z))

    if args.cities or args.city_list:
        # 城市可以分档：外圈只到 z14（概览/进出城），城区到 z16（路测看清楚路名），
        # 核心区才下 z17（建筑级），否则一个城市就能膨胀到几十万张。
        if args.city_tiers:
            tiers = parse_tiers(args.city_tiers)
        else:
            tiers = {args.city_radius: args.city_zooms}
        allow = {n.strip() for n in args.city_list.split(",") if n.strip()}
        unknown = allow - {c[0] for c in CITIES}
        if unknown:
            print(f"[WARN] 清单里没有这些城市，已忽略：{', '.join(sorted(unknown))}", flush=True)
        for name, lat, lon in CITIES:
            if allow and name not in allow:
                continue
            glon, glat = wgs84_to_gcj02(lon, lat)
            for km, zr in tiers.items():
                z0, z1 = parse_zoom_range(zr)
                for z in range(z0, z1 + 1):
                    if z < 12:      # 低级别本来就全国铺了，没必要按城市再来一遍
                        continue
                    plan.add(z, *tile_range(glon, glat, z, km))

    if args.center:
        lat_s, lon_s = args.center.split(",")
        lat, lon = float(lat_s), float(lon_s)
        glon, glat = wgs84_to_gcj02(lon, lat)
        tiers = parse_tiers(args.tiers) if args.tiers else (
            dict(DEFAULT_TIERS) if args.source == "amap_vector" else dict(DEFAULT_SAT)
        )
        for km, zr in tiers.items():
            z0, z1 = parse_zoom_range(zr)
            for z in range(z0, z1 + 1):
                plan.add(z, *tile_range(glon, glat, z, km))

    return plan


def write_coverage(src: str) -> dict[int, int]:
    """统计各级张数与总体积，写入 `_coverage.json`（离线源目录 + 缓存目录各一份）。

    镜像脚本只搬图片，所以这里直接写两份：`tiles/<src>/` 是程序扫描的地方，
    `tiles/_cache/<src>/` 是下载脚本自己的落脚点。

    Args:
        src: 瓦片源名

    Returns:
        各级别张数 {z: count}。
    """
    out = CACHE / src
    counts: dict[int, int] = {}
    for d in sorted(out.iterdir()):
        if d.is_dir() and d.name.isdigit():
            counts[int(d.name)] = sum(1 for _ in d.rglob("*.png"))
    size = sum(f.stat().st_size for f in out.rglob("*.png"))
    total = sum(counts.values())
    meta = {
        "zooms": {str(z): counts[z] for z in sorted(counts)},
        "tiles": total,
        "bytes": size,
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    payload = json.dumps(meta, ensure_ascii=False, indent=1)
    for d in (out, ROOT / "tiles" / src):
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / "_coverage.json").write_text(payload, encoding="utf-8")
        except OSError as e:
            print(f"[WARN] 覆盖信息写入 {d} 失败: {e}", flush=True)
    print(f"[统计] {src} 共 {total} 张，{size/1048576:.1f} MB", flush=True)
    print("       分级：" + " ".join(f"z{z}:{counts[z]}" for z in sorted(counts)), flush=True)
    return counts


def run(plan: Plan, src: str, workers: int) -> None:
    """有界提交地跑完整个清单。"""
    out = CACHE / src
    total = plan.count()
    t0 = time.time()
    last = 0
    inflight: set = set()

    def drain(block: bool) -> None:
        nonlocal last
        done, pending = wait(inflight, timeout=None if block else 0,
                             return_when=FIRST_COMPLETED)
        inflight.intersection_update(pending)
        for f in done:
            try:
                f.result()
            except Exception:  # noqa: BLE001 - 单张异常不影响整批
                pass
        if _done - last >= 500:
            last = _done
            el = time.time() - t0
            rate = _done / el if el else 0
            eta = (total - _done) / rate if rate else 0
            print(
                f"  进度 {_done}/{total} ({_done*100//max(1,total)}%) "
                f"新增{_ok} 跳过{_skip} 失败{_fail} | {rate:.0f} 张/秒 | 剩余 {eta/60:.1f} 分",
                flush=True,
            )

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for (z, x, y) in plan.jobs():
            inflight.add(ex.submit(fetch_one, src, z, x, y, out / str(z) / str(x) / f"{y}.png"))
            if len(inflight) >= workers * 8:
                drain(True)
        while inflight:
            drain(True)

    el = time.time() - t0
    print(
        f"[完成] {src} 新增 {_ok} 张，跳过已有 {_skip} 张，失败 {_fail} 张，"
        f"耗时 {el/60:.1f} 分钟",
        flush=True,
    )
    write_coverage(src)


def main() -> int:
    ap = argparse.ArgumentParser(description="批量下载离线瓦片（全国 / 城市 / 单点）")
    ap.add_argument("--region", default="", help="全国铺底：china 或 lon0,lat0,lon1,lat1")
    ap.add_argument("--zooms", default="", help="配合 --region 的级别，如 4-11")
    ap.add_argument("--cities", action="store_true", help="按内置城市清单加密")
    ap.add_argument("--city-list", default="", help="只下指定城市，逗号分隔，如 青岛,无锡")
    ap.add_argument("--city-tiers", default="", help="城市分档，如 50:12-14,20:15-16,8:17")
    ap.add_argument("--city-zooms", default="12-14", help="城市加密的级别，默认 12-14")
    ap.add_argument("--city-radius", type=float, default=20.0, help="城市半径 km，默认 20")
    ap.add_argument("--center", default="", help="单点深挖：WGS84 纬度,经度")
    ap.add_argument("--name", default="南京", help="区域名（仅用于日志）")
    ap.add_argument("--tiers", default="", help="单点档位，如 120:8-15,60:16-16")
    ap.add_argument("--source", default="amap_vector", choices=sorted(SOURCES))
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--clean-junk", action="store_true", help="删除远离目标区域的旧瓦片")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不下载")
    ap.add_argument("--reindex", action="store_true", help="只重新统计各级张数并写 _coverage.json")
    args = ap.parse_args()

    if args.reindex:
        write_coverage(args.source)
        return 0

    if not (args.region or args.cities or args.city_list or args.center):
        # 什么都不给时保持老行为：当前工作区
        args.center = "31.8746,118.8183"

    if args.clean_junk and args.center:
        lat_s, lon_s = args.center.split(",")
        glon, glat = wgs84_to_gcj02(float(lon_s), float(lat_s))
        rm = clean_junk(glon, glat, 300)
        print(f"[清理] 删除远离 {args.name} 的旧瓦片 {rm} 张", flush=True)

    plan = build_plan(args)
    print(f"[计划] 源={args.source} 共 {plan.count()} 张 -> {CACHE / args.source}", flush=True)
    for z, n in plan.per_zoom():
        print(f"        z{z:<2} {n:>8} 张", flush=True)

    if args.dry_run:
        return 0

    run(plan, args.source, args.workers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
