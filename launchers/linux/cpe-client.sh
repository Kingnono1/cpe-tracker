#!/usr/bin/env bash
# =====================================================================
# Linux 桌面快捷方式使用的启动/停止脚本
#
#   ./cpe-client.sh start   启动桌面窗口
#   ./cpe-client.sh stop    停止后台服务/窗口
# =====================================================================
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

case "${1:-start}" in
    start)
        exec "$ROOT/launchers/linux/run_desktop.sh"
        ;;
    stop)
        pkill -f "app.desktop" 2>/dev/null || true
        echo "[OK] 已请求停止 CPE Tracker"
        ;;
    *)
        echo "用法: $0 [start|stop]"
        exit 1
        ;;
esac
