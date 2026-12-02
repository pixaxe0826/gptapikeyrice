@echo off
cd /d "%~dp0"
python -m pip install --target .runtime\packages -r requirements-browser.txt
if errorlevel 1 pause
