#!/usr/bin/env bash
# =====================================================================
# CPE Tracker — 一键启动脚本（银河麒麟 / Linux / macOS）
#
# 用法：  ./run.sh                        （前台启动，Ctrl+C 停止）
#         OPEN_BROWSER=false ./run.sh     （服务器/无头环境，不自动开浏览器）
#         PORT=8081 ./run.sh              （指定端口，默认 8080）
# 访问：  http://127.0.0.1:8080
#
# 可移植性：整个项目目录可以随意复制/改名/换机器（U 盘、内网共享、别的电脑），
# 脚本会自行判断 .venv 能不能用；不能用就重建并装依赖，不会因为路径变了报错。
# 分发时建议不要带 .venv（几百 MB 且绑定原机器），首次运行会自动生成。
# =====================================================================
set -u

# 项目根目录（脚本所在目录）——所有路径都从它推出来，不写死绝对路径
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT" || { echo "[ERR] 无法进入目录 $ROOT"; exit 1; }

# src/ 必须可导入（app.main 在这里）
export PYTHONPATH="$ROOT/src"

# 采集与浏览器默认值（可被环境变量覆盖）
export COLLECT_ENABLED_ON_START="${COLLECT_ENABLED_ON_START:-true}"
export COLLECT_INTERVAL_SEC="${COLLECT_INTERVAL_SEC:-1.0}"
export OPEN_BROWSER="${OPEN_BROWSER:-true}"

VENV="$ROOT/.venv"
VENV_PY="$VENV/bin/python"

# 端口可用环境变量指定：PORT=8081 ./run.sh
# 8080 常被别的程序占着，写死端口会导致脚本一启动就退出。
export PORT="${PORT:-8080}"

# ---------------------------------------------------------------------
# 判定某个解释器版本是否 >= 3.11（本项目硬性要求，系统自带 Python 3.8 不够）
# ---------------------------------------------------------------------
version_ok() {
    local py="$1"
    "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null
}

# ---------------------------------------------------------------------
# .venv 是否「真能用」：解释器能跑 + 版本够 + 关键依赖都在
#
# 只看 bin/python 存在远远不够。项目换机器/换路径后常见三种坏法：
#   1. bin/python 软链接仍指向原机器的解释器 → 断了
#   2. pyvenv.cfg 里的 home= 指向早就不存在的路径
#   3. 依赖没跟着拷过来（只留了个空壳 venv，里面只有 pip）
# 这三种都只在真正启动时才报错，所以这里直接试 import 一次。
# ---------------------------------------------------------------------
venv_ok() {
    [ -x "$VENV_PY" ] || return 1
    version_ok "$VENV_PY" || return 1
    "$VENV_PY" -c 'import fastapi, uvicorn, pydantic_settings, httpx, loguru, Crypto' >/dev/null 2>&1
}

# ---------------------------------------------------------------------
# 找一个可用的基础 Python（>= 3.11）。只找系统解释器，不碰 .venv。
# ---------------------------------------------------------------------
find_python() {
    local cand
    for cand in python3.13 python3.12 python3.11 python3; do
        if command -v "$cand" >/dev/null 2>&1 && version_ok "$cand"; then
            command -v "$cand"; return 0
        fi
    done
    for cand in \
        "$HOME/.local/bin/python3.13" \
        "$HOME/.local/bin/python3.12" \
        "$HOME/.local/bin/python3.11" \
        /usr/local/bin/python3.13 \
        /usr/local/bin/python3.12 \
        /usr/local/bin/python3.11 \
        /opt/homebrew/bin/python3.13 \
        /opt/homebrew/bin/python3.12; do
        if [ -x "$cand" ] && version_ok "$cand"; then
            echo "$cand"; return 0
        fi
    done
    return 1
}

# ---------------------------------------------------------------------
# 挑一个装得下依赖的临时目录
#
# pip 装 wheel 时要先解压到临时目录。有的系统（含本机）把 /tmp 挂在
# 只有几十 MB 的 tmpfs 上，装 uvicorn/uvloop/pycryptodome 这种包会直接
# 报「OSError: [Errno 28] 设备上没有空间」，看起来像网络或权限问题，
# 实际是临时空间不够。这里优先挑有 800MB 以上空位的目录。
# ---------------------------------------------------------------------
pick_tmpdir() {
    local cand avail
    for cand in "$HOME/.cache/cpe-tracker/tmp" "$ROOT/.tmp" /var/tmp; do
        mkdir -p "$cand" 2>/dev/null || continue
        [ -w "$cand" ] || continue
        avail=$(df -Pk "$cand" 2>/dev/null | awk 'NR==2 {print $4}')
        if [ -z "$avail" ] || [ "$avail" -gt 819200 ]; then
            echo "$cand"
            return 0
        fi
    done
    echo "${TMPDIR:-/tmp}"
}

