#!/usr/bin/env python3
"""补抓项目城市 + 青海州府里零散缺失的瓦片（跑完自动汇报）。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from download_tiles import CITIES, fetch_one, tile_range, wgs84_to_gcj02  # noqa: E402

base = ROOT / "tiles/_cache/amap_vector"
cmap = {c[0]: (c[1], c[2]) for c in CITIES}
groups = [
    (["青岛", "包头", "日喀则", "佛山", "连云港", "无锡"],
     [(12, 50), (13, 50), (14, 50), (15, 20), (16, 20), (17, 8)]),
    (["西宁", "海东", "格尔木", "德令哈", "共和", "玉树"],
     [(12, 25), (13, 25), (14, 25), (15, 12), (16, 12)]),
]

missing, seen = [], set()
for names, tiers in groups:
    for n in names:
        lat, lon = cmap[n]
        glon, glat = wgs84_to_gcj02(lon, lat)
        for z, km in tiers:
            x0, y0, x1, y1 = tile_range(glon, glat, z, km)
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    if (z, x, y) in seen:
                        continue
                    p = base / str(z) / str(x) / f"{y}.png"
                    if p.exists() and p.stat().st_size > 100:
                        continue
                    seen.add((z, x, y))
                    missing.append((z, x, y))

print(f"待补 {len(missing)} 张", flush=True)
ok = 0
for z, x, y in missing:
    if fetch_one("amap_vector", z, x, y, base / str(z) / str(x) / f"{y}.png", retries=6) == "ok":
        ok += 1
print(f"补回 {ok} / {len(missing)} 张", flush=True)
