@echo off
setlocal

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%"
set "PYTHONPATH=%ROOT%\src"
if not defined PORT set "PORT=8080"

where pythonw >nul 2>nul
if errorlevel 1 (
    start "" python -m app.desktop
) else (
    start "" pythonw -m app.desktop
)
exit /b 0
