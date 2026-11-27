@echo off
setlocal

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%"

set "PYTHONPATH=%ROOT%\src"
set "CPE_DEV=1"
if not defined PORT set "PORT=8080"

echo 服务启动中，就绪后会自动打开浏览器...
start "" powershell -NoProfile -WindowStyle Hidden -Command "$u='http://127.0.0.1:%PORT%/api/v1/health'; for($i=0;$i -lt 80;$i++){ try { $r=Invoke-WebRequest -UseBasicParsing $u -TimeoutSec 1; if($r.StatusCode -lt 500){ Start-Process 'http://127.0.0.1:%PORT%'; break } } catch {}; Start-Sleep -Milliseconds 500 }"

python -m uvicorn app.main:app ^
    --reload ^
    --reload-dir src ^
    --host 127.0.0.1 ^
    --port %PORT%
