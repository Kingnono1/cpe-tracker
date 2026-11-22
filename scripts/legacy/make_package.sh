#!/usr/bin/env bash
# =====================================================================
# CPE Tracker - 生成可移植分发包（打 zip）
#
# 用法（在任意目录执行都行）：
#   ./scripts/make_package.sh              # 默认：不含 .venv / data / .env
#   ./scripts/make_package.sh --with-data  # 把 data/ 里的采集数据也带上
#   ./scripts/make_package.sh --keep-env   # 把 .env 也带上（含你的 CPE IP 与密码密文）
#   ./scripts/make_package.sh -o /tmp/x.zip
#
# 为什么默认不带 .venv：它 75~500MB，且 bin/python 软链和 pyvenv.cfg 都绑定
# 本机解释器路径，换台机器必然断链。对方首次运行 ./launchers/linux/run_browser.sh 会自动建环境装依赖。
#
# 为什么默认不带 data/：里面有真实设备 SN 与现场轨迹；对方拿到也没用。
# 为什么默认不带 .env：里面有你的 CPE IP、账号和密码密文。
# =====================================================================
set -u -o pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NAME="cpe_tracker"
OUT=""
WITH_DATA=0
KEEP_ENV=0

while [ $# -gt 0 ]; do
    case "$1" in
        --with-data) WITH_DATA=1 ;;
        --keep-env)  KEEP_ENV=1 ;;
        --no-tiles)  NO_TILES=1 ;;
        -o|--output) OUT="${2:-}"; shift ;;
        -h|--help)   sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
    shift
done

[ -n "$OUT" ] || OUT="$(dirname "$ROOT")/${NAME}_portable_$(date +%Y%m%d).zip"
command -v zip >/dev/null || { echo "[ERR] 没有 zip 命令，请先安装：sudo apt install zip"; exit 1; }

echo "[INFO] 源目录：$ROOT"
echo "[INFO] 输出：  $OUT"

# ---- 1) 检查服务是否还在跑（WAL 里可能有未落盘数据） ----
PORT_NOW="$(grep -m1 '^PORT=' "$ROOT/.env" 2>/dev/null | cut -d= -f2)"
PORT_NOW="${PORT_NOW:-8080}"
if command -v ss >/dev/null && ss -ltn 2>/dev/null | grep -q ":${PORT_NOW} "; then
    echo "[WARN] 检测到端口 ${PORT_NOW} 仍有服务在跑。"
    echo "       只影响 --with-data（数据库可能处于 WAL 半写状态），建议先 Ctrl+C 停掉服务。"
fi

# ---- 2) 组装暂存目录 ----
# 注意：不要用 /tmp —— 这台机器的 /tmp 是 10MB 的 tmpfs，解包 20MB 瓦片时
# 会报「设备上没有空间」，且报错信息看起来像权限/网络问题，极难排查。
# 这里按实际可用空间挑目录，至少留 300MB。
pick_build_dir() {
    # 带瓦片时暂存目录要放得下 tiles（约 1.1 GB）再留出 zip 输出的余量
    local need_kb=307200 c
    [ "${NO_TILES:-0}" = "1" ] || need_kb=2621440
    for c in "${HOME}/.cache" "${ROOT}/.." "/var/tmp" "${HOME}"; do
        [ -d "$c" ] || mkdir -p "$c" 2>/dev/null || continue
        [ -w "$c" ] || continue
        local avail
        avail=$(df -Pk "$c" 2>/dev/null | awk 'NR==2{print $4}')
        [ -n "${avail:-}" ] || continue
        if [ "$avail" -ge "$need_kb" ]; then
            echo "$c"
            return 0
        fi
    done
    return 1
}
BUILD_BASE="$(pick_build_dir)" || {
    echo "[ERR] 找不到可用空间超过 300MB 的临时目录，无法打包"
    exit 1
}
BUILD="$(mktemp -d "$BUILD_BASE/.cpe_pkg.XXXXXX")" || { echo "[ERR] 无法创建临时目录"; exit 1; }
trap '/bin/rm -rf "$BUILD"' EXIT
STAGE="$BUILD/$NAME"
mkdir -p "$STAGE"

