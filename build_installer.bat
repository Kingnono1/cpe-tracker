@echo off
setlocal

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%"

python scripts\build.py %*
if errorlevel 1 (
    echo.
    echo [ERR] Build failed.
    pause
    exit /b 1
)

echo.
echo [OK] Check the release folder.
pause
