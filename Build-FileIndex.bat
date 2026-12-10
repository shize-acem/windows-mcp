@echo off
rem Build-FileIndex: build or refresh the FileFinder index (the file-search cache) ONCE, then stop.
rem Run it the first time, and again whenever you want new files to be findable. Only new or changed files are read,
rem so a refresh is much faster than the first build. Nothing else re-indexes on its own; the agent's file_search
rem (personal-pc MCP) and the FileFinder window only read this cache.
rem   Build-FileIndex.bat                 names and the text inside files
rem   Build-FileIndex.bat --names-only    names only (fast)
rem   Build-FileIndex.bat --retry-failed  also re-read files that failed before
rem Folders and settings: %LOCALAPPDATA%\FileFinder\config.json ("roots", "exclude_paths", ...).
cd /d "%~dp0"
title FileFinder - building the file index
if not exist ".venv\Scripts\python.exe" (
    echo FileFinder is not set up on this computer yet: follow "Use" in README.md once ^(it creates the .venv folder^).
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m filefinder index %*
set RC=%ERRORLEVEL%
echo.
".venv\Scripts\python.exe" -m filefinder stats
echo.
if "%RC%"=="0" (
    title FileFinder - index ready
    echo Done. The index is ready; close this window.
) else (
    title FileFinder - index NOT updated
    echo The index was not updated ^(exit code %RC%^): see the message above.
)
pause
