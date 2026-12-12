@echo off
chcp 65001 > nul
rem Рабочая (G:) -> материнская (E:): ТОЛЬКО профили/аккаунты и бэкапы, слиянием.
rem На G: появились новые аккаунты - нажали этот батник (браузер предварительно закрыть!).
rem Код на E: НЕ перезаписывается, файлы на E: НЕ удаляются.
rem Ядро синхронизации: sync_work.ps1 -Direction FromWork
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_work.ps1" -Direction FromWork
pause
