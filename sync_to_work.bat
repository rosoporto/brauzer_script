@echo off
chcp 65001 > nul
rem Материнская (E:) -> рабочая (G: или другая буква): ТОЛЬКО код.
rem Необязательный аргумент - путь рабочей копии, если буква диска сменилась:
rem   sync_to_work.bat H:\brauzer_script
rem Если на рабочей найден хотфикс кода - батник остановится и подскажет.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_work.ps1" -Direction ToWork %*
set "RC=%ERRORLEVEL%"
pause
exit /b %RC%