copy_item() {
    # 带排除规则地拷贝
    local src="$1"
    [ -e "$ROOT/$src" ] || return 0
    if [ -d "$ROOT/$src" ]; then
        mkdir -p "$STAGE/$src"
        ( cd "$ROOT/$src" && tar -cf - \
            --exclude='__pycache__' --exclude='*.pyc' --exclude='.Trash-*' \
            --exclude='*.log' --exclude='*.db-wal' --exclude='*.db-shm' . ) \
            | ( cd "$STAGE/$src" && tar -xf - ) || {
                echo "[ERR] 拷贝 $src 失败（多半是临时空间不足）"
                exit 1
            }
    else
        cp -a "$ROOT/$src" "$STAGE/$src"
    fi
}

# 必须项
for item in run_dev.bat run_desktop.bat build_installer.bat launchers assets packaging \
            pyproject.toml VERSION README.md .env.example docs src web scripts; do
    copy_item "$item"
done

# 离线底图（20MB 左右，离线可用全靠它）
if [ "${NO_TILES:-0}" = "1" ]; then
    echo "[INFO] 已跳过 tiles/（对方将只能在线看地图）"
else
    # 31 万张瓦片，逐文件 tar 拷贝要几分钟；硬链接暂存是瞬时的，
    # 且与源目录共用同一份数据（后面 /bin/rm -rf _cache 只删链接，不动源文件）。
    if cp -al "$ROOT/tiles" "$STAGE/tiles" 2>/dev/null; then
        echo "[INFO] 瓦片用硬链接暂存（瞬时、不占额外空间）"
    else
        echo "[INFO] 硬链接不可用（跨分区），改用复制"
        copy_item tiles
    fi
    # tiles/_cache 是「在线瓦片下载缓存」，下划线开头、扫描时会被主动跳过，
    # 留着只会让压缩包白白大一倍，且对方仍然没有离线底图。
    /bin/rm -rf "$STAGE/tiles/_cache"
    LOCAL_SRC=$(find "$STAGE/tiles" -mindepth 1 -maxdepth 1 -type d ! -name '_*' 2>/dev/null | wc -l)
    if [ "$LOCAL_SRC" -eq 0 ]; then
        echo "[WARN] tiles/ 里没有可识别的离线瓦片源（只有 _cache 缓存）。"
        echo "       对方断网时地图会是空白。先执行一次：./scripts/link_offline_tiles.sh"
    else
        echo "[INFO] 离线底图源：$LOCAL_SRC 个"
    fi
fi

# 可选项
if [ "$WITH_DATA" = "1" ]; then
    copy_item data
else
    echo "[INFO] 跳过 data/（真实采集数据与设备 SN）。要带上请加 --with-data"
    mkdir -p "$STAGE/data"
fi

if [ "$KEEP_ENV" = "1" ]; then
    cp -a "$ROOT/.env" "$STAGE/.env"
    echo "[WARN] 已包含 .env —— 里面的 CPE_HOST 与 CPE_PASSWORD_ENC 会被对方看到"
else
    echo "[INFO] 跳过 .env（含你的 CPE IP 与密码密文）。程序没它也能跑，默认 mock 数据源"
fi

