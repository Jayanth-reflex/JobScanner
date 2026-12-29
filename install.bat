@echo off
setlocal
title Job scanner - install
cd /d "%~dp0"
set "VENV=%LOCALAPPDATA%\JobScanner\venv"

echo Step 1 of 4: Python
call :find_python
if not defined PY (
  echo Python was not found. Installing Python 3.12.
  winget install -e --id Python.Python.3.12 --source winget --scope user
  call :find_python
)
if not defined PY (
  echo Python could not be installed. Install it from https://www.python.org/downloads/ and start install.bat again.
  goto :failed
)

echo Step 2 of 4: the browser that reads the job pages. This can take a few minutes.
if not exist "%VENV%\Scripts\python.exe" %PY% -m venv "%VENV%" || goto :failed
"%VENV%\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt || goto :failed
"%VENV%\Scripts\python.exe" -m playwright install chromium || goto :failed

echo.
echo Step 3 of 4: who may log in
if exist "profiles\users.json" (
  echo The profiles in this folder are kept.
) else (
  echo Make the owner profile. The owner can see and change every profile.
  "%VENV%\Scripts\python.exe" add_profile.py || goto :failed
)
:more
choice /c YN /m "Add another person"
if errorlevel 2 goto :shortcuts
"%VENV%\Scripts\python.exe" add_profile.py
goto :more

:shortcuts
echo.
echo Step 4 of 4: shortcuts
set "TARGET=%~dp0start.bat"
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\Job scanner.lnk');$s.TargetPath=$env:TARGET;$s.WindowStyle=7;$s.Save()"
echo There is now a "Job scanner" shortcut on the desktop.
choice /c YN /m "Start the job scanner by itself when you log in to Windows"
if errorlevel 2 goto :done
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\Job scanner.lnk');$s.TargetPath=$env:TARGET;$s.Arguments='quiet';$s.WindowStyle=7;$s.Save()"

:done
echo.
echo Installed. Double-click "Job scanner" on the desktop to start it.
echo To open it from other devices, start web-link-on.bat after that.
pause
exit /b 0

:failed
echo.
echo The install stopped because of the problem above.
pause
exit /b 1

:find_python
set "PY="
for %%V in (313 312) do (
  if exist "%ProgramFiles%\Python%%V\python.exe" set PY="%ProgramFiles%\Python%%V\python.exe"
  if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set PY="%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
)
exit /b 0
