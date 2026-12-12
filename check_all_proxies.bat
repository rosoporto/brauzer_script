@echo off
setlocal EnableExtensions
chcp 65001 > nul
cd /d "%~dp0" || exit /b 1

rem Проверка прокси всех профилей из profiles\ (без вывода паролей).
rem Аргументы пробрасываются: например, check_all_proxies.bat --timeout 5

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

"python\python.exe" "engine\proxy_checker.py" --all %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" echo.
if not "%RC%"=="0" echo Есть недоступные профили — см. таблицу выше.
echo %cmdcmdline% | find /i "%~nx0" >nul && pause
exit /b %RC%
