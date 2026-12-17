@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在停止旧的桥接进程...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'pythonw.exe' -and $_.CommandLine -match 'qqbot_bridge' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
timeout /t 2 /nobreak >nul
echo 正在启动...
start "" wscript.exe "%~dp0start-hidden.vbs"
timeout /t 6 /nobreak >nul
echo.
echo Health:
curl.exe -sS --max-time 8 http://127.0.0.1:3001/health
echo.
echo 日志: %~dp0logs\bridge.log
pause
