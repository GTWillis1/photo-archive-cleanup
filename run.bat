@echo off
REM Starts Photo Dedupe. Optionally drag a folder onto this file.
cd /d "%~dp0"
if not exist .venv\Scripts\pythonw.exe (
  echo Run setup.bat first.
  pause & exit /b 1
)
start "" .venv\Scripts\pythonw.exe dedupe.py %*
