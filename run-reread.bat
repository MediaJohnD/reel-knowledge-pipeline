@echo off
REM Reel Reread Runner
REM One round of rereading older videos for on-screen text. The task starts it at 9:30, 14:00 and 18:30.
REM Never aborts the schedule: always exits 0.

setlocal enabledelayedexpansion
cd /d "%~dp0"

if not exist "data\logs" mkdir "data\logs"

for /f "tokens=2-4 delims=/ " %%a in ('date /t') do (set mydate=%%c-%%a-%%b)
for /f "tokens=1-2 delims=/:" %%a in ('time /t') do (set mytime=%%a-%%b)
set logfile=data\logs\reread-%mydate%_%mytime%.log

uv run python -u scripts\reread_visuals.py --apply --minutes 200 --wait >> "!logfile!" 2>&1
exit /b 0
