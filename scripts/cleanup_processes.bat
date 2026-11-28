@echo off
rem Kill all lingering cpe-tracker processes (requires admin)
taskkill /F /IM cpe-tracker.exe 2>nul
if errorlevel 1 (
    echo [WARN] Unable to kill. Right-click this file and "Run as administrator".
) else (
    echo [OK] All cpe-tracker processes terminated.
)
echo.
echo Also killing leftover python services on 8080-8099...
for /L %%P in (8080,1,8099) do (
    for /F "tokens=5" %%A in ('netstat -ano ^| findstr "LISTENING" ^| findstr ":%%P "') do (
        taskkill /F /PID %%A 2>nul
    )
)
echo Done.
pause
