@echo off
setlocal
set "ROOT=%~dp0.."
pushd "%ROOT%"
set "PYTHONPATH=%ROOT%\src"
python scripts\probe_cpe.py %*
set "CODE=%ERRORLEVEL%"
popd
echo.
pause
exit /b %CODE%
