@echo off
setlocal

for %%I in ("%~dp0..\..") do set "ROOT=%%~fI"
cd /d "%ROOT%"
set "PYTHONPATH=%ROOT%\src"
if not defined PORT set "PORT=8080"

python -m app.desktop
if errorlevel 1 (
    echo.
    echo [ERR] Desktop window failed. See logs\desktop_error.log
    pause
)
