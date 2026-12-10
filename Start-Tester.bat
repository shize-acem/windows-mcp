@echo off
rem PersonalPCMCP Tester: operating mode, STOP switch, live mirror, approvals, control levels.
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo The control panel is not set up on this computer yet.
    echo Ask a grown-up to follow "Use" in README.md once ^(it creates the .venv folder^).
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m tester.app
