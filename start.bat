@echo off
rem Starts AntiFingerBiting silently in the background (no window).
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" "finger_guard.py"
