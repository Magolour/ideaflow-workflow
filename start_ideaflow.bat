@echo off
setlocal
pushd "%~dp0" || (
    echo [ERROR] Failed to enter repository directory: %~dp0
    pause
    exit /b 1
)
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -B start_ideaflow.py %*
) else (
    python -B start_ideaflow.py %*
)
popd
pause
