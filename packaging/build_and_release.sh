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

- 修复麒麟（Kylin/UKUI）安装后「图标消失」与「打开是网页版」问题。
  - 补全 GTK/WebKit 图形运行时（b94a988），独立窗口正常弹出、不再降级浏览器；
  - 图标铺到 hicolor 16~256 多尺寸目录，覆盖麒麟菜单/任务栏/桌面查找；
  - 启动与 postinst 清理 UKUI 图标缓存，升级后图标立即生效。

## 安装

\`\`\`bash
sudo apt-get install -y ./$(basename "$DEB")
\`\`\`

安装后从应用菜单启动，或运行 \`cpe-tracker\`。
EOF

# ---- 4. 构建后校验（防止再次出现缺图形运行时/缺图标的坏包） ----
echo ""
echo "[RELEASE] 校验产物完整性 ..."
VERIFY_WORK="$(mktemp -d)"
VERIFY_DEBROOT="$VERIFY_WORK/root"
FAIL=0

dpkg-deb -x "$DEB" "$VERIFY_DEBROOT"
INTERNAL="$VERIFY_DEBROOT/opt/cpe-tracker/_internal"

# 4.1 大小下限：完整图形运行时的包应 > 40MB（缺库时只有 ~16MB）
MIN_SIZE=$((40 * 1024 * 1024))
if [ "$SIZE" -lt "$MIN_SIZE" ]; then
    echo "  [FAIL] deb 仅 $(printf "%'d" "$SIZE") 字节（< 40MB），疑似缺 GTK/WebKit 图形运行时！"
    FAIL=1
else
    echo "  [ OK ] deb 大小 $(printf "%'d" "$SIZE") 字节，图形运行时应已打包"
fi

# 4.2 关键图形运行时：gi 模块 + GTK 动态库
for needle in "gi" "libgtk-3.so.0" "libgdk-3.so.0"; do
    if [ -e "$INTERNAL/$needle" ]; then
        echo "  [ OK ] 含 $needle"
    else
        echo "  [FAIL] 缺少 $needle"
        FAIL=1
    fi
done

# 4.3 gi typelib（pywebview GTK 后端必需）
if [ -d "$INTERNAL/gi_typelibs" ] && [ -n "$(ls -A "$INTERNAL/gi_typelibs" 2>/dev/null)" ]; then
    echo "  [ OK ] gi_typelibs 非空（$(ls "$INTERNAL/gi_typelibs" | wc -l) 个）"
else
    echo "  [FAIL] gi_typelibs 缺失或为空"
    FAIL=1
fi

# 4.4 图标多尺寸
ICON_CNT=$(find "$VERIFY_DEBROOT/usr/share/icons/hicolor" -name "cpe-tracker.png" 2>/dev/null | wc -l)
if [ "$ICON_CNT" -ge 7 ]; then
    echo "  [ OK ] 图标已铺到 hicolor 多尺寸目录（$ICON_CNT 个）"
else
    echo "  [FAIL] 图标仅 $ICON_CNT 个尺寸目录（应 >=7），麒麟可能图标消失"
    FAIL=1
fi

rm -rf "$VERIFY_WORK"

if [ "$FAIL" -ne 0 ]; then
    echo ""
    echo "[RELEASE] ❌ 校验未通过，产物可能缺失图形运行时或图标，请检查后重新构建。"
    exit 1
fi

echo ""
echo "=================================================="
echo "[RELEASE] ✅ 完成且校验通过！产物如下："
echo "  deb:   $DEB"
echo "  sha:   $SHA"
echo "  info:  $INFO"
echo "  SHA256: $SHA256"
echo "=================================================="
