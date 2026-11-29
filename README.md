# CPE 实时路测轨迹追踪

本地优先的 CPE 路测工具：采集 RSRP/SINR/经纬度，按信号质量绘制红绿轨迹，按会话导出完整 CSV。

支持单击轨迹点收藏（备注 + 参考点距离），收藏点在地图上以星星高亮、列表下滑栏只显示备注，
并可导出/导入收藏 CSV 供跨设备复盘。

支持**双 CPE**：主 CPE 出信号、从 CPE 出 GPS 坐标时自动补坐标，从 CPE 的连接状态与补坐标
情况在界面上实时可见，便于排查「地图无点」问题。

数据全程自动持久化到 SQLite（`Data/cell_data.db`）：从「开始路测」到「清除轨迹」之间，
轨迹、收藏点、辐射扇区都会持续保存，重启软件自动恢复。「清除轨迹」只清当前画布上的轨迹，
不影响收藏与扇区。支持**统一导入导出**：收藏 / 轨迹 / 扇区打包成一个 `.xlsx`（三个工作表），
一次导出即可完整备份，导入时自动还原。

发布范围：**Windows**（安装包 / 便携版）+ **Ubuntu、Debian**（`.deb`，原生窗口 + 浏览器兜底）。

## 日志诊断

顶栏 `路测 | 日志诊断` 是同一软件里的第二个工作区，支持 UDP/TCP 实时接收
（可自定义监听 IP，自动配置 CPE 远程日志为 `IP:5515`，并支持 HTTP 补漏）
和离线导入 `syslog.tar.gz`，浏览/筛选/高亮日志、
收藏、解析 AT、绘制 RSRP/RSRQ/SINR/温度/速率曲线并回放。
日志服务器 IP 在监听和自动配置中共用；「存储路径」可自定义日志库目录。

详见 `docs/09-日志诊断工作区.md`。

## 开发模式

```bat
run_dev.bat
```

Codex 协作规则见 `AGENTS.md`；更完整的开发/发布说明见
`docs/05-Codex开发与发布指南.md`；VS Code 操作见 `docs/06-VSCode开发指南.md`。

- 后端：`uvicorn --reload`，改 `src/app/*.py` 自动重载；
- 前端：改 `web/` 后刷新浏览器；
- 开发数据写到 `data_dev/`，不会污染正式数据；
- 地址：<http://127.0.0.1:8080>

## 桌面窗口模式

```bat
run_desktop.bat
```

独立窗口，无浏览器地址栏。调试用：

```bat
launchers\run_desktop_debug.bat
```

界面顶栏会显示当前运行模式：`开发模式` / `源码桌面` / `便携版` / `发布版`；
鼠标悬停可看到当前数据目录。

## 打包安装包

前置：

```bash
python -m pip install pyinstaller
```

安装 [Inno Setup 6](https://jrsoftware.org/isinfo.php) 后，双击：

```bat
build_installer.bat
```

输出：

```text
..\release\CPE-Tracker-<VERSION>-Setup.exe
```

发布产物放在仓库外的 `Prj3_Tracer\release\`，不会混进源码目录。

只打便携 zip：

```bat
python scripts\build.py --no-installer --zip
```

便携 zip 内含 `portable.flag`，解压后数据写在 exe 旁边；`dist/` 目录本身是发布版。

```text
..\release\CPE-Tracker-<VERSION>-Windows-x64-portable.zip
```

### Linux（Ubuntu / Debian / 麒麟）

用项目自带的 **Debian 11 chroot** 脚本构建（自动拉取 glibc 2.31 环境，无需手动准备构建机）：

```bash
bash packaging/build_deb_chroot.sh
```

输出 `../release/CPE-Tracker-<VERSION>-amd64.deb`，并在构建后自动校验产物完整性
（deb ≥ 40MB、含 GTK/WebKit 图形运行时、图标铺满多尺寸目录）。

安装后从应用菜单启动，或命令行运行 `cpe-tracker`：程序在本地起服务并打开独立窗口
（pywebview + WebKitGTK），数据写到 `~/.cpe-tracker`。缺少 WebKit 或窗口启动失败时
自动退回默认浏览器；也可以显式用 `cpe-tracker --browser` 强制浏览器界面。
支持 Ubuntu 20.04+ / Debian 11+ / 麒麟桌面 V10（`libc6 >= 2.31`）。

> 麒麟桌面 V10 的 glibc 是 2.31，必须用 Debian 11（bullseye）构建。bullseye 已 EOL，
> 构建脚本会自动走 archive/国内镜像源并补装 GTK/WebKit 依赖，无需手动干预。
> 首次构建需拉取 Debian 11 基础系统，约几分钟；网络慢时可指定国内镜像：
> ```bash
> DEBIAN_MIRROR=https://mirrors.aliyun.com/debian \
> DEBIAN_ARCHIVE_MIRROR=https://mirrors.aliyun.com/debian \
> bash packaging/build_deb_chroot.sh
> ```

> PyInstaller 会把构建机的 glibc 版本带进产物。在 Ubuntu 22.04（glibc 2.35）或
> 24.04（2.38）上直接构建的包，在 Ubuntu 20.04 / 麒麟 V10（2.31）上会报 `libc6`
> 依赖不满足。因此请始终用 `build_deb_chroot.sh`（内部强制 Debian 11）；确需直连
> 构建机时才用 `build_deb.sh` 并自行保证 glibc ≤ 2.31。

Linux 启动失败时：

```bash
cpe-tracker --doctor             # 环境、浏览器命令、端口、最近日志
cat ~/.local/state/cpe-tracker/launcher.log
```

应用菜单里也有「CPE Tracker 诊断」入口。窗口/浏览器都没能打开时，程序会用
zenity/kdialog 弹窗显示手动访问地址。

## 目录约定

```text
src/app/          后端
web/              前端
assets/           图标
packaging/        PyInstaller spec + Inno Setup 脚本
launchers/        Windows 桌面调试脚本
scripts/build.py  一键构建
docs/             使用、Codex、VS Code 文档
.vscode/          任务、调试、推荐扩展
tests/            单元测试
VERSION           唯一版本号
```

根目录只保留三个主入口：

```text
run_dev.bat
run_desktop.bat
build_installer.bat
```

程序资源与用户数据分离：

| 模式 | 程序 | 数据 |
|---|---|---|
| 开发 | 项目目录 | `data_dev/` |
| 便携 | exe 目录 | exe 旁边 `data/`、`logs/`、`tiles/` |
| 安装 | `C:\Program Files\CPE-Tracker` | `%LOCALAPPDATA%\CPE-Tracker` |

## 测试

```bash
set PYTHONPATH=src
python -m pytest -q
```

## 版本号

只改根目录的 `VERSION` 文件；`config.py`、安装包和构建脚本都会读取它。

## 数据与隐私

`.gitignore` 已排除 `data/`、`logs/`、`tiles/`、`.env`。不要把这些内容提交到 Git。
