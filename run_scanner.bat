@echo off
rem Runs the NSE FnO scanner. Keep the VPN on.
rem   run_scanner.bat                    scan the latest day
rem   run_scanner.bat --date 2026-11-20  scan as of a past day
rem   run_scanner.bat silent             used by the scheduled task (no window to close)
cd /d "%~dp0"
if /i "%~1"=="silent" (
  "..\.venv\Scripts\python.exe" fno_scanner.py
  exit /b %ERRORLEVEL%
)
"..\.venv\Scripts\python.exe" fno_scanner.py %*
echo.
pause
