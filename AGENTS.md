# AGENTS.md — CPE 实时路测轨迹追踪

> 这是 Codex / 代码代理在本仓库工作的首要说明。先读本文件，再读子目录的 `AGENTS.md`。
> 项目版本唯一来源：根目录 `VERSION`。发布前只改这一个文件。

## 1. 项目目标与边界

本项目是**本地优先的单机路测工具**：

- 采集 CPE 的 RSRP/SINR/经纬度等指标；
- 在离线地图上按信号质量绘制红绿轨迹；
- 每次路测一个 session，按 session 导出完整 CSV；
- 可运行在浏览器，也可用 pywebview 打开独立桌面窗口；
- 不依赖云服务，不引入在线地图 SDK，不把数据上传到外部。

**不要主动扩大范围。** 报告、热力图、基站库、回放、多设备、MapLibre 迁移等都属于后续功能，除非用户明确要求。

## 2. 三种运行模式

### 2.1 开发模式

```bat
run_dev.bat
```

- 设置 `CPE_DEV=1`；
- 使用 `uvicorn --reload --reload-dir src`；
- 后端改 `src/app/*.py` 自动重载；
- 前端改 `web/` 后在浏览器刷新，无构建步骤；
- 数据写到 `data_dev/`，不要污染正式数据；
- 地址：`http://127.0.0.1:8080`。

### 2.2 桌面窗口模式

```bat
run_desktop.bat
launchers\run_desktop_debug.bat
```

- `src/app/desktop.py` 在后台线程跑 uvicorn，主线程开 pywebview；
- `pythonw` 没有 stdout/stderr，`desktop.py` 会把输出重定向到 `logs/desktop_stdout.log`；
- 数据写到 `%LOCALAPPDATA%\CPE-Tracker`（Windows）；
- 关闭窗口时设置 `server.should_exit = True`，必须优雅退出并冲刷数据。

### 2.3 发布模式

```bat
build_installer.bat
```

等价于：

```bash
python scripts/build.py
```

流程固定为：

```text
pytest -> 清理 build/dist -> PyInstaller -> Inno Setup -> release/
```

只打便携版：

```bash
python scripts/build.py --no-installer --zip
```

产物：

```text
../release/CPE-Tracker-<VERSION>-Windows-x64-portable.zip
../release/CPE-Tracker-<VERSION>-Setup.exe
```

发布产物放在仓库外的 `Prj3_Tracer/release/`；`dist/`、`build/` 也是构建产物，不提交 Git。

## 3. 目录职责

| 目录 | 职责 |
|---|---|
| `src/app/` | FastAPI、采集、存储、会话、数据源、桌面入口 |
| `web/` | 原生 JS 前端、Canvas 地图引擎、样式 |
| `assets/` | 图标（png/ico） |
| `packaging/` | PyInstaller spec、Inno Setup 脚本 |
| `launchers/` | Windows 桌面调试脚本 |
| `scripts/` | 构建、瓦片下载、打包辅助脚本 |
| `tests/` | 单元测试 |
| `docs/` | 分析、流程、桌面窗口、Codex 指南 |
| `.vscode/` | 任务、调试、推荐扩展 |
| `data_dev/` | 开发数据（忽略） |
| `data/`、`logs/`、`tiles/` | 运行数据（忽略） |

## 4. 数据目录规则（很重要）

所有路径统一走 `src/app/paths.py`：

```text
app_root()    程序资源（web/assets/VERSION）
data_root()   可写数据（data/logs/tiles/.env）
env_path()    data_root()/.env
```

实际位置：

| 模式 | 数据目录 |
|---|---|
| 开发 | `cpe_tracker/data_dev/` |
| 便携 | exe 旁边（存在 `portable.flag`） |
| 安装 | `%LOCALAPPDATA%\CPE-Tracker` |

**禁止**把数据写进 `C:\Program Files` 或 PyInstaller 的 `_internal`。
**禁止**提交 `data/`、`data_dev/`、`logs/`、`tiles/`、`.env`。

## 5. 版本号

唯一来源：

```text
VERSION
```

- `pyproject.toml` 使用 dynamic version；
- `config.py` 读取 `VERSION`；
- `scripts/build.py` 读取 `VERSION` 并传给 Inno Setup；
- 页面标题可以显示主版本，但不要另建版本常量。

发布时只改 `VERSION`，例如 `2.7.0` -> `2.7.1`。

## 6. 测试要求

```powershell
$env:PYTHONPATH='src'
python -m pytest -q
```

```bash
PYTHONPATH=src python -m pytest -q
```

