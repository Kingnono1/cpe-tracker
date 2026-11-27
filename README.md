# CPE 实时路测轨迹追踪

本地优先的 CPE 路测工具：采集 RSRP/SINR/经纬度，按信号质量绘制红绿轨迹，按会话导出完整 CSV。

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

### Linux（Ubuntu / Debian）

在 **Debian 11**（glibc 2.31 / Python 3.9）中执行：

```bash
bash packaging/build_deb.sh
```

输出 `../release/CPE-Tracker-<VERSION>-amd64.deb`。安装后从应用菜单启动，或命令行运行
`cpe-tracker`：程序在本地起服务并打开独立窗口（pywebview + WebKitGTK），数据写到
`~/.cpe-tracker`。缺少 WebKit 或窗口启动失败时自动退回默认浏览器；也可以显式用
`cpe-tracker --browser` 强制浏览器界面。
支持 Ubuntu 20.04+ / Debian 11+。

> PyInstaller 会把构建机的 glibc 版本带进产物。在 Ubuntu 22.04（glibc 2.35）或
> 24.04（2.38）上构建的包，在 Ubuntu 20.04（2.31）上会直接报 `libc6` 依赖不满足。
> 构建脚本默认拒绝高于 2.31 的构建机；确实只给新系统用时才设置 `ALLOW_NEW_GLIBC=1`。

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
