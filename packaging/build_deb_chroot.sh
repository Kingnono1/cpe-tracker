#!/usr/bin/env bash
# 一键构建 CPE-Tracker deb（含 Debian 11 chroot 环境管理 + 产物校验）。
#
# 设计目标：以后每次发版，只需在 WSL 里跑这一条命令：
#   bash packaging/build_deb_chroot.sh
#
# 特性：
#   - 首次运行自动 debootstrap 拉取 Debian 11 (bullseye) 到 /srv/chroot-debian11
#   - 在 chroot 里建一个独立 venv 装构建依赖，装好后永久复用（不重复下载）
#   - 每次只做「同步源码 -> 构建 -> 计算 sha256 -> 生成 BUILD-INFO」
#   - 产物统一输出到仓库外的 release/，并生成 .deb + .sha256 + BUILD-INFO.md
#   - 失败时自动清理 chroot 挂载点，不残留
#
# 可选环境变量：
#   DEBIAN_MIRROR          debootstrap 镜像（默认 https://mirrors.aliyun.com/debian，国内快）
#   DEBIAN_ARCHIVE_MIRROR  chroot 内 apt 源（默认 aliyun 国内镜像）
#   SKIP_APT_UPDATE        置 1 跳过 chroot 内 apt update（依赖已装好的重复打包加速）
#
# 重要：麒麟桌面 V10 的 glibc 是 2.31，必须用 Debian 11 (bullseye) 构建。
# bullseye 已 EOL（2026-08-31）：国内镜像的 security 二进制已被删（404），
# 但 aliyun 的 main 已合并 security 更新包、文件完整，故默认单用 aliyun main。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(tr -d '\r' < "$ROOT/VERSION" | head -n1)"
ARCH="$(dpkg --print-architecture)"
CHROOT="/srv/chroot-debian11"
# bullseye 已 EOL（2026-08-31），官方 deb.debian.org 已撤包。实测 aliyun 的
# bullseye main 仍保留全部包（含合并的 security 更新包），文件完整、国内快。
# 默认走 aliyun，可用 DEBIAN_MIRROR 覆盖为 archive.debian.org。
MIRROR="${DEBIAN_MIRROR:-https://mirrors.aliyun.com/debian}"
OUT="$ROOT/../release"
SRC_IN="/opt/cpe-src"
VENV_IN="/opt/cpe-venv"

echo "=================================================="
echo "[DEB] CPE-Tracker $VERSION ($ARCH)  —  Debian 11 chroot 构建"
echo "=================================================="

# 兜底：脚本退出时卸载 chroot 挂载点，避免残留
cleanup_mounts() {
    sudo umount "$CHROOT/proc" 2>/dev/null || true
    sudo umount "$CHROOT/sys" 2>/dev/null || true
    sudo umount "$CHROOT/dev" 2>/dev/null || true
}
trap cleanup_mounts EXIT

# ---- 1. 确保 debootstrap 可用 ----
if ! command -v debootstrap >/dev/null 2>&1; then
    echo "[1/6] 安装 debootstrap ..."
    sudo apt-get update -y
    sudo apt-get install -y debootstrap
fi

# ---- 2. 首次拉取 Debian 11 chroot（已存在则复用） ----
if [ ! -f "$CHROOT/etc/debian_version" ]; then
    echo "[2/6] debootstrap 拉取 Debian 11 bullseye（仅首次，约 300MB）..."
    sudo debootstrap --arch "$ARCH" bullseye "$CHROOT" "$MIRROR"
else
    echo "[2/6] chroot 已存在，复用 $CHROOT"
fi

