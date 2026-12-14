@echo off
REM Weekly reel report: scan the three machines, pick, render. A separate task sends the files.
setlocal enabledelayedexpansion
cd /d "%~dp0"

if not exist "data\logs" mkdir "data\logs"
for /f %%a in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set day=%%a

uv run python scripts\weekly_report.py --queue-missed >> "data\logs\weekly-%day%.log" 2>&1
exit /b %ERRORLEVEL%
