# CPE 实时路测轨迹追踪

本地优先的 CPE 路测工具：采集 RSRP/SINR/经纬度，按信号质量绘制红绿轨迹，按会话导出完整 CSV。

发布范围：**Windows**（安装包 / 便携版）+ **Ubuntu、Debian**（`.deb`，浏览器界面）。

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
..\release\CPE-Tracker-2.7.0-Setup.exe
```

发布产物放在仓库外的 `Prj3_Tracer\release\`，不会混进源码目录。

只打便携 zip：

```bat
python scripts\build.py --no-installer --zip
```

便携 zip 内含 `portable.flag`，解压后数据写在 exe 旁边；`dist/` 目录本身是发布版。

```text
..\release\CPE-Tracker-2.7.0-Windows-x64-portable.zip
```

### Linux（Ubuntu / Debian）

在 Linux 或 WSL 中执行：

```bash
bash packaging/build_deb.sh
```

输出 `../release/CPE-Tracker-<VERSION>-amd64.deb`。安装后从应用菜单启动，或命令行运行
`cpe-tracker`：程序在本地起服务并打开默认浏览器，数据写到 `~/.cpe-tracker`。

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
