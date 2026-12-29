@echo off
setlocal
cd /d "%~dp0"
if exist "JarvisClapSentinel.exe" (
    start "" "%~dp0JarvisClapSentinel.exe"
)
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "%~dp0jarvis.py" --tray
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run-jarvis.ps1" --tray
)
