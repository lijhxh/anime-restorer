@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
echo Starting Anime Restorer...
echo Please keep this window open while processing.
call conda run --no-capture-output -n anime-restorer python launch.py
set "RESTORER_EXIT=%ERRORLEVEL%"
if not "%RESTORER_EXIT%"=="0" (
  echo Startup failed. Please read the error above.
  echo If this is the first run, run install.bat first.
  pause
)
exit /b %RESTORER_EXIT%