# ---- 2.5) 生成给接收方的使用说明（不进项目源码，只进包里） ----
write_readme() {
    local f="$STAGE/使用说明.txt"
    printf '\xef\xbb\xbf' > "$f"          # UTF-8 BOM，照顾 Windows 记事本
    cat >> "$f" <<'EOT'
CPE 实时路测轨迹追踪系统  v2.6  使用说明
==================================================

一、怎么启动
  Windows    : 双击 run.bat
  Linux/macOS: 在本目录执行   ./launchers/linux/run_desktop.sh
  首次启动会自动创建虚拟环境并安装依赖（约 1 分钟，需要联网），之后都是几秒。
  服务就绪后浏览器会自动打开 http://127.0.0.1:8080

二、不接设备也能用
  默认就是「模拟数据源」，不需要 CPE、不需要外网，打开就能看到完整界面和轨迹效果。

三、界面怎么用
  左栏「🗺️ 地图」：底图源、离线地图下载、视图控制，下面是信号强度图例。
  右栏「📡 设备与数据」：数据源、CPE 连接、着色指标、采集间隔、导入导出。
  两块面板点标题都能折叠，把地图让出来。

四、接真机 CPE
  右栏「设备与数据」→「CPE 连接」：
    设备 IP   ：CPE 的管理地址，如 192.168.8.1（带 :端口、带 http:// 都可以，会自动清理）
    登录账号  ：设备网页登录的账号
    登录密码  ：填明文！后端自动做 DES 加密，不需要自己加密
    点「🔌 连接设备」：先试连，连上了才切换数据源；连不上不影响当前正在跑的数据
  只改 IP、不换密码时，密码框留空即可（沿用已保存的密码）。
EOT

    if [ "${NO_TILES:-0}" = "1" ]; then
    cat >> "$f" <<'EOT'

五、离线地图（本包不含底图，用到哪片下哪片）
  为了体积小（本包约 6 MB），没有内置离线瓦片。第一次去某个地方前，联网下这一片即可：
    1) 左栏「地图」→「离线地图」，会显示当前地图中心坐标
    2) 把地图拖到项目位置（右上角放大按钮或滚轮缩放）
    3) 选半径（2~50 km）和级别（概览 z12-14 / 路测 z13-16 / 详细 z14-17 / 最细 z15-18）
    4) 点「⬇ 下载这片」，会先告诉你多少张、多大、大概几分钟
  下载中能看到进度和剩余时间，随时可停；下完立刻生效，断网也能看，不用重启。
  同一片重复点只补缺，不会重下。
  参考：半径 5km + 详细 z14-17 ≈ 2300 张 / 13 MB / 1 分钟；
        半径 10km + 详细 z14-17 ≈ 9000 张 / 55 MB / 4 分钟（够一个城区路测）。
  放大超过已下载级别不会白屏：会自动取上一级瓦片裁切放大（最多 5 级，会偏模糊）。
  注意：断网首次打开时地图是空白的，因为没有本地底图、在线源也连不上；
        请先在有网时把要去的片区下好。
  命令行批量补（可选，一般界面操作就够）：
    ./scripts/download_tiles.py --center 31.87,118.82 --tiers 120:12-14,30:15-17
    ./scripts/link_offline_tiles.sh        # 命令行下载的要跑一次；界面下载不用
EOT
    else
    cat >> "$f" <<'EOT'

五、离线地图（本包已内置约 31 万张 / 1.1 GB）
  tiles/ 里已内置离线瓦片，断网时地图照常显示，分四层覆盖：
    全国     z4-z11   13.7 万张  缩到省/市一级都有图，去哪出差都能定位
    重点城市  z12-z14  55 个省会与主要地级市，城区到街道级
    项目城市  z12-z17  青岛、包头、日喀则、佛山、连云港、无锡
                       外圈 50km 到 z14，城区 20km 到 z16，核心 8km 到 z17
    青海      z12-z16  西宁、海东、格尔木、德令哈、共和、玉树（外圈 25km）
    南京现场  z15-z18  最细，1.2 米/像素以下
  放大超过已下载的级别不会白屏：会自动取上一级瓦片裁切放大（最多 5 级，会偏模糊）。
  想补某个地方，最省事的办法是在程序里直接下，不用敲命令：
    左栏「地图」→「离线地图」→ 把地图拖到项目位置 → 选半径和级别 → 点「⬇ 下载这片」
    下完立刻生效，不用重启；半径 5km + 详细 z14-17 约 2300 张 / 13 MB / 1 分钟。
  也可以用命令行批量补：
    ./scripts/download_tiles.py --center 31.87,118.82 --tiers 120:12-14,30:15-17
    ./scripts/link_offline_tiles.sh        # 命令行下的要跑一次镜像；界面下载不用
  注意：tiles/ 解压后占磁盘约 2 GB（31 万个 4KB 起步的小文件）。
       解压会慢一些，Windows 建议用 7-Zip / Bandizip，别用资源管理器自带解压。
