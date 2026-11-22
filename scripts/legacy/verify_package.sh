#!/usr/bin/env bash
# =====================================================================
# 分发包自检：解压 → 首次启动（自动建 venv 装依赖）→ 测接口 → 实测按需下载 → 收尾
#
# 用法：
#   ./scripts/verify_package.sh                       # 默认找上一层的 cpe_tracker_portable_日期.zip
#   ./scripts/verify_package.sh /path/to/xxx.zip      # 指定包
#   PORT=8099 ./scripts/verify_package.sh             # 换端口（默认 8099，避开正在用的 8080）
#
# 它会使用 ~/.cache/pkgverify 作为解压目录，跑完自动删掉，不动你的工作目录。
# =====================================================================
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ZIP="${1:-$(dirname "$ROOT")/cpe_tracker_portable_$(date +%Y%m%d).zip}"
PORT="${PORT:-8099}"
WORK="${WORK:-$HOME/.cache/pkgverify}"
B="http://127.0.0.1:$PORT/api/v1"
PY="${PY:-python3}"

[ -f "$ZIP" ] || { echo "[ERR] 找不到压缩包：$ZIP"; exit 1; }
command -v unzip >/dev/null || { echo "[ERR] 需要 unzip"; exit 1; }

echo "[1/6] 解压到 $WORK"
/bin/rm -rf "$WORK"; mkdir -p "$WORK" "$HOME/.cache/tmp"
unzip -q "$ZIP" -d "$WORK" || { echo "[ERR] 解压失败"; exit 1; }
APP="$WORK/cpe_tracker"
[ -d "$APP" ] || APP="$(find "$WORK" -maxdepth 3 -name run_desktop.bat -printf '%h' -quit)"
[ -n "${APP:-}" ] && [ -f "$APP/launchers/linux/run_browser.sh" ] || { echo "[ERR] 包里没找到 launchers/linux/run_browser.sh"; exit 1; }
echo "      解压后：$(ls -a "$APP" | grep -v '^\.$\|^\.\.$' | tr '\n' ' ')"

# 清掉可能占着端口的残留
PID=$(ss -lptnH "sport = :$PORT" 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
[ -n "${PID:-}" ] && kill "$PID" 2>/dev/null && sleep 1

echo "[2/6] 首次启动（会自动建 .venv 并装依赖，约 1 分钟）"
cd "$APP" || exit 1
export TMPDIR="$HOME/.cache/tmp"
(setsid nohup env PORT="$PORT" OPEN_BROWSER=false ./launchers/linux/run_browser.sh > "$WORK/run.log" 2>&1 < /dev/null &)
READY=0
for _ in $(seq 1 240); do
    sleep 1
    if curl -s --noproxy '*' -m 2 "$B/health" >/dev/null 2>&1; then READY=1; break; fi
done
[ "$READY" = "1" ] || { echo "[ERR] 服务没起来，日志尾部："; tail -20 "$WORK/run.log"; exit 1; }
curl -s --noproxy '*' -m 5 "$B/health" | head -c 120; echo

echo "[3/6] 界面版本与左右分栏"
curl -s --noproxy '*' -m 5 "http://127.0.0.1:$PORT/" \
  | grep -o 'dock-left\|dock-right\|设备与数据\|v2\.[0-9]' | sort -u | tr '\n' ' '; echo

echo "[4/6] 底图源（没有本地瓦片时应只有在线源）"
curl -s --noproxy '*' -m 8 "$B/map/config" \
  | $PY -c "import json,sys;d=json.load(sys.stdin);[print('  ',s['kind'],'|',s['name'],'|',s['detail']) for s in d['sources']]"

echo "[5/6] 按需下载实测（包头 2km / z15-16）"
curl -s --noproxy '*' -m 20 -X POST "$B/map/download/plan" -H 'Content-Type: application/json' \
     -d '{"lat":40.58,"lon":110.02,"radius_km":2,"zoom_min":15,"zoom_max":16}'; echo
curl -s --noproxy '*' -m 20 -X POST "$B/map/download/start" -H 'Content-Type: application/json' \
     -d '{"lat":40.58,"lon":110.02,"radius_km":2,"zoom_min":15,"zoom_max":16}' >/dev/null
for _ in $(seq 1 90); do
    sleep 2
    S=$(curl -s --noproxy '*' -m 5 "$B/map/download/status")
    echo "$S" | grep -q '"state":"running"' || break
done
echo "$S" | $PY -c "import json,sys;d=json.load(sys.stdin);print('  ',d['state'],f\"{d['done']}/{d['total']}\",'ok',d['ok'],'fail',d['fail'],'|',d['message'])"
if [ -d "$APP/tiles" ]; then
    echo "   tiles/ 已自建，瓦片 $(find "$APP/tiles" -name '*.png' | wc -l) 张"
else
    echo "   !! tiles/ 没有被创建"
fi
curl -s --noproxy '*' -m 8 "$B/map/config" \
  | $PY -c "import json,sys;d=json.load(sys.stdin);[print('   出现本地源:',s['id'],'|',s['detail']) for s in d['sources'] if s['kind']=='offline']"

echo "[6/6] 日志检查并收尾"
echo "   报错行数：$(grep -icE 'traceback|error' "$WORK/run.log")"
PID=$(ss -lptnH "sport = :$PORT" 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
[ -n "${PID:-}" ] && kill "$PID" 2>/dev/null
sleep 1
/bin/rm -rf "$WORK"
echo "[OK] 自检完成，测试目录已清理"
