@echo off
rem PersonalPCMCP shared server: ONE server on http://127.0.0.1:8765/mcp that several clients use at once
rem (Claude Code, Claude Desktop and ChatGPT/Codex through the bridge). Localhost only; every client needs the token
rem from %LOCALAPPDATA%\PersonalPCMCP\secrets\mcp_http_token.txt. Keep this window open: closing it stops the server.
rem Only one server can run (a Windows mutex in the server): a second start exits with code 3 and this window
rem closes by itself; a server that stops keeps its window open, titled STOPPED, so its last message can be read.
cd /d "%~dp0"
title personal-pc shared MCP (127.0.0.1:8765)
".venv\Scripts\python.exe" -m personal_mcp.server --http %*
set RC=%ERRORLEVEL%
if "%RC%"=="3" (
    title personal-pc shared MCP - already running, closing
    echo The shared server is already running; this second copy was not started. Closing in 3 s.
    timeout /t 3 /nobreak >nul
    exit
)
title personal-pc shared MCP - STOPPED (exit %RC%)
echo.
echo The personal-pc shared server has STOPPED (exit code %RC%). Start-SharedMCP.bat starts it again.
pause
