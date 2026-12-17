@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Logs are also written to %~dp0logs\bridge.log
python -m qqbot_bridge
pause
