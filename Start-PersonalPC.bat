@echo off
rem PersonalPCMCP: ONE double-click starts everything.
rem   1. the shared MCP server (http://127.0.0.1:8765/mcp, localhost only) in its own minimized window
rem   2. the Tester (control panel: mode, STOP, approvals)
rem Clients (Claude Code, Claude Desktop, Codex) connect through personal_mcp.bridge (see README).
rem If the server is already running, the second copy exits by itself (code 3) and only the Tester opens.
rem If the Tester is already open, it says so. Closing the server window stops the server.
cd /d "%~dp0"
if /i "%~1"=="server" goto server

if not exist ".venv\Scripts\pythonw.exe" (
    echo PersonalPC is not set up on this computer yet.
    echo Ask a grown-up to follow "Use" in README.md once ^(it creates the .venv folder^).
    pause
    exit /b 1
)
if not exist "%LOCALAPPDATA%\PersonalPCMCP\secrets\mcp_http_token.txt" (
    echo The shared server needs its token file first:
    echo   %LOCALAPPDATA%\PersonalPCMCP\secrets\mcp_http_token.txt
    echo Ask a grown-up to create it once ^(README.md, "Several clients at once", step 1^).
    pause
    exit /b 1
)
start "Windows MCP server" /min cmd /c ""%~f0" server"
start "" ".venv\Scripts\pythonw.exe" -m tester.app
exit /b 0

:server
title Windows MCP server (127.0.0.1:8765)
".venv\Scripts\python.exe" -m personal_mcp.server --http
set RC=%ERRORLEVEL%
if "%RC%"=="3" exit /b 0
title Windows MCP server - STOPPED (exit %RC%)
echo.
echo The Windows MCP server has STOPPED (exit code %RC%). Start-PersonalPC.bat starts it again.
pause
exit /b %RC%
