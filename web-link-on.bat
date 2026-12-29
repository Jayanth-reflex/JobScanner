@echo off
setlocal
title Job scanner - web link
set "TS=%ProgramFiles%\Tailscale\tailscale.exe"
if not exist "%TS%" (
  echo Installing Tailscale. Accept the Windows question if it appears.
  winget install -e --id Tailscale.Tailscale --source winget
)
if not exist "%TS%" (
  echo Tailscale could not be installed. Install it from https://tailscale.com/download and start this file again.
  pause
  exit /b 1
)
echo If a browser page opens, sign in to your Tailscale account and connect this device.
"%TS%" up || goto :failed
echo.
echo If a web address for approval appears below, open it and turn on Funnel and HTTPS. This window then goes on.
"%TS%" funnel --bg 8766 || goto :failed
echo.
echo The web link is the https address below. The first time, it can take 10 minutes until it opens.
"%TS%" funnel status
pause
exit /b 0

:failed
echo.
echo The web link is not on. Fix the problem above and start this file again.
pause
exit /b 1
