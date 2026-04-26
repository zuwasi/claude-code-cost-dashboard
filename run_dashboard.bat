@echo off
REM Launches the Claude Code Cost Dashboard (Qt6).
setlocal
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo Python not found on PATH.
    pause
    exit /b 1
)
start "" pythonw "%~dp0claude_cost_dashboard.py"
endlocal
