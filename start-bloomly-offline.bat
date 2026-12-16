@echo off
rem Double-click to start Bloomly offline (local data, no login, works without internet). Phones on the same Wi-Fi/hotspot can open it too.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-bloomly.ps1" -Mode offline
pause
