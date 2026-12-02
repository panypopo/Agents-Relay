@echo off
setlocal
set "PY=C:\programdata\miniconda3\pythonw.exe"
if not exist "%PY%" set "PY=C:\programdata\miniconda3\python.exe"
if not exist "%PY%" set "PY=python.exe"
start "" "%PY%" "%~dp0app.py" %*
