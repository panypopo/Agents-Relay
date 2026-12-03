@echo off
setlocal
set "PY=C:\programdata\miniconda3\pythonw.exe"
if not exist "%PY%" set "PY=C:\programdata\miniconda3\python.exe"
if not exist "%PY%" set "PY=python.exe"
rem supervised start: restart on abnormal exit, codes go to %LOCALAPPDATA%\AIRelay\crash.log
start "" "%PY%" "%~dp0supervisor.py" %*
