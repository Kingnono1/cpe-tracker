# Codex 开发与发布指南

当前开发与发布范围：**Windows**（安装包 / 便携版）+ **Ubuntu、Debian**（`.deb`，原生窗口 + 浏览器兜底）。

## 1. Codex 会自动读什么

在本仓库打开 Codex 后，优先读：

```text
AGENTS.md
src/app/AGENTS.md
web/AGENTS.md
packaging/AGENTS.md
```

根文件定义总体边界；子目录文件定义该目录的专属规则。发生冲突时，离目标文件最近的规则优先，但不得违反根文件的“禁止事项”。

## 2. 一次开发任务的推荐提示词

```text
先读 AGENTS.md 和相关子目录 AGENTS.md。
任务：<具体需求>
要求：
1. 只改与需求相关的文件；
2. 修改后运行 pytest；
3. 如果是前端改动，说明如何在 run_dev.bat 中验证；
4. 最后总结改了哪些文件、如何验证。
```

## 3. 修 Bug 的提示词

```text
先读 AGENTS.md。
现象：<复现步骤>
期望：<正确行为>
要求：先定位根因，不要先改表面现象；补一个能复现的测试；修完运行 pytest。
```

## 4. 发布任务的提示词

```text
准备发布 <VERSION>：
1. 更新 VERSION；
2. 运行 pytest；
3. 运行 python scripts/build.py --no-installer --zip；
4. 启动 dist/CPE-Tracker/CPE-Tracker.exe 验证；
5. 如果本机装了 Inno Setup，运行 build_installer.bat；
6. 检查项目根 `release/` 产物，并确认没有提交 data/logs/tiles/.env。
```

## 5. 两种模式的区别

| 模式 | 入口 | 数据 | 用途 |
|---|---|---|---|
| 开发 | `run_dev.bat` | `data_dev/` | 改代码、热重载、浏览器调试 |
| 桌面 | `run_desktop.bat` | `%LOCALAPPDATA%\CPE-Tracker` | 验证真实窗口体验 |
| 发布 | `build_installer.bat` | 安装后同上 | 生成给别人的安装包 |

开发时不要反复打包；发布时不要手工拷文件。

## 6. Codex 的工作纪律

- 先读代码，再改；不要凭印象重写。
- 小步修改，避免整文件重排。
- 改后端契约要同步 CSV/SQLite/前端/测试。
- 改前端要在 `run_dev.bat` 里实际验证，不要只看代码。
- 改打包要实际运行 `dist` 里的 exe。
- 不打印 token、密码、Cookie、`.env` 内容。
- 不提交 `data/`、`logs/`、`tiles/`、`.env`、`.venv/`。
- 不确定时只问一个最关键的问题。

## 7. Git 流程

```bash
git add .
git commit -m "说明"
git push
```

远端：

```text
git@github.com:Kingnono1/cpe-tracker.git
```

## 8. 常见问题

- **GitHub 网页登录超时**：本机 SSH key 可用，优先用 SSH remote。
- **pywebview 窗口不出现**：看 `logs/desktop_stdout.log` 和 `logs/desktop_error.log`。
- **测试卡在 asyncio**：在宿主环境执行，不要在沙箱里跑事件循环测试。
- **首次 pip 安装失败**：检查 `HTTP_PROXY/HTTPS_PROXY` 是否指向已停止的代理。
- **Inno Setup 找不到**：安装 Inno Setup 6，或设置 `ISCC` 环境变量。
