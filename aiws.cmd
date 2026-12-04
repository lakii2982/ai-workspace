@echo off
setlocal DisableDelayedExpansion
if not exist "%~dp0engine\.venv\Scripts\python.exe" (
    >&2 echo AI WorkSpace is not installed. Run install.cmd first.
    exit /b 1
)
"%~dp0engine\.venv\Scripts\python.exe" -X utf8 "%~dp0engine\upgrade.py" %*
exit /b %ERRORLEVEL%
