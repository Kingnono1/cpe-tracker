#!/usr/bin/env bash
# =====================================================================
# 安装 / 卸载 桌面客户端快捷方式
#
#   ./scripts/install_client.sh            安装（桌面图标 + 应用菜单）
#   ./scripts/install_client.sh --uninstall 卸载
#
# 说明：快捷方式里写的是**当前目录的绝对路径**。以后若把整个文件夹搬走，
#       重新跑一次本脚本即可（不要手动改 .desktop，容易漏）。
# =====================================================================
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESK_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/桌面")"
NAME="cpe-tracker.desktop"
ICON="$ROOT/assets/icon.png"

if [ "${1:-}" = "--uninstall" ]; then
    /bin/rm -f "$APP_DIR/$NAME" "$DESK_DIR/$NAME"
    command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APP_DIR" 2>/dev/null
    echo "[OK] 已卸载快捷方式（程序本体没动）"
    exit 0
fi

chmod +x "$ROOT/cpe-client.sh" 2>/dev/null
[ -f "$ICON" ] || { echo "[ERR] 缺少图标 $ICON"; exit 1; }
mkdir -p "$APP_DIR"

# 必须带 .desktop 后缀，否则 desktop-file-validate 会以「扩展名不对」报错
TMP="$(mktemp --suffix=.desktop)"
cat > "$TMP" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=CPE 轨迹追踪
Name[zh_CN]=CPE 轨迹追踪
GenericName=CPE Tracker
Comment=CPE 实时路测轨迹追踪客户端（离线地图可用）
Comment[zh_CN]=CPE 实时路测轨迹追踪客户端（离线地图可用）
Exec=$ROOT/cpe-client.sh start
TryExec=$ROOT/cpe-client.sh
Path=$ROOT
Icon=$ICON
Terminal=false
Categories=Network;
StartupNotify=true
StartupWMClass=CPE-Tracker
Actions=Stop;

[Desktop Action Stop]
Name=停止后台服务
Name[zh_CN]=停止后台服务
Exec=$ROOT/cpe-client.sh stop
EOF

if command -v desktop-file-validate >/dev/null 2>&1; then
    if ! desktop-file-validate "$TMP"; then
        echo "[WARN] desktop-file-validate 报错（多数情况不影响使用）"
    fi
fi

install -m 755 "$TMP" "$APP_DIR/$NAME"
/bin/rm -f "$TMP"

# 桌面副本：部分桌面环境需要标记为「可信」才允许双击运行
if [ -d "$DESK_DIR" ]; then
    install -m 755 "$APP_DIR/$NAME" "$DESK_DIR/$NAME"
    command -v gio >/dev/null 2>&1 && gio set "$DESK_DIR/$NAME" metadata::trusted true 2>/dev/null
    echo "[OK] 桌面图标：$DESK_DIR/$NAME"
fi

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APP_DIR" 2>/dev/null
echo "[OK] 应用菜单：$APP_DIR/$NAME"
echo "[OK] 双击即可启动；右键图标有「停止后台服务」"
