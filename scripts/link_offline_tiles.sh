#!/usr/bin/env bash
# =====================================================================
# CPE Tracker - 把在线瓦片缓存（tiles/_cache）转成可被识别的离线瓦片源
#
# 背景：tiles/_cache 是「在线瓦片下载缓存」，目录名以下划线开头，
#       而扫描本地瓦片源的代码会**故意跳过**下划线开头的目录
#       （避免把缓存当成正式底图源）。所以只把图片放进 _cache，
#       断网后地图仍然是空白。
#
# 做法：为 _cache 下每个源建一个同级目录（tiles/amap_vector 等），
#       目录内的瓦片用**硬链接**指向缓存里的原文件 —— 不占额外空间。
#       已存在的文件跳过，所以下载新瓦片后再跑一次就是「增量补齐」。
#
# 用法：
#   ./scripts/link_offline_tiles.sh            # 增量补齐（默认）
#   ./scripts/link_offline_tiles.sh --force    # 删掉重建
#   ./scripts/link_offline_tiles.sh --copy     # 不用硬链接，直接复制（跨分区时用）
#
# 实现说明：链接动作放在 Python 里做。之前用 bash 循环（每张瓦片 fork
# mkdir+ln 两次），3 万张要跑好几分钟，容易被系统当成异常长任务掐掉；
# Python 的 os.link 单进程几百毫秒就完事。
# =====================================================================
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/tiles/_cache"
FORCE=0
MODE_LINK=1

for a in "$@"; do
    case "$a" in
        --force) FORCE=1 ;;
        --copy)  MODE_LINK=0 ;;
        -h|--help) sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "未知参数: $a"; exit 1 ;;
    esac
done

[ -d "$SRC" ] || { echo "[ERR] 没有找到 $SRC（还没有下载过任何在线瓦片）"; exit 1; }

exec python3 - "$ROOT" "$SRC" "$FORCE" "$MODE_LINK" <<'PY'
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
SRC = Path(sys.argv[2])
FORCE = sys.argv[3] == "1"
LINK = sys.argv[4] == "1"
EXTS = {".png", ".jpg", ".jpeg", ".webp"}

made_sources = 0
added_total = 0

for src_dir in sorted(p for p in SRC.iterdir() if p.is_dir()):
    # 必须至少有一个纯数字级别的子目录，才算有效 XYZ 瓦片源
    if not any(d.is_dir() and d.name.isdigit() for d in src_dir.iterdir()):
        print(f"[SKIP] {src_dir.name}（没有 z/x/y 结构，不是瓦片源）")
        continue

    dst = ROOT / "tiles" / src_dir.name
    if dst.exists() and FORCE:
        print(f"[INFO] 重建 {src_dir.name}")
        shutil.rmtree(dst)

    added = 0
    for cur, _dirs, files in os.walk(src_dir):
        rel_dir = Path(cur).relative_to(src_dir)
        for name in files:
            if Path(name).suffix.lower() not in EXTS:
                continue
            src_file = Path(cur) / name
            dst_file = dst / rel_dir / name
            if dst_file.exists():
                continue
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            if LINK:
                try:
                    os.link(src_file, dst_file)
                    added += 1
                    continue
                except OSError:
                    pass          # 跨文件系统等情况退回复制
            shutil.copy2(src_file, dst_file)
            added += 1

    total = sum(1 for p in dst.rglob("*") if p.suffix.lower() in EXTS)
    leaf = sorted(int(d.name) for d in dst.iterdir() if d.is_dir() and d.name.isdigit())
    span = f"{leaf[0]}-{leaf[-1]}" if leaf else "-"
    print(f"[OK]   tiles/{src_dir.name}  本次补 {added} 张，共 {total} 张（级别 {span}）")
    made_sources += 1
    added_total += added

print()
if added_total:
    print(f"[DONE] 共 {made_sources} 个离线源，本次新增 {added_total} 张")
else:
    print(f"[DONE] 共 {made_sources} 个离线源，已是最新（没有新增）")
if LINK:
    print("       硬链接：与 _cache 共用同一份数据，不占额外空间")
print("       重启服务后，地图「底图源」里会出现「本地 · xxx」选项")
PY
