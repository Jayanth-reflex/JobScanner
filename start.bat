@echo off
cd /d "%~dp0"
set "PYTHON=%LOCALAPPDATA%\JobScanner\venv\Scripts\python.exe"
if not exist "%PYTHON%" goto :install_first
if not exist "profiles\users.json" goto :install_first
set "OPTION="
if "%~1"=="quiet" set "OPTION=--quiet"
start "Job scanner - keep this window open" /min "%PYTHON%" dashboard.py %OPTION%
exit /b 0

:install_first
echo Start install.bat first.
pause
exit /b 1
