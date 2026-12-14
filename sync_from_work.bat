@echo off
chcp 65001 > nul
rem Рабочая (G: или другая буква) -> материнская (E:): ТОЛЬКО профили/аккаунты и бэкапы, слиянием.
rem Код НЕ перезаписывается. Хотфикс кода на рабочей забирается другим батником:
rem   sync_code_from_work.bat
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_work.ps1" -Direction FromWork %*
set "RC=%ERRORLEVEL%"
pause
exit /b %RC%
