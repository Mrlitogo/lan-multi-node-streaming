@echo off
cd /d "%~dp0"
echo 假观众压测启动中... (close this window to stop)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0loadtest.ps1"
echo.
echo Press any key to close this window...
pause >nul
