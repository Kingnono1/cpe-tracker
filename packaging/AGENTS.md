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
- 只保留 Windows 后端：edgechromium/winforms/mshtml/win32。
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

## Linux(.deb)

- 必须在 **Debian 11（glibc 2.31 / Python 3.9）** 中构建；在 22.04 / 24.04
  上构建的包无法在 Ubuntu 20.04 上安装（`libc6` 依赖不满足）。
- Linux 打包必须包含 pywebview + GTK/WebKit：PyInstaller 收集 `webview`、`gi`，
  `Depends` 声明 `gir1.2-gtk-3.0` 和 `gir1.2-webkit2-4.0 | gir1.2-webkit2-4.1`。
- 打包前必须运行 `packaging/patch_pywebview.py`：它给 pywebview 6.x 补 WebKit2 4.0
  的 `run_javascript` / `navigation` / `EventTarget` 兼容分支，否则 Ubuntu 20.04
  上窗口能开但页面是空白。
- 用 Xvfb + openbox 验收：必须看到 `WebSocket /ws [accepted]`，且日志无
  `pywebview` / `WebKitJavascriptError`。
- 入口必须是 `/usr/bin/cpe-tracker` 包装脚本（写 launcher.log + 失败弹窗），
  不要用指向 `/opt/cpe-tracker/cpe-tracker` 的符号链接。
- `.desktop` 的 `Exec` 指向 `/usr/bin/cpe-tracker`，并附一个
  `cpe-tracker-doctor.desktop` 诊断入口。