# 写死 chroot 的 apt 源。
# 关键背景：Debian 11 bullseye 已于 2026-08-31 EOL。实测发现：
#   - 官方 archive.debian.org：bullseye 的 main + security 二进制都完整（国外，慢）。
#   - 国内镜像（aliyun/ustc 等）：main 包仍在，但 bullseye-security 的二进制
#     已被删除（索引在、文件 404）。
#   - 阿里云的 bullseye main 特殊：它把 security/updates 的更新包（如
#     libgtk-3-0 3.24.24-4+deb11u4、libwebkit2gtk 2.44.2-1~deb11u1）合并进了
#     main 的 pool/main 路径，文件完整可下载。因此只用 aliyun 的 main 源即可
#     装齐 GTK/WebKit 图形运行时，且国内速度快。
#
# 因此默认：单用 aliyun 的 bullseye main（含合并的更新包），不再单挂 security
# 源（其二进制已 404，会导致 apt 报 Failed to fetch）。
#
# 统一用 [trusted=yes] 跳过 EOL 后已过期的 Release 签名校验（否则 apt 报
# EXPKEYSIG 拒绝安装）。
echo "[2.5/6] 配置 chroot apt 源（aliyun main，已合并 bullseye 更新包）..."
sudo tee "$CHROOT/etc/apt/sources.list" > /dev/null <<EOF
deb [trusted=yes] ${DEBIAN_ARCHIVE_MIRROR:-https://mirrors.aliyun.com/debian} bullseye main
EOF
# pip 也走国内镜像
sudo mkdir -p "$CHROOT/root/.pip"
sudo tee "$CHROOT/root/.pip/pip.conf" > /dev/null <<'EOF'
[global]
index-url = https://pypi.tuna.tsinghua.edu.cn/simple
EOF

# ---- 3. 挂载 /proc /sys /dev ----
echo "[3/6] 挂载 chroot 虚拟文件系统 ..."
sudo mount -t proc proc "$CHROOT/proc" 2>/dev/null || true
sudo mount -t sysfs sys "$CHROOT/sys" 2>/dev/null || true
sudo mount --bind /dev "$CHROOT/dev" 2>/dev/null || true

# ---- 4. chroot 内准备构建依赖（venv 复用，不重复装） ----
echo "[4/6] 准备 chroot 内构建环境 ..."
sudo chroot "$CHROOT" /bin/bash -s <<'INNER'
set -e
export DEBIAN_FRONTEND=noninteractive
SRC_IN=/opt/cpe-src
VENV_IN=/opt/cpe-venv

# 修复可能的 dpkg 中断状态（上次安装被打断时遗留）
dpkg --configure -a 2>/dev/null || true

if [ "${SKIP_APT_UPDATE:-0}" != "1" ]; then
    apt-get update -y
fi
# 系统级基础包（首次装，之后跳过）。错误不再吞掉，便于定位。
# 注意：除 Python 工具链外，还必须装 pywebview 的图形运行时依赖，
# 否则 PyInstaller 打出来的包缺少 GTK/WebKit/GI 动态库，deb 偏小、
# 安装后无法弹窗。这就是 v2.13.0 包从 52MB 掉到 16MB 的根因。
apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip dpkg-dev binutils \
    libpython3.9 ca-certificates curl \
    python3-gi \
    libgtk-3-0 gir1.2-gtk-3.0 \
    libwebkit2gtk-4.0-37 gir1.2-webkit2-4.0 \
    gir1.2-soup-2.4 \
    libgirepository-1.0-1 \
    librsvg2-2 librsvg2-common \
    libnotify4 zenity

# 关键自检：GTK/WebKit/GI 图形运行时必须真实存在于 chroot，
# 否则 PyInstaller 收集不到，会产出 16MB 的缺库坏包（v2.13.0 的教训）。
echo "    -> 自检图形运行时 ..."
MISSING_GFX=0
for _so in /usr/lib/x86_64-linux-gnu/libgtk-3.so.0 \
           /usr/lib/x86_64-linux-gnu/libgdk-3.so.0 \
           /usr/lib/x86_64-linux-gnu/libwebkit2gtk-4.0.so.37 \
           /usr/lib/x86_64-linux-gnu/libgirepository-1.0.so.1 \
           /usr/lib/x86_64-linux-gnu/librsvg-2.so.2 \
           /usr/lib/x86_64-linux-gnu/girepository-1.0/Gtk-3.0.typelib \
           /usr/lib/x86_64-linux-gnu/girepository-1.0/WebKit2-4.0.typelib; do
    if [ -e "$_so" ]; then
        echo "      [ OK ] $_so"
    else
        echo "      [MISS] $_so"
        MISSING_GFX=1
    fi
done
if [ "$MISSING_GFX" -ne 0 ]; then
    echo ""
    echo "  [ERR] chroot 内图形运行时缺失！这会导致 PyInstaller 收集不到 GTK/WebKit 库，"
    echo "        产出缺库坏包。请检查 apt 源是否正确指向 archive.debian.org（bullseye 已 EOL）。"
    echo "        若首次拉取 chroot 后源仍不生效，请删除旧 chroot 重新构建："
    echo "          sudo rm -rf /srv/chroot-debian11"
    echo "        然后重新运行本脚本。"
    exit 1
fi

# 关键自检 2：Python 层必须能 import gi（依赖 python3-gi 包），否则
# PyInstaller 的 --hidden-import gi / get_gi_typelibs 都无从收集，
# 即使上面的 .so/.typelib 文件都在，_internal 里照样没有 gi 模块。
if ! python3 -c "import gi; import gi.repository.Gtk; import gi.repository.WebKit2" 2>/dev/null; then
    echo ""
    echo "  [ERR] chroot 内 Python 无法 import gi / gi.repository.Gtk / WebKit2！"
    echo "        这是缺少 python3-gi 包导致的。即使 .so/.typelib 文件存在，"
    echo "        PyInstaller 也收集不到 gi 模块和 GTK 库。请确认已安装 python3-gi。"
    exit 1
fi
echo "      [ OK ] Python 可 import gi / gi.repository.Gtk / gi.repository.WebKit2"

# 独立 venv 装 PyInstaller 及项目依赖。
# 关键：必须用 --system-site-packages，让 venv 内的 Python 能 import 系统
# 装的 python3-gi（gi 是 apt 包，不是 pip 包，普通 venv 看不到它）。否则
# PyInstaller 的 --hidden-import gi / get_gi_typelibs 在 venv 里 import 不到
# gi，_internal 里就没有 gi 模块和 GTK 库，deb 掉到 16MB。
if [ ! -d "$VENV_IN" ]; then
    echo "    -> 首次创建构建 venv（--system-site-packages）..."
    python3 -m venv --system-site-packages "$VENV_IN"
    "$VENV_IN/bin/pip" install --upgrade pip >/dev/null 2>&1 || true
else
    echo "    -> 复用构建 venv $VENV_IN"
fi
echo "    -> 校验/补齐构建 venv 依赖 ..."
# 注意：openpyxl 用于统一导入导出（backup.py 生成多 sheet 的 xlsx），
# 漏装会导致 PyInstaller 不收集它，信创 Linux 上点「统一导出」报 ModuleNotFoundError -> HTTP 500。
"$VENV_IN/bin/pip" install \
    pyinstaller fastapi 'uvicorn[standard]' httpx pydantic pydantic-settings \
    loguru python-multipart pycryptodome pywebview eval_type_backport openpyxl

# 自检 3：用「构建实际使用的 venv Python」确认能 import gi，而不是系统
# python3。这是之前漏掉的——自检2用系统 python3 通过了，但 venv Python
# （不带 system-site-packages 时）其实 import 不到 gi。
if ! "$VENV_IN/bin/python" -c "import gi; import gi.repository.Gtk; import gi.repository.WebKit2" 2>/dev/null; then
    echo ""
    echo "  [ERR] venv 内的 Python 无法 import gi！venv 未启用 system-site-packages，"
    echo "        看不到系统装的 python3-gi。请删除旧 venv 后重跑："
    echo "          sudo rm -rf /opt/cpe-venv"
    echo "        脚本已改为 --system-site-packages 创建 venv，重建后即正常。"
    exit 1
fi
echo "      [ OK ] venv Python 可 import gi / gi.repository.Gtk / gi.repository.WebKit2"
INNER

# ---- 5. 同步源码进 chroot 并构建 ----
echo "[5/6] 同步源码并构建 ..."
sudo rm -rf "$CHROOT$SRC_IN"
sudo mkdir -p "$CHROOT$SRC_IN" "$CHROOT/opt/release"
sudo cp -a "$ROOT/." "$CHROOT$SRC_IN/"

sudo chroot "$CHROOT" /bin/bash -s <<'INNER'
set -e
export PATH=/opt/cpe-venv/bin:$PATH
cd /opt/cpe-src
bash packaging/build_deb.sh
INNER

# ---- 6. 取回产物并生成校验文件 ----
echo "[6/6] 取回产物并生成校验 ..."
mkdir -p "$OUT"
sudo cp -a "$CHROOT/opt/release/." "$OUT/" 2>/dev/null || true

DEB="$OUT/CPE-Tracker-$VERSION-$ARCH.deb"
if [ ! -f "$DEB" ]; then
    echo "[ERR] 未找到产物 $DEB，构建失败。" >&2
    exit 1
fi

SHA256="$(sha256sum "$DEB" | awk '{print $1}')"
SIZE="$(stat -c '%s' "$DEB")"
printf '%s  %s\n' "$SHA256" "$(basename "$DEB")" > "$DEB.sha256"

BUILD_DATE="$(date +%F)"
INFO="$OUT/CPE-Tracker-$VERSION-BUILD-INFO.md"
cat > "$INFO" <<EOF
# CPE-Tracker $VERSION deb 构建记录

- 产物：\`$(basename "$DEB")\`
- 构建时间：$BUILD_DATE
- 版本：$VERSION
- 架构：$ARCH
- 构建机：Debian 11（chroot，glibc 2.31）
- Python：3.9
- SHA256：\`$SHA256\`
- 文件大小：$(printf "%'d" "$SIZE") 字节

## 本版新增

- 修复麒麟（Kylin/UKUI）安装后「图标消失」与「打开是网页版」问题。
  - 补全 GTK/WebKit 图形运行时，独立窗口正常弹出、不再降级浏览器；
  - 图标铺到 hicolor 16~256 多尺寸目录，覆盖麒麟菜单/任务栏/桌面查找；
  - 启动与 postinst 清理 UKUI 图标缓存，升级后图标立即生效。

## 安装

\`\`\`bash
sudo apt-get install -y ./$(basename "$DEB")
\`\`\`

安装后从应用菜单启动，或运行 \`cpe-tracker\`。
EOF

# ---- 7. 构建后校验（防止再次出现缺图形运行时/缺图标的坏包） ----
echo ""
echo "[DEB] 校验产物完整性 ..."
VERIFY_WORK="$(mktemp -d)"
VERIFY_DEBROOT="$VERIFY_WORK/root"
FAIL=0

dpkg-deb -x "$DEB" "$VERIFY_DEBROOT"
INTERNAL="$VERIFY_DEBROOT/opt/cpe-tracker/_internal"

# 7.1 大小下限：完整图形运行时的包应 > 40MB（缺库时只有 ~16MB）
MIN_SIZE=$((40 * 1024 * 1024))
if [ "$SIZE" -lt "$MIN_SIZE" ]; then
    echo "  [FAIL] deb 仅 $(printf "%'d" "$SIZE") 字节（< 40MB），疑似缺 GTK/WebKit 图形运行时！"
    FAIL=1
else
    echo "  [ OK ] deb 大小 $(printf "%'d" "$SIZE") 字节，图形运行时应已打包"
fi

# 7.2 关键图形运行时：gi 模块 + GTK 动态库
for needle in "gi" "libgtk-3.so.0" "libgdk-3.so.0"; do
    if [ -e "$INTERNAL/$needle" ]; then
        echo "  [ OK ] 含 $needle"
    else
        echo "  [FAIL] 缺少 $needle"
        FAIL=1
    fi
done

# 7.3 gi typelib（pywebview GTK 后端必需）
if [ -d "$INTERNAL/gi_typelibs" ] && [ -n "$(ls -A "$INTERNAL/gi_typelibs" 2>/dev/null)" ]; then
    echo "  [ OK ] gi_typelibs 非空（$(ls "$INTERNAL/gi_typelibs" | wc -l) 个）"
else
    echo "  [FAIL] gi_typelibs 缺失或为空"
    FAIL=1
fi

# 7.4 图标多尺寸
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
    echo "[DEB] ❌ 校验未通过，产物可能缺失图形运行时或图标，请检查后重新构建。"
    exit 1
fi

echo ""
echo "=================================================="
echo "[DEB] ✅ 构建完成且校验通过！产物："
echo "  deb:   $DEB"
echo "  sha:   $DEB.sha256"
echo "  info:  $INFO"
echo "  SHA256: $SHA256"
echo "=================================================="
