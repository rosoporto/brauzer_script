@echo off
chcp 65001 > nul
rem Локальная копия (E:) -> рабочая копия на G:
rem Полное зеркало. Только код: sync_work.ps1 -Direction ToWork -CodeOnly
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_work.ps1" -Direction ToWork
pause
