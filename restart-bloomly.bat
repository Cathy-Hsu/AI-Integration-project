@echo off
rem Double-click to restart Bloomly: stop the old server on port 8000, start a new one, open the browser.
cd /d "%~dp0"
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /c:":8000 " ^| findstr LISTENING') do taskkill /PID %%p /F >nul 2>&1
start "" cmd /c "timeout /t 4 >nul & start http://127.0.0.1:8000"
echo Bloomly is starting... close this window to stop it.
.venv_mcp\Scripts\python.exe task_planner\planner_web.py
