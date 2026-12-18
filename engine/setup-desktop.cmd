@echo off
setlocal
powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File "%~dpn0.ps1" %*
set "AIWS_SETUP_EXIT=%ERRORLEVEL%"
pause
exit /b %AIWS_SETUP_EXIT%
