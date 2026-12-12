@echo off
setlocal EnableExtensions
chcp 65001 > nul
cd /d "%~dp0" || exit /b 1

rem Сводная таблица: прокси, наличие сессии и прогресс чек-листа todo.md
rem по каждому профилю из profiles\.

set "PYTHONPATH="
set "PYTHONHOME="
set "PYTHONUSERBASE="
set "PIP_USER="
set "PYTHONUTF8=1"

if not exist "python\python.exe" (
    echo [ОШИБКА] Нет python\python.exe — сначала запустите setup_portable.bat
    echo %cmdcmdline% | find /i "%~nx0" >nul && pause
    exit /b 1
)

"python\python.exe" "engine\status.py" %*
echo %cmdcmdline% | find /i "%~nx0" >nul && pause
exit /b %ERRORLEVEL%
