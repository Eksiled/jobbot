@echo off
echo ===============================
echo   STOP Jobbot
echo ===============================
echo.
echo [1/2] Disabling scheduled task...
schtasks /Change /TN "Jobbot" /DISABLE
echo.
echo [2/2] Ending the process...
schtasks /End /TN "Jobbot"
timeout /t 2 >nul

echo.
echo --- Result ---
tasklist /FI "IMAGENAME eq pythonw.exe" 2>nul | find /I "pythonw.exe" >nul
if errorlevel 1 (
  echo [OK] No pythonw processes remain.
) else (
  echo [!] pythonw.exe is still running. It may belong to another application.
  echo     No global kill was attempted. Check Task Manager and the Jobbot task.
)
echo.
echo To start again: run start_bot.bat
echo.
pause
