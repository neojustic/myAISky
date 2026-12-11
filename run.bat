@echo off
REM myAISky - start FastAPI backend (backend/main.py) with uvicorn
chcp 65001 > nul
cd /d "%~dp0"

if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"

echo [myAISky] http://127.0.0.1:8000
python -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000

if errorlevel 1 (
    echo.
    echo [myAISky] Server failed to start. Try: pip install -r requirements.txt
    pause
)
