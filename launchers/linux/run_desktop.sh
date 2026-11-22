#!/usr/bin/env bash
# =====================================================================
# CPE Tracker - Linux/macOS 桌面窗口启动
#
# 依赖：
#   pip install pywebview
#   Debian/Ubuntu/麒麟/UOS:
#     sudo apt install python3-gi gir1.2-webkit2-4.0
# =====================================================================
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT" || { echo "[ERR] 无法进入目录 $ROOT"; exit 1; }
export PYTHONPATH="$ROOT/src"
export OPEN_BROWSER=false
export PORT="${PORT:-8080}"

if ! python3 -c "import webview" >/dev/null 2>&1; then
    echo "[ERR] 缺少 pywebview。先执行："
    echo "      python3 -m pip install pywebview"
    echo "      sudo apt install python3-gi gir1.2-webkit2-4.0"
    exit 1
fi

exec python3 -m app.desktop
