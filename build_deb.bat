@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul

rem ============================================================
rem  一键构建 CPE-Tracker deb（Windows 侧双击运行）
rem
rem  内部调用 WSL（Ubuntu）执行 build_deb_chroot.sh，自动：
rem    - 首次自动拉取 Debian 11 chroot（之后复用）
rem    - 构建 deb + 生成 sha256 + BUILD-INFO.md
rem    - 产物输出到 release\ 目录
rem
rem  注意：必须从你本人的桌面双击运行；在沙箱/自动化环境里
rem  wsl.exe 可能被安全策略拦截。
rem ============================================================

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

rem 项目在 Windows 的路径 -> WSL 挂载路径
set "WIN_DRIVE=%ROOT:~0,1%"
set "WSL_PATH=/mnt/%WIN_DRIVE%"
rem 去掉盘符冒号，拼剩余路径（反斜杠转斜杠）
set "REL=%ROOT:~2%"
set "REL=%REL:\=/%"
set "WSL_DIR=%WSL_PATH%%REL%"

echo ============================================================
echo  一键构建 CPE-Tracker deb
echo  项目目录 : %WSL_DIR%
echo ============================================================
echo.

rem 优先用 Ubuntu 发行版；若不存在则用默认发行版
set "DISTRO=Ubuntu"
wsl.exe -l -q 2>nul | findstr /I /C:"Ubuntu" >nul 2>nul
if errorlevel 1 set "DISTRO="

echo 正在 WSL 中构建（首次会拉取 Debian 11 chroot，约几分钟）...
echo.

if defined DISTRO (
    wsl.exe -d %DISTRO% --cd "%WSL_DIR%" -- bash packaging/build_deb_chroot.sh
) else (
    wsl.exe --cd "%WSL_DIR%" -- bash packaging/build_deb_chroot.sh
)

echo.
echo ============================================================
echo  构建结束。产物在：
echo    %ROOT%\..\release\
echo ============================================================
pause
