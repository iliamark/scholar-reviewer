@echo off
rem One-time setup on Windows: start Scholar Reviewer in the background at every login and add a desktop icon.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-windows.ps1"
pause
