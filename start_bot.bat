@echo off
echo ===============================
echo   START Jobbot
echo ===============================
echo.
echo [1/2] Enabling scheduled task...
schtasks /Change /TN "Jobbot" /ENABLE
echo.
echo [2/2] Running it...
schtasks /Run /TN "Jobbot"
timeout /t 3 >nul

echo.
echo --- Result ---
echo [OK] Start request sent to Task Scheduler.
echo     Confirm startup in data\jobbot.log or wait for the Telegram startup message.
echo.
pause
