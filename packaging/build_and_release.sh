#!/usr/bin/env bash
# 一键构建 deb 并生成 BUILD-INFO + sha256（在 WSL 的 Debian 11 环境执行）。
#
# 用法（在 WSL 终端）：
#   cd /mnt/d/Project/Workbuddy_proj/Prj3_Tracer/cpe_tracker
#   bash packaging/build_and_release.sh
#
# 它会：
#   1. 调用 build_deb.sh 构建 deb
#   2. 计算 sha256 写入 .sha256 文件
#   3. 生成 BUILD-INFO.md（版本号、sha256、大小、构建环境）
#   4. 打印产物路径，供后续发布 GitHub Release 使用

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(tr -d '\r' < "$ROOT/VERSION" | head -n1)"
ARCH="$(dpkg --print-architecture)"
OUT="$ROOT/../release"
DEB="$OUT/CPE-Tracker-$VERSION-$ARCH.deb"
SHA="$DEB.sha256"
INFO="$OUT/CPE-Tracker-$VERSION-BUILD-INFO.md"

echo "[RELEASE] 开始构建 CPE-Tracker $VERSION ($ARCH)"

# 1. 构建 deb
bash "$ROOT/packaging/build_deb.sh"

if [ ! -f "$DEB" ]; then
    echo "[ERR] 未找到产物 $DEB，构建失败。" >&2
    exit 1
fi

# 2. sha256
SHA256="$(sha256sum "$DEB" | awk '{print $1}')"
SIZE="$(stat -c '%s' "$DEB")"
printf '%s  %s\n' "$SHA256" "$(basename "$DEB")" > "$SHA"

GLIBC_BUILD="$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print $2}')"
GLIBC_BUILD="${GLIBC_BUILD:-2.31}"
PYVER="$(python3 --version 2>&1 | awk '{print $2}')"
PYINST_VER="$(python3 -m PyInstaller --version 2>/dev/null || echo unknown)"
BUILD_DATE="$(date +%F)"

# 3. BUILD-INFO.md
cat > "$INFO" <<EOF
# CPE-Tracker $VERSION deb 构建记录

- 产物：\`$(basename "$DEB")\`
- 构建时间：$BUILD_DATE
- 版本：$VERSION
- 架构：$ARCH
- 构建机：Debian 11（chroot，glibc $GLIBC_BUILD）
- Python：$PYVER
- PyInstaller：$PYINST_VER
- SHA256：\`$SHA256\`
- 文件大小：$(printf "%'d" "$SIZE") 字节

## 本版新增

- 悬停路测点显示到参考点（输入经纬度）的直线距离。
- 单击路测点收藏（经纬度/RSRP/SINR/PCI/距离），可写备注，收藏持久化。
- 新增 PCI 着色指标：无 PCI（未接入）灰色，有 PCI 绿色。
- 经纬度/IP/账号输入框聚焦后按空格唤起历史记录。
- CPE 断联后检测数据停滞并自动重连，不再重复保存旧数据。
- 连接设备/切换数据源保留当前路测会话，导出不再归零。

## 安装

\`\`\`bash
sudo apt-get install -y ./$(basename "$DEB")
\`\`\`

安装后从应用菜单启动，或运行 \`cpe-tracker\`。
EOF

echo ""
echo "=================================================="
echo "[RELEASE] 完成！产物如下："
echo "  deb:   $DEB"
echo "  sha:   $SHA"
echo "  info:  $INFO"
echo "  SHA256: $SHA256"
echo "=================================================="
