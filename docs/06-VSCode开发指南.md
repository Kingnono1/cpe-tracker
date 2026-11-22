# VS Code 开发指南

## 1. 打开项目

VS Code → File → Open Folder：

```text
D:\Project\Codex_proj\Prj3_Tracer\cpe_tracker
```

不要打开上一级 `Prj3_Tracer`，否则 Python 路径、测试和任务会多一层。

## 2. 推荐扩展

`.vscode/extensions.json` 已配置推荐扩展，打开项目时 VS Code 会提示安装：

- Python
- Pylance
- Python Debugger
- Ruff
- Even Better TOML
- YAML
- EditorConfig

## 3. 选择 Python 解释器

`.vscode/settings.json` 默认指向：

```text
D:\Software\Anaconda\python.exe
```

如果你的 Python 不在这个位置：

1. `Ctrl+Shift+P`
2. `Python: Select Interpreter`
3. 选你自己的 Python 3.11+

项目依赖已经装在当前 Anaconda 环境里；`run_dev.bat`、`run_desktop.bat`、
`python scripts/build.py` 也都使用这个解释器。

## 4. 开发模式

### 方式 A：VS Code 任务

`Ctrl+Shift+P` → `Tasks: Run Task` → **Dev: 启动开发服务**。

然后运行 **Dev: 打开浏览器**，或手动打开：

```text
http://127.0.0.1:8080
```

### 方式 B：双击

```text
run_dev.bat
```

开发模式特点：

- `CPE_DEV=1`
- 数据写到 `data_dev/`
- 改 `src/app/*.py` 自动重载
- 改 `web/` 后浏览器刷新

## 5. 调试后端

按 `F5`，选择：

```text
FastAPI Debug (no reload)
```

可以在 `src/app/` 里打断点。调试配置不启用 reload，避免子进程导致断点失效。

## 6. 编辑前端

前端是原生 JS + Canvas，没有构建步骤：

```text
web/index.html
web/js/app.js
web/js/map-engine.js
web/js/coord.js
web/css/theme.css
```

改完直接刷新浏览器。后端已经对 `/static` 设置了 `no-store`，不会拿旧缓存。

## 7. 测试

任务：

```text
Test: pytest
```

或终端：

```powershell
$env:PYTHONPATH='src'
python -m pytest -q
```

## 8. 构建发布

VS Code 任务：

- **Build: 便携 ZIP** → `scripts/build.py --no-installer --zip`
- **Build: 安装包** → `scripts/build.py`

产物写到仓库外：

```text
D:\Project\Codex_proj\Prj3_Tracer\release\
```

安装包需要先安装 Inno Setup 6。

## 9. Git

左侧 Source Control：

1. 改完代码；
2. 写 commit message；
3. Commit；
4. Sync/Push。

远端已配置：

```text
git@github.com:Kingnono1/cpe-tracker.git
```

## 10. 目录说明

```text
src/app/        后端
web/            前端
assets/         图标
packaging/      PyInstaller + Inno Setup
scripts/        构建与瓦片脚本（legacy/ 为旧脚本）
launchers/      Linux/调试/旧浏览器启动脚本
docs/           文档
tests/          测试
.vscode/        VS Code 任务与调试配置
```

根目录只保留三个主入口：

```text
run_dev.bat
run_desktop.bat
build_installer.bat
```

## 11. 看不到某些文件夹？

`.vscode/settings.json` 默认隐藏了：

```text
.venv/  __pycache__/  .pytest_cache/
data_dev/  logs/  tiles/  build/  dist/  release/
```

这是为了让 Explorer 看起来干净。需要查看时，删除 `files.exclude` 里对应项即可。
