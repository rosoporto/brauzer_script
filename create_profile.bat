@echo off
setlocal EnableExtensions
chcp 65001 > nul
cd /d "%~dp0" || exit /b 1

rem Мастер создания профиля. Аргументы передаются в engine\create_profile.py,
rem например:  create_profile.bat --name acc_02 --proxy "http://1.2.3.4:8000:user:pass"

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

"python\python.exe" "engine\create_profile.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo Завершено с кодом %RC%.
    echo %cmdcmdline% | find /i "%~nx0" >nul && pause
)
exit /b %RC%
