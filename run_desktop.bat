@echo off
setlocal EnableDelayedExpansion

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%"
set "PYTHONPATH=%ROOT%\src"
if not defined PORT set "PORT=8080"

rem ============================================================
rem Probe for a Python that actually has pywebview, and use it to
rem launch the desktop window. Otherwise the first pythonw on PATH
rem may be an IDE builtin Python without pywebview, which makes the
rem window mode fall back to a browser ("web version").
rem ============================================================

set "PY="
set "PYW="

rem 1) explicit overrides
if defined PYTHONW_EXE if exist "%PYTHONW_EXE%" set "PYW=%PYTHONW_EXE%"
if defined PYTHON_EXE  if exist "%PYTHON_EXE%"  set "PY=%PYTHON_EXE%"

rem 2) probe known interpreters, first one that can import webview wins
if not defined PYW if not defined PY (
    for %%P in (
        "D:\Software\Anaconda\python.exe"
        "D:\Software\Anaconda\pythonw.exe"
        "D:\Software\Python\python.exe"
        "D:\Software\Python\pythonw.exe"
    ) do (
        if not defined PY if not defined PYW (
            if exist %%P (
                %%P -c "import webview" >nul 2>nul
                if not errorlevel 1 (
                    echo %%P | findstr /I "pythonw" >nul && set "PYW=%%~P" || set "PY=%%~P"
                )
            )
        )
    )
)

rem 3) fallback to PATH python/pythonw
if not defined PYW if not defined PY (
    where pythonw >nul 2>nul && set "PYW=pythonw"
    if not defined PYW where python >nul 2>nul && set "PY=python"
)

if defined PYW (
    start "" "%PYW%" -m app.desktop
) else if defined PY (
    start "" "%PY%" -m app.desktop
) else (
    echo [ERROR] No usable Python found. Install Python 3.11+ and dependencies.
    pause
)
exit /b 0
