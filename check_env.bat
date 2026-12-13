@echo off
chcp 65001 > nul
rem Сверка ФАКТИЧЕСКИ установленного окружения с requirements.txt
rem (версии пакетов + Python 3.12.x + импорты). Дополняет check_uv.bat,
rem который сверяет только декларации pyproject.toml/uv.lock.
"%~dp0python\python.exe" "%~dp0engine\check_env.py" %*
if errorlevel 1 pause
