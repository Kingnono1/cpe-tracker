@echo off
setlocal

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%"

set "PYTHONPATH=%ROOT%\src"
set "CPE_DEV=1"
if not defined PORT set "PORT=8080"

start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 2; Start-Process 'http://127.0.0.1:%PORT%'"

python -m uvicorn app.main:app ^
    --reload ^
    --reload-dir src ^
    --host 127.0.0.1 ^
    --port %PORT%
