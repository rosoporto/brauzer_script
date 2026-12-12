@echo off
chcp 65001 > nul
rem Материнская (E:) -> рабочая (G:): ТОЛЬКО код, документация, батники.
rem Исправили баг на материнской / закоммитили - нажали этот батник.
rem Профили и аккаунты на G: этот режим НЕ трогает и не удаляет.
rem Ядро синхронизации: sync_work.ps1 -Direction ToWork
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_work.ps1" -Direction ToWork
pause
