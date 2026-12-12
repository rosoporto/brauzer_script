@echo off
chcp 65001 > nul
rem Рабочая копия на G: -> локальная копия (E:)
rem Полное зеркало. Только код: sync_work.ps1 -Direction FromWork -CodeOnly
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_work.ps1" -Direction FromWork
pause