- 修改 `TrackPoint`、CSV、SQLite schema、session、GPS 过滤，必须补/改测试；
- 修改前端，要启动 `run_dev.bat` 实际检查：开始路测、红绿轨迹、结束路测、导出 CSV；
- 修改打包，要实际运行 `dist/CPE-Tracker/CPE-Tracker.exe`，确认数据写到用户目录；
- 如果测试在沙箱里卡在 asyncio 事件循环，改用宿主环境执行，不要改业务代码来“绕过”。

## 7. 编码约定

### 后端

- Python 3.11+，类型注解，`from __future__ import annotations`；
- 异步优先；SQLite/文件 IO 用 `asyncio.to_thread`，不要阻塞事件循环；
- `TrackPoint` 是唯一数据契约；
- 采集器是数据源生命周期的唯一管理者，API 只发命令；
- 新 CPE 厂商放到 `src/app/services/sources/`，不要写死进采集器；
- 数据目录只用 `app.paths`，不要新增 `BASE_DIR` 式硬编码。

### 前端

- 原生 JS + Canvas，不引入 React/Vue/Leaflet/高德 SDK；
- 不使用 CDN，所有资源本地化；
- 颜色、图例、阈值以 `/api/v1/map/config` 为准；
- 轨迹按线段着色，颜色取两端点中较差的质量；
- 遇 `valid=false` / `gap=true` / 时间超限 / 距离超限必须断线；
- 不要在空闲时持续 60fps 全量重绘。

### 打包

- PyInstaller 使用 one-folder；
- spec 必须包含 `web/`、`assets/`、`VERSION`；
- Inno Setup 的 `AppId` 保持不变，避免升级装成两个程序；
- 安装器只写程序目录；用户数据由程序首次启动时创建；
- 卸载默认保留用户数据。

## 8. 发布检查清单

- [ ] `VERSION` 已更新
- [ ] `pytest -q` 全部通过
- [ ] `run_dev.bat` 手动检查开始/结束/导出
- [ ] `python scripts/build.py --no-installer --zip` 成功
- [ ] `dist/CPE-Tracker/CPE-Tracker.exe` 能在干净环境启动
- [ ] 数据写入 `%LOCALAPPDATA%\CPE-Tracker`，不是程序目录
- [ ] `build_installer.bat` 生成 `release/*-Setup.exe`
- [ ] 没有提交 `data/`、`logs/`、`tiles/`、`.env`、`.venv/`
- [ ] README / docs 与实际命令一致

## 9. Git 提交与分支约定

单人项目，**允许直接提交并推送（`git push`）到 `main`，不强制开 PR**。
`git-workflow` skill 里的 “No direct push to main” 规则在本仓库不适用。

- 提交信息使用 Conventional Commits：`feat` / `fix` / `docs` / `chore` / `refactor` / `test` / `build`
  - 例：`fix: 导出 CSV 前 flush 待写入队列`
  - 例：`feat: 轨迹按 RSRP/SINR 分段着色`
- 一次提交只做一件事；不要把格式化、重命名和功能改动混在一起。
- 提交信息不写 AI 署名，不写“已测试/已完成”之类无法验证的话。
- 提交前用 `git status` 确认没有 `data/`、`data_dev/`、`logs/`、`tiles/`、`.env`、`dist/`、`build/`、`release/`。
- 发布相关改动（`VERSION`、`packaging/`）单独提交，类型用 `build:` 或 `chore:`。
- 需要长期实验的大改动才开 `feature/<简短描述>` 分支；小改动直接在 `main` 上完成。

## 10. 禁止事项

- 不要把项目重写成 Qt/Electron；
- 不要引入云服务、遥测、在线地图 SDK；
- 不要提交真实 CPE 密码、`.env`、现场轨迹；
- 不要在安装版里写程序目录；
- 不要把轨迹线改回固定颜色；
- 不要为了“看起来更完整”而添加用户没要求的功能；
- 不要大范围重排/格式化无关文件；
- 不要打印或提交任何 token、密码、Cookie。

## 11. 常用命令

```text
开发：      run_dev.bat
桌面：      run_desktop.bat
桌面调试：  launchers\run_desktop_debug.bat
测试：      python -m pytest -q
便携版：    python scripts/build.py --no-installer --zip
安装包：    build_installer.bat
```

## 12. 子目录说明

- `src/app/AGENTS.md`：后端、采集、存储、会话规则
- `web/AGENTS.md`：前端、地图、轨迹着色规则
- `packaging/AGENTS.md`：PyInstaller / Inno Setup 规则

如果规则冲突，以离目标文件最近的 `AGENTS.md` 为准，但不得违反本文件的“禁止事项”。
