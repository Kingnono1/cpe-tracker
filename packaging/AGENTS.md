# AGENTS.md — 打包

## 构建链

```text
scripts/build.py
  -> pytest
  -> PyInstaller (CPE-Tracker.spec)
  -> Inno Setup (installer.iss)
  -> ../release/（仓库外）
```

## 规则

- 只做 one-folder，不做 one-file。
- spec 必须包含 `web/`、`assets/`、`VERSION`。
- 不要用 `collect_all` 全量收集；按需 hidden imports + 官方 hook。
- Windows 只保留 edgechromium/winforms/mshtml/win32 后端；Linux 只保留 gtk/qt。
- Inno Setup 的 `AppId` 不得随意修改。
- 版本号只从 `VERSION` 读取，通过 `/DAppVersion=` 传入。
- 安装器只写 `{app}`；用户数据由程序写到 `%LOCALAPPDATA%`。
- 卸载默认保留用户数据。
- 不把 `data/`、`logs/`、`tiles/`、`.env`、`.venv/` 打进安装包。
- 便携 zip 必须包含 `portable.flag`；打包完成后从 `dist` 移除该文件，保持 dist 为发布版。

## 验证

构建后必须启动一次：

```text
dist\CPE-Tracker\CPE-Tracker.exe
```

确认窗口能打开、能采集、数据写到 `%LOCALAPPDATA%\CPE-Tracker`。
