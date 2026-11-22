#!/usr/bin/env bash
# 构建 Ubuntu / Debian 安装包（在 Linux 或 WSL 中执行）。
#
# 一次性依赖：
#   python3 -m pip install --user --break-system-packages \
#       pyinstaller fastapi "uvicorn[standard]" httpx pydantic pydantic-settings \
#       loguru python-multipart pycryptodome
#
# 用法：
#   bash packaging/build_deb.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(cat "$ROOT/VERSION")"
WORK="${TMPDIR:-/tmp}/cpebuild"
DIST="$WORK/dist"
DEBROOT="$WORK/debroot"
OUT="$ROOT/../release"

echo "[DEB] CPE-Tracker $VERSION"
rm -rf "$WORK"

python3 -m PyInstaller --noconfirm --clean --onedir --name cpe-tracker \
    --paths "$ROOT/src" --collect-submodules uvicorn \
    --add-data "$ROOT/web:web" \
    --add-data "$ROOT/assets:assets" \
    --add-data "$ROOT/VERSION:." \
    --distpath "$DIST" --workpath "$WORK/work" --specpath "$WORK/spec" \
    "$ROOT/src/app/desktop.py"

mkdir -p "$DEBROOT/DEBIAN" "$DEBROOT/opt" "$DEBROOT/usr/bin" \
         "$DEBROOT/usr/share/applications" \
         "$DEBROOT/usr/share/icons/hicolor/256x256/apps"

cp -a "$DIST/cpe-tracker" "$DEBROOT/opt/cpe-tracker"
cp "$ROOT/assets/icon.png" "$DEBROOT/usr/share/icons/hicolor/256x256/apps/cpe-tracker.png"
ln -sf /opt/cpe-tracker/cpe-tracker "$DEBROOT/usr/bin/cpe-tracker"

cat > "$DEBROOT/usr/share/applications/cpe-tracker.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=CPE 实时路测轨迹追踪
Comment=CPE 路测轨迹与信号质量记录
Exec=/opt/cpe-tracker/cpe-tracker
Icon=cpe-tracker
Terminal=false
Categories=Utility;Network;
EOF

SIZE="$(du -sk "$DEBROOT/opt/cpe-tracker" | cut -f1)"
cat > "$DEBROOT/DEBIAN/control" <<EOF
Package: cpe-tracker
Version: $VERSION
Section: utils
Priority: optional
Architecture: amd64
Maintainer: CPE Tracker <noreply@local>
Installed-Size: $SIZE
Depends: libc6, libgcc-s1, xdg-utils
Description: CPE real-time drive-test tracker
 Local web app that polls a CPE over HTTP, draws RSRP/SINR quality
 colored tracks on an offline-capable map, and exports CSV/KML.
 .
 Data is stored in ~/.cpe-tracker. The UI opens in your default browser.
EOF

mkdir -p "$OUT"
dpkg-deb --build --root-owner-group "$DEBROOT" "$OUT/CPE-Tracker-$VERSION-amd64.deb"
echo "[DEB] done -> $OUT/CPE-Tracker-$VERSION-amd64.deb"
