@echo off
cd /d "%~dp0"
py -3 main.py
if errorlevel 1 (
    echo Python 3 not found via py launcher, trying python...
    python main.py
)
pause
