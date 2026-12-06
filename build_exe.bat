@echo off
rem Builds dist\FingerGuard.exe, a single file that runs without Python.
cd /d "%~dp0"
".venv\Scripts\python.exe" -m pip install -r requirements.txt pyinstaller || exit /b 1
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name FingerGuard --collect-data mediapipe --collect-binaries mediapipe ^
    --icon logo.ico --add-data "logo.ico;." --hidden-import pystray._win32 ^
    finger_guard.py || exit /b 1
echo Built dist\FingerGuard.exe
