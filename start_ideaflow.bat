@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B start_ideaflow.py %*
) else (
    python -B start_ideaflow.py %*
)
pause
