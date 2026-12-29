@echo off
"%ProgramFiles%\Tailscale\tailscale.exe" funnel --https=443 off
"%ProgramFiles%\Tailscale\tailscale.exe" funnel status
pause
