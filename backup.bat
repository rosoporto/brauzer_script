@echo off
setlocal EnableExtensions
chcp 65001 > nul
cd /d "%~dp0" || exit /b 1

rem Резервная копия критичных данных профилей в backups\backup_ГГГГ-ММ-ДД_ЧЧ-ММ.zip
rem В архив попадают proxy.json, config.json, todo.md, cookies.sqlite,
rem logins.json, key4.db, prefs.js и storage\default\ — без кэша браузера.
rem Аргумент: имя профиля, чтобы бэкапить только его: backup.bat acc_01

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

"python\python.exe" "engine\backup.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" echo.
echo %cmdcmdline% | find /i "%~nx0" >nul && pause
exit /b %RC%
