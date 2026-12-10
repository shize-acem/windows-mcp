@echo off
rem Workflow Recorder: records a screen area plus your clicks/shortcuts, the MCP agents actions and step marks
rem (recorder\workflow_recorder.py). Typed text is never recorded. Needs ffmpeg on PATH.
rem Hotkeys while recording: Ctrl+Alt+P pause/resume, Ctrl+Alt+M mark step, Ctrl+Alt+S stop and save.
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" recorder\workflow_recorder.py
