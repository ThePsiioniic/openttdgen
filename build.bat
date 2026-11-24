@echo off
setlocal
cd /d "%~dp0"

set PYTHON=.venv\Scripts\python.exe

if not exist "%PYTHON%" (
    echo creating .venv
    py -3 -m venv .venv
    if errorlevel 1 python -m venv .venv
)
if not exist "%PYTHON%" (
    echo no python found, install Python 3.11 or newer
    exit /b 1
)

"%PYTHON%" .\tools\build_exe.py
exit /b %ERRORLEVEL%