@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv. Install the Python requirements first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m evaluation web --open
pause
