@echo off
REM One-time setup: creates a private Python environment and installs dependencies.
cd /d "%~dp0"
where py >nul 2>nul && (py -3 -m venv .venv) || (python -m venv .venv)
if errorlevel 1 (
  echo Could not create a virtual environment. Install Python 3.9+ from python.org first.
  pause & exit /b 1
)
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt
echo.
echo Setup complete. Double-click run.bat to start.
pause
