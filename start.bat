@echo off
rem Start Scholar Reviewer on Windows and open it in the browser. Double-click this file.
rem Keep this window open while you use it; close it (or press Ctrl+C) to stop.
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 scholar.py review %*
) else (
  python scholar.py review %*
)
if errorlevel 1 pause
