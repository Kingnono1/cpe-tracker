# 启动脚本

仓库根只保留三个主入口：

```text
run_dev.bat         Windows 开发模式
run_desktop.bat     Windows 桌面窗口
build_installer.bat Windows 发布构建
```

其他平台/调试脚本在这里：

## Windows

```text
launchers\windows\run_browser.bat       旧浏览器模式（会自建 .venv）
launchers\windows\run_desktop_debug.bat 桌面窗口调试，保留控制台
```

## Linux / macOS

```text
launchers/linux/run_dev.sh              开发模式
launchers/linux/run_desktop.sh          桌面窗口
launchers/linux/run_browser.sh          旧浏览器模式（会自建 .venv）
launchers/linux/cpe-client.sh           桌面快捷方式 start/stop
```
