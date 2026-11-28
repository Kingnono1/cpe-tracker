@echo off
setlocal EnableDelayedExpansion

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

set "WIN_DRIVE=%ROOT:~0,1%"
rem lowercase the drive letter (WSL mount is /mnt/d, Linux is case-sensitive)
for %%L in (a b c d e f g h i j k l m n o p q r s t u v w x y z) do if /I "%WIN_DRIVE%"=="%%L" set "WIN_DRIVE=%%L"
set "REL=%ROOT:~2%"
set "REL=%REL:\=/%"
set "WSL_DIR=/mnt/%WIN_DRIVE%%REL%"

echo ============================================================
echo   Build CPE-Tracker deb (one-click, via WSL)
echo   Project dir : %WSL_DIR%
echo ============================================================
echo.

set "DISTRO=Ubuntu"
wsl.exe -l -q 2>nul | findstr /I /C:"Ubuntu" >nul 2>nul
if errorlevel 1 set "DISTRO="

echo Building in WSL (first run pulls Debian 11 chroot, may take minutes)...
echo.

if defined DISTRO (
    wsl.exe -d %DISTRO% --cd "%WSL_DIR%" -- bash packaging/build_deb_chroot.sh
) else (
    wsl.exe --cd "%WSL_DIR%" -- bash packaging/build_deb_chroot.sh
)

echo.
echo ============================================================
echo   Build finished. Output in:
echo     %ROOT%\..\release\
echo ============================================================
pause
