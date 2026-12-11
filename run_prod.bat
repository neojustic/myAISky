@echo off
REM myAISky - 24/7 unattended server (no --reload, no pause)
REM Restarts uvicorn 10s after it exits. Output: logs\server.log
REM Started at logon by Task Scheduler (scripts\install_service.ps1).
chcp 65001 > nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "logs" mkdir "logs"

:loop
echo [%date% %time%] myAISky server start >> "logs\server.log"
"%PY%" -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --no-access-log >> "logs\server.log" 2>&1
echo [%date% %time%] myAISky server exited (code %errorlevel%), restarting in 10s >> "logs\server.log"
ping -n 11 127.0.0.1 > nul
goto loop
