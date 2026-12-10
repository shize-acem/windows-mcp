@echo off
rem FileFinder: search file names and the text inside files, in the index built by Build-FileIndex.bat.
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo FileFinder is not set up on this computer yet: follow "Use" in README.md once ^(it creates the .venv folder^).
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m filefinder
