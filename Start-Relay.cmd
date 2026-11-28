@echo off
setlocal
where python.exe >nul 2>&1
if not errorlevel 1 (
    python.exe "%~dp0app.py" %*
) else (
    py.exe -3 "%~dp0app.py" %*
)
if errorlevel 1 pause
