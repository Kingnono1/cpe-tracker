#!/usr/bin/env bash
# 在 WSL 里重建 Debian 11 (bullseye) chroot 并完成 deb 构建。
#
# 背景：WSL 宿主是 Debian trixie/sid（glibc 太新），直接构建的产物
# 无法在 Ubuntu 20.04 上安装。本脚本用 debootstrap 拉一个干净的
# Debian 11 环境，在其中构建，保证 glibc 2.31 兼容（与 2.12.0 一致）。
#
# 用法（在 WSL 终端，普通用户即可，需要 sudo 密码）：
#   cd /mnt/d/Project/Workbuddy_proj/Prj3_Tracer/cpe_tracker
#   bash packaging/build_deb_chroot.sh
#
# 产物输出到 D:\Project\Workbuddy_proj\Prj3_Tracer\release\
#
# 一次性前置依赖（宿主 trixie 上执行）：
#   sudo apt install -y debootstrap

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(tr -d '\r' < "$ROOT/VERSION" | head -n1)"
ARCH="$(dpkg --print-architecture)"
CHROOT="/srv/chroot-debian11"
MIRROR="${DEBIAN_MIRROR:-http://deb.debian.org/debian}"
OUT="$ROOT/../release"

echo "[CHROOT] CPE-Tracker $VERSION ($ARCH) via Debian 11 chroot"

# 1. 安装 debootstrap（若缺）
if ! command -v debootstrap >/dev/null 2>&1; then
    echo "[CHROOT] 安装 debootstrap ..."
    sudo apt-get update -y
    sudo apt-get install -y debootstrap
fi

# 2. 拉取 Debian 11 chroot（已存在则跳过）
if [ ! -d "$CHROOT/debootstrap" ] && [ ! -f "$CHROOT/etc/debian_version" ]; then
    echo "[CHROOT] debootstrap 拉取 Debian 11 bullseye ..."
    sudo debootstrap --arch "$ARCH" bullseye "$CHROOT" "$MIRROR"
else
    echo "[CHROOT] 已存在，跳过 debootstrap"
fi

# 3. 准备 chroot 内的构建环境：挂载 /proc /sys /dev，复制项目进去
sudo mount -t proc proc "$CHROOT/proc" 2>/dev/null || true
sudo mount -t sysfs sys "$CHROOT/sys" 2>/dev/null || true
sudo mount --bind /dev "$CHROOT/dev" 2>/dev/null || true

# 项目路径在 /mnt/d，chroot 里需要能访问。直接把源码复制进 chroot 更稳。
SRC_IN="/opt/cpe-src"
sudo rm -rf "$CHROOT$SRC_IN"
sudo mkdir -p "$CHROOT$SRC_IN"
sudo cp -a "$ROOT/." "$CHROOT$SRC_IN/"
sudo mkdir -p "$CHROOT$SRC_IN/../release"
sudo cp -a "$OUT/." "$CHROOT/opt/release/" 2>/dev/null || sudo mkdir -p "$CHROOT/opt/release"

# 4. chroot 内安装依赖并构建
sudo chroot "$CHROOT" /bin/bash -c "
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip dpkg-dev binutils \
    libpython3.9 ca-certificates curl
python3 -m pip install --upgrade pip
python3 -m pip install \
    pyinstaller fastapi 'uvicorn[standard]' httpx pydantic pydantic-settings \
    loguru python-multipart pycryptodome pywebview eval_type_backport

cd $SRC_IN
bash packaging/build_deb.sh
"

# 5. 取回产物
mkdir -p "$OUT"
sudo cp -a "$CHROOT/opt/release/." "$OUT/" 2>/dev/null || true
sudo cp -f "$CHROOT$SRC_IN/../release/"*.deb "$OUT/" 2>/dev/null || true

# 直接找 deb 产物（build_deb.sh 输出到 $SRC_IN/../release，即 /opt/release）
sudo find "$CHROOT/opt" -maxdepth 2 -name "CPE-Tracker-*.deb" -exec cp -f {} "$OUT/" \; 2>/dev/null || true

# 6. 清理挂载
sudo umount "$CHROOT/proc" 2>/dev/null || true
sudo umount "$CHROOT/sys" 2>/dev/null || true
sudo umount "$CHROOT/dev" 2>/dev/null || true

echo ""
echo "=================================================="
echo "[CHROOT] 完成！产物："
ls -la "$OUT"/CPE-Tracker-*.deb 2>/dev/null || echo "未找到 deb，请检查上面的报错"
echo "=================================================="