EOT
    fi

    cat >> "$f" <<'EOT'

六、数据存在哪
  data/cell_data.db    轨迹数据库（SQLite）
  data/*.csv           按「设备+时间」导出的原始数据
  logs/tracker.log     运行日志 —— 连不上设备时先看这里

七、常见问题
  1) 提示端口被占用（8080 already in use）
     上一次没关干净。关掉窗口重开，或换端口：
       Linux   : PORT=8081 ./launchers/linux/run_browser.sh
       Windows : set PORT=8081 && launchers\windows\run_browser.bat
  2) 提示找不到 Python 或版本太低
     需要 Python 3.11 以上。Windows 安装时务必勾选 "Add Python to PATH"。
  3) 装依赖时报「设备上没有空间」
     临时目录所在分区满了（有些系统 /tmp 很小）。Linux 可指定：
       export TMPDIR=/有空间的目录
  4) 浏览器一直转圈打不开
     先等 2 秒；超过 10 秒仍打不开，看 logs/tracker.log 里有没有「服务就绪」。
  5) 地图一片灰色/空白
     先看左栏「底图源」是不是选到了「本地」；本包没有内置底图时，
     选在线源需要联网，或者用「离线地图」先下一片。

八、改配置
  不提供 .env 也能跑（全部用内置默认值）。要改端口、监听地址、数据源、
  默认地图中心等，把 .env.example 复制成 .env 再改。
EOT
}

write_readme

# ---- 3) 兜底清理 ----
find "$STAGE" -name '__pycache__' -type d -prune -exec /bin/rm -rf {} + 2>/dev/null
find "$STAGE" -name '*.pyc' -delete 2>/dev/null
/bin/rm -rf "$STAGE"/.Trash-* "$STAGE"/.workbuddy "$STAGE"/data_backup_* 2>/dev/null
/bin/rm -f "$STAGE/新建文件.txt" 2>/dev/null
chmod +x "$STAGE/launchers/linux/"*.sh "$STAGE"/scripts/*.sh 2>/dev/null

# 确保 .venv 绝不会被打进去（哪怕上面规则变了）
if [ -e "$STAGE/.venv" ]; then
    echo "[ERR] 暂存目录里出现了 .venv，已中止"
    exit 1
fi

# ---- 4) 打包 ----
# 瓦片是 PNG/JPEG，deflate 基本压不动：31 万张用 -9 要多花十几分钟、体积只小 1~2%，
# 所以带瓦片时直接 store（-0）；不带瓦片时源码文本才值得 -9。
/bin/rm -f "$OUT"
ZIP_LEVEL="-9"
[ "${NO_TILES:-0}" = "1" ] || ZIP_LEVEL="-0"
( cd "$BUILD" && zip -r -q "$ZIP_LEVEL" "$OUT" "$NAME" ) || { echo "[ERR] zip 失败"; exit 1; }

# ---- 5) 汇报 ----
FILES=$(unzip -l "$OUT" | tail -1 | awk '{print $2}')
SIZE=$(du -h "$OUT" | cut -f1)
echo
echo "[OK] 打包完成"
echo "     文件：$OUT"
echo "     大小：$SIZE    条目：$FILES"
echo "     .venv / __pycache__ / 日志 / 回收站 目录均已排除"
echo
echo "[INFO] 对方解压后："
echo "       Linux/macOS : cd $NAME && ./launchers/linux/run_desktop.sh"
echo "       Windows     : 双击 run_desktop.bat"
echo "       首次运行会自动创建 .venv 并安装依赖（约 1 分钟，需联网）"
