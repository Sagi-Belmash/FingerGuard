@echo off
rem Runs with a camera preview window so you can see what it detects.
rem Keys in the preview window: p = pause/resume, q = quit.
cd /d "%~dp0"
".venv\Scripts\python.exe" "finger_guard.py" --preview
