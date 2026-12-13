@echo off
chcp 65001 > nul
cd /d "%~dp0" || exit /b 1
rem Сверка uv.lock/export с requirements.txt (см. engine\check_uv_lock.ps1).
rem Запускать после любой правки pyproject.toml / requirements.txt.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0engine\check_uv_lock.ps1" %*
pause
