@echo off
rem Stops the background FingerGuard process.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*finger_guard.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
echo FingerGuard stopped.
