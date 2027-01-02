@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  .venv\Scripts\python.exe run.py --restart --no-browser %*
) else (
  python run.py --restart --no-browser %*
)
pause
