@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Health:
curl.exe -sS --max-time 8 http://127.0.0.1:3001/health
echo.
echo.
echo 最近日志:
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Content '%~dp0logs\bridge.log' -Tail 15 -Encoding utf8"
pause
