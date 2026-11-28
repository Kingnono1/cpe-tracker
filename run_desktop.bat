@echo off
setlocal EnableDelayedExpansion

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%"
set "PYTHONPATH=%ROOT%\src"
if not defined PORT set "PORT=8080"

rem ============================================================
rem 探测一个真正装了 pywebview 的 Python，优先用它启动窗口模式。
rem 否则 PATH 里排第一的 pythonw 可能是别的（如 IDE 内置 Python），
rem 没装 pywebview 会导致窗口模式降级成浏览器（“网页版”）。
rem ============================================================

set "PY="
set "PYW="

rem 1) 先看显式指定的 PYTHON_EXE / PYTHONW_EXE（用户可自己指定）
if defined PYTHONW_EXE if exist "%PYTHONW_EXE%" set "PYW=%PYTHONW_EXE%"
if defined PYTHON_EXE  if exist "%PYTHON_EXE%"  set "PY=%PYTHON_EXE%"

rem 2) 依次探测候选解释器，第一个能 import webview 的即采用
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

rem 3) 兜底：用 PATH 里的 python/pythonw
if not defined PYW if not defined PY (
    where pythonw >nul 2>nul && set "PYW=pythonw"
    if not defined PYW where python >nul 2>nul && set "PY=python"
)

if defined PYW (
    start "" "%PYW%" -m app.desktop
) else if defined PY (
    start "" "%PY%" -m app.desktop
) else (
    echo [错误] 未找到可用的 Python。请安装 Python 3.11+ 并安装依赖。
    pause
)
exit /b 0
