@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

:: =====================================================================
:: CPE Tracker - Windows 一键启动
:: 双击运行；浏览器自动打开 http://127.0.0.1:8080；Ctrl+C 停止
::
:: 可移植性：整个文件夹可以随意复制 / 移动 / 改名，脚本会自检 .venv
:: （解释器能不能跑、依赖齐不齐），不行就重建，不会因为换了路径报错。
:: 分发时建议不带 .venv，首次运行会自动创建并安装依赖。
:: =====================================================================

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
cd /d "%ROOT%" || (
    echo [ERR] 无法进入目录 %ROOT%
    pause
    exit /b 1
)

:: src/ 必须可导入（app.main 在这里）
set "PYTHONPATH=%ROOT%\src"

set "COLLECT_ENABLED_ON_START=true"
set "COLLECT_INTERVAL_SEC=1.0"
set "OPEN_BROWSER=true"
if not defined PORT set "PORT=8080"
:: pip 解压 wheel 要临时空间，指到用户临时目录，避免 C:\Windows\Temp 没权限
if not defined TMPDIR set "TMPDIR=%LOCALAPPDATA%\Temp"

set "VENV=%ROOT%\.venv"
set "VENV_PY=%VENV%\Scripts\python.exe"

:: ---- 端口预检 ----
netstat -ano | findstr /R /C:":%PORT% .*LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [ERR] 端口 %PORT% 已被占用（可能是上一次没关干净）。
    echo       方案一：直接打开 http://127.0.0.1:%PORT% 继续用旧的
    echo       方案二：任务管理器结束 python.exe，或换个端口：
    echo               set PORT=8081 ^&^& run.bat
    pause
    exit /b 1
)

:: ---- 1) 现有 .venv 能不能直接用 ----
if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>&1
    if not errorlevel 1 (
        "%VENV_PY%" -c "import fastapi,uvicorn,pydantic_settings,httpx,loguru,Crypto" >nul 2>&1
        if not errorlevel 1 (
            echo [INFO] 使用项目虚拟环境（依赖已就绪）
            goto :launch
        )
    )
    echo [WARN] .venv 已存在但不可用（Python 版本不符或依赖缺失），将重建
    rmdir /s /q "%VENV%" 2>nul
)

:: ---- 2) 找一个 Python 3.11+ ----
set "BASE_PY="
call :probe "python"
if defined BASE_PY goto :make_venv
call :probe "py -3.13"
if defined BASE_PY goto :make_venv
call :probe "py -3.12"
if defined BASE_PY goto :make_venv
call :probe "py -3.11"

if not defined BASE_PY (
    echo [ERR] 没找到 Python 3.11 或更高版本，无法运行。
    echo       请到 https://www.python.org/downloads/ 安装，
    echo       安装时务必勾选 "Add Python to PATH"，然后重新双击本脚本。
    pause
    exit /b 1
)

:make_venv
echo [INFO] 找到 Python：%BASE_PY%
echo [INFO] 创建虚拟环境：%VENV%
%BASE_PY% -m venv "%VENV%"
if errorlevel 1 (
    echo [ERR] 创建虚拟环境失败（python -m venv 报错）。
    pause
    exit /b 1
)

"%VENV_PY%" -m pip install --upgrade pip >nul 2>&1

echo [INFO] 安装依赖（首次运行需联网，约 1-2 分钟）...
"%VENV_PY%" -m pip install "fastapi>=0.115" "uvicorn[standard]>=0.32" "pydantic>=2.9" "pydantic-settings>=2.6" "httpx>=0.27" "loguru>=0.7" "python-multipart>=0.0.9" "pycryptodome>=3.20" -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 (
    echo [WARN] 清华镜像失败，改用官方源重试 ...
    "%VENV_PY%" -m pip install "fastapi>=0.115" "uvicorn[standard]>=0.32" "pydantic>=2.9" "pydantic-settings>=2.6" "httpx>=0.27" "loguru>=0.7" "python-multipart>=0.0.9" "pycryptodome>=3.20"
    if errorlevel 1 (
        echo [ERR] 依赖安装失败，请检查网络 / pip 配置。
        pause
        exit /b 1
    )
)

:launch
echo [INFO] 项目目录：%ROOT%
echo [INFO] Python  ：%VENV_PY%
echo [INFO] 启动服务 ... 就绪后浏览器自动打开 http://127.0.0.1:%PORT%
echo [INFO] 按 Ctrl+C 停止。
echo.

"%VENV_PY%" -m app.main

echo.
echo [INFO] 服务已停止（退出码 %errorlevel%）。
pause
exit /b 0

:: =====================================================================
:: :probe <python 命令>
:: 检查该解释器是否 >= 3.11；是则把它的可执行路径写进 BASE_PY
:: =====================================================================
:probe
%~1 -c "import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>&1
if errorlevel 1 exit /b 1
for /f "delims=" %%p in ('%~1 -c "import sys;print(sys.executable)"') do set "BASE_PY=%%p"
exit /b 0
