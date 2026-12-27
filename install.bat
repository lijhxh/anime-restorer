@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
python setup_env.py
if errorlevel 1 (
  echo Installation failed. Please read the error above and retry.
  pause
  exit /b 1
)
echo Installation complete. Double-click start.bat to launch.
pause
