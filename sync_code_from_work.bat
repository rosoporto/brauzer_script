@echo off
chcp 65001 > nul
rem Хотфикс кода, сделанный прямо на рабочей копии (G: или другая буква),
rem -> материнская (E:): код слиянием, без удалений, новее на E: не трогаем.
rem После этого на материнской: git diff -> коммит -> sync_to_work.bat обратно на G:.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_work.ps1" -Direction FromWork -CodeMerge %*
set "RC=%ERRORLEVEL%"
pause
exit /b %RC%
