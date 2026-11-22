@echo off
setlocal

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%"
set "PYTHONPATH=%ROOT%\src"
if not defined PORT set "PORT=8080"

python -m app.desktop
if errorlevel 1 (
    echo.
    echo [ERR] Desktop window failed. See logs\desktop_error.log
    pause
)