# ---------------------------------------------------------------------
# 装依赖：清华镜像优先，失败退回官方源
# ---------------------------------------------------------------------
install_deps() {
    local pkgs=(
        "fastapi>=0.115"
        "uvicorn[standard]>=0.32"
        "pydantic>=2.9"
        "pydantic-settings>=2.6"
        "httpx>=0.27"
        "loguru>=0.7"
        "python-multipart>=0.0.9"
        "pycryptodome>=3.20"
    )
    export TMPDIR="$(pick_tmpdir)"
    echo "[INFO] 安装依赖（首次运行需联网，约 1-2 分钟）..."
    echo "[INFO] 临时目录：$TMPDIR"
    if "$VENV_PY" -m pip install "${pkgs[@]}" \
        --index-url https://pypi.tuna.tsinghua.edu.cn/simple; then
        return 0
    fi
    echo "[WARN] 清华镜像不可用，改用官方源重试 ..."
    "$VENV_PY" -m pip install "${pkgs[@]}"
}

# ---------------------------------------------------------------------
# 重建 .venv（旧的删掉，避免 pyvenv.cfg / 软链接残留继续捣乱）
# ---------------------------------------------------------------------
build_venv() {
    local why="$1"
    [ -n "$why" ] && echo "[WARN] $why"

    if [ -d "$VENV" ]; then
        echo "[INFO] 移除不可用的旧 .venv ..."
        # 有些系统的 rm 被包装成「移到回收站」，优先用真正的 rm
        if [ -x /bin/rm ]; then /bin/rm -rf "$VENV"; else rm -rf "$VENV"; fi
    fi

    echo "[INFO] 创建虚拟环境：$PY -> $VENV"
    if ! "$PY" -m venv "$VENV"; then
        echo "[ERR] 创建虚拟环境失败。"
        echo "      Debian / 银河麒麟 系可能缺 venv 组件，请先执行："
        echo "        sudo apt install python3-venv python3-pip"
        exit 1
    fi

    "$VENV_PY" -m pip install --upgrade pip -q || true
    if ! install_deps; then
        echo "[ERR] 依赖安装失败。常见原因与处理："
        echo "      1) 没网 / 需要走代理  → 设置 HTTPS_PROXY 后重试"
        echo "      2) 临时空间不足       → 上面若显示「设备上没有空间」，"
        echo "         可手动执行 TMPDIR=\$HOME/.cache ./run.sh"
        echo "      3) 手动重试：$VENV_PY -m pip install fastapi \"uvicorn[standard]\" \\"
        echo "           pydantic pydantic-settings httpx loguru python-multipart pycryptodome"
        exit 1
    fi
}

# ---------------------------------------------------------------------
# 选定解释器
# ---------------------------------------------------------------------
if venv_ok; then
    PY="$VENV_PY"
    echo "[INFO] 使用项目虚拟环境（依赖已就绪）"
else
    WHY=""
    if [ -d "$VENV" ]; then
        WHY=".venv 已存在但不可用（解释器失效或依赖缺失），将重建"
    fi

    PY="$(find_python || true)"
    if [ -z "$PY" ]; then
        echo "[ERR] 未找到 Python >= 3.11，无法运行。"
        echo "      本项目要求 Python 3.11+（系统自带的 3.8 版本过低）。"
        echo "      安装示例："
        echo "        sudo apt install python3.11 python3.11-venv   # Debian / 麒麟"
        echo "        brew install python@3.12                      # macOS"
        echo "      或用 uv / conda 装一个 3.11+ 再把路径加进 PATH。"
        exit 1
    fi

    build_venv "$WHY"
    PY="$VENV_PY"
fi

# ---------------------------------------------------------------------
# 端口预检：被占用就自动换一个，而不是直接退出
# ---------------------------------------------------------------------
port_busy() {
    ss -ltn 2>/dev/null | grep -q ":$1 "
}

if command -v ss >/dev/null 2>&1 && port_busy "$PORT"; then
    ORIG_PORT="$PORT"
    for cand in $(seq $((ORIG_PORT + 1)) $((ORIG_PORT + 20))); do
        if ! port_busy "$cand"; then
            export PORT="$cand"
            break
        fi
    done
    if [ "$PORT" = "$ORIG_PORT" ]; then
        echo "[ERR] 端口 $ORIG_PORT 及后续 20 个端口都被占用，无法启动。"
        echo "      请先关闭占用端口的程序，或手动指定：PORT=9000 ./run.sh"
        exit 1
    fi
    echo "[WARN] 端口 $ORIG_PORT 已被占用，本次改用 $PORT"
    echo "       访问地址：http://127.0.0.1:$PORT"
fi

echo "[INFO] 项目目录：$ROOT"
echo "[INFO] Python  ：$PY"
echo "[INFO] 启动服务 ... 就绪后浏览器自动打开 http://127.0.0.1:$PORT"
echo "[INFO] 数据采集已开启（每 ${COLLECT_INTERVAL_SEC} 秒一次），Ctrl+C 停止。"
echo

exec "$PY" -m app.main
