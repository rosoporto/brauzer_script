@echo off
setlocal EnableExtensions
chcp 65001 > nul
cd /d "%~dp0" || exit /b 1

rem ===========================================================================
rem  setup_portable.bat — установка и восстановление portable-окружения.
rem  Идемпотентен: повторный запуск ничего не ломает и не трогает profiles\.
rem    setup_portable.bat            — поставить / докачать недостающее
rem    setup_portable.bat --upgrade  — принудительно переустановить пакеты
rem ===========================================================================

set "UPGRADE=0"
if /I "%~1"=="--upgrade" set "UPGRADE=1"

rem Чужое окружение (PIP_USER, PYTHONUSERBASE, PYTHONPATH) уводит пакеты
rem из папки проекта — для portable-режима это недопустимо.
set "PYTHONPATH="
set "PYTHONHOME="
set "PYTHONUSERBASE="
set "PIP_USER="
set "PIP_TARGET="
set "PIP_PREFIX="
set "VIRTUAL_ENV="
set "UV_PYTHON="
set "UV_PROJECT_ENVIRONMENT="
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

echo ============================================================
echo  Portable-окружение Camoufox
echo  Папка проекта: %CD%
echo ============================================================
echo.

rem --------------------------------------------------------------- 1. Python
echo [1/4] Portable Python
if exist "python\python.exe" (
    for /f "delims=" %%v in ('python\python.exe --version 2^>^&1') do echo        %%v уже на месте
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "engine\setup_python.ps1"
    if errorlevel 1 goto :fail
)
python\python.exe -m pip --version >nul 2>&1
if errorlevel 1 (
    echo        pip отсутствует — доустанавливаю
    powershell -NoProfile -ExecutionPolicy Bypass -File "engine\setup_python.ps1"
    if errorlevel 1 goto :fail
)

rem -------------------------------------------------------------- 2. Пакеты
echo [2/4] Python-пакеты
python\python.exe -c "import camoufox, playwright, maxminddb" >nul 2>&1
if not errorlevel 1 if "%UPGRADE%"=="0" (
    echo        пакеты уже установлены ^(--upgrade — переустановить^)
    goto :packages_ok
)

rem Пакетами управляет uv (pyproject.toml + uv.lock — источник версий,
rem requirements.txt — экспорт для portable-установщика). Если uv есть
rem (tools\uv.exe в проекте или uv в PATH) — ставим через него в
rem python\Lib\site-packages офлайн из wheelhouse; нет uv / не вышло — pip.
rem uv может отсутствовать (чистый git-клон): докачать закреплённую версию с проверкой sha256 (engine\ensure_uv.ps1); офлайн - тихий пропуск в pip-fallback ниже.
if not exist "tools\uv.exe" powershell -NoProfile -ExecutionPolicy Bypass -File "engine\ensure_uv.ps1"
set "UV_FORCE="
if "%UPGRADE%"=="1" set "UV_FORCE=--reinstall"
set "PIP_FORCE="
if "%UPGRADE%"=="1" set "PIP_FORCE=--force-reinstall"
set "UV_EXE="
if exist "tools\uv.exe" set "UV_EXE=tools\uv.exe"
if not defined UV_EXE (
    where uv >nul 2>&1 && set "UV_EXE=uv"
)
if defined UV_EXE (
    echo        ставлю зависимости через uv ^(%UV_EXE%^)
    if exist "wheelhouse\*.whl" (
        "%UV_EXE%" pip install --python python\python.exe --no-python-downloads --no-index --find-links wheelhouse %UV_FORCE% -r requirements.txt
    ) else (
        "%UV_EXE%" pip install --python python\python.exe --no-python-downloads %UV_FORCE% -r requirements.txt
    )
    if not errorlevel 1 goto :packages_ok
    echo        [!] uv не справился — пробую pip
)
set "PIP_ARGS=--no-warn-script-location --disable-pip-version-check"
if exist "wheelhouse\*.whl" set "PIP_ARGS=%PIP_ARGS% --no-index --find-links wheelhouse"
echo        ставлю зависимости из requirements.txt через pip
python\python.exe -m pip install %PIP_ARGS% %PIP_FORCE% -r requirements.txt
if errorlevel 1 (
    echo        [!] Не удалось установить пакеты.
    echo            Нужен интернет или папка wheelhouse\ с .whl-файлами.
    goto :fail
)
:packages_ok
echo        проверяю установленное окружение (версии == requirements.txt)...
python\python.exe engine\check_env.py
if errorlevel 1 (
    echo        [!] Установленное окружение не соответствует requirements.txt.
    goto :fail
)

rem ------------------------------------------------------------ 3. Браузер
echo [3/4] Браузер Camoufox (camoufox_bin)
set "HAVE_BROWSER=0"
for /d %%r in ("camoufox_bin\browsers\*") do for /d %%v in ("%%r\*") do if exist "%%v\camoufox.exe" set "HAVE_BROWSER=1"
if "%HAVE_BROWSER%"=="1" (
    echo        браузер уже в папке проекта
) else (
    echo        браузера нет — скачиваю в camoufox_bin\
    python\python.exe "engine\portable.py" fetch
    if errorlevel 1 goto :fail
)

rem -------------------------------------------------------------- 4. GeoIP
echo [4/4] База GeoIP (camoufox_bin\geoip)
if exist "camoufox_bin\geoip\mmdb\*combined.mmdb" (
    echo        база уже в папке проекта
) else (
    echo        базы нет — скачиваю
    python\python.exe "engine\portable.py" fetch-geoip
    if errorlevel 1 (
        echo        [!] GeoIP не скачался: запуск возможен, но без подстройки локали по IP
    )
)

rem ------------------------------------------------------------- Каталоги
if not exist "logs" mkdir "logs"
if not exist "profiles" mkdir "profiles"

echo.
echo Проверка путей portable-режима:
python\python.exe "engine\portable.py" path
if errorlevel 1 goto :fail
echo.
echo ============================================================
echo  Готово. Папка profiles\ не изменялась.
echo  Новый профиль: create_profile.bat
echo  Запуск профиля: profiles\<имя>\start.bat
echo ============================================================
if /I "%~1"=="--no-pause" exit /b 0
echo %cmdcmdline% | find /i "%~nx0" >nul && pause
exit /b 0

:fail
echo.
echo ============================================================
echo  Установка не завершена — см. сообщения выше.
echo ============================================================
echo %cmdcmdline% | find /i "%~nx0" >nul && pause
exit /b 1
