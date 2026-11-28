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
#   DEBIAN_MIRROR   debootstrap 镜像（国内可换 http://mirrors.tuna.tsinghua.edu.cn/debian）
#   SKIP_APT_UPDATE 置 1 跳过 chroot 内 apt update（依赖已装好的重复打包加速）

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(tr -d '\r' < "$ROOT/VERSION" | head -n1)"
ARCH="$(dpkg --print-architecture)"
CHROOT="/srv/chroot-debian11"
MIRROR="${DEBIAN_MIRROR:-http://deb.debian.org/debian}"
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

# 写死 chroot 的 apt 源：Debian 11 已 EOL，bullseye-security 已归档（404），
# 只保留 main + updates，避免装依赖时拉 security 源报 404。
echo "[2.5/6] 配置 chroot apt 源（国内镜像，剔除已归档的 security 源）..."
sudo tee "$CHROOT/etc/apt/sources.list" > /dev/null <<EOF
deb ${DEBIAN_APT_MIRROR:-http://mirrors.tuna.tsinghua.edu.cn/debian} bullseye main
deb ${DEBIAN_APT_MIRROR:-http://mirrors.tuna.tsinghua.edu.cn/debian} bullseye-updates main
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
    libgtk-3-0 gir1.2-gtk-3.0 \
    libwebkit2gtk-4.0-37 gir1.2-webkit2-4.0 \
    gir1.2-soup-2.4 \
    libgirepository-1.0-1 \
    librsvg2-2 librsvg2-common \
    libnotify4 zenity

# 独立 venv 装 PyInstaller 及项目依赖。
# venv 存在也强制跑一次 pip install：pip 会跳过已满足的包（成本低），
# 但能保证项目新增依赖时自动补齐，避免复用旧 venv 导致包缺模块。
if [ ! -d "$VENV_IN" ]; then
    echo "    -> 首次创建构建 venv ..."
    python3 -m venv "$VENV_IN"
    "$VENV_IN/bin/pip" install --upgrade pip >/dev/null 2>&1 || true
fi
echo "    -> 校验/补齐构建 venv 依赖 ..."
"$VENV_IN/bin/pip" install \
    pyinstaller fastapi 'uvicorn[standard]' httpx pydantic pydantic-settings \
    loguru python-multipart pycryptodome pywebview eval_type_backport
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

## 安装

\`\`\`bash
sudo apt-get install -y ./$(basename "$DEB")
\`\`\`

安装后从应用菜单启动，或运行 \`cpe-tracker\`。
EOF

echo ""
echo "=================================================="
echo "[DEB] ✅ 构建完成！产物："
echo "  deb:   $DEB"
echo "  sha:   $DEB.sha256"
echo "  info:  $INFO"
echo "  SHA256: $SHA256"
echo "=================================================="
