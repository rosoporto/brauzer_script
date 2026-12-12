#Requires -Version 5.1
<#
.SYNOPSIS
    Синхронизация локальной копии проекта (E:) и рабочей копии на G:.

.DESCRIPTION
    Две копии одного портативного проекта:
      Локальная  : E:\AutoClaw2_projects\brauzer_script   (здесь живёт Git)
      Рабочая    : G:\brauzer_script                     (готовая к работе копия)

    -Direction ToWork   : локальная -> рабочая (mirror)
    -Direction FromWork : рабочая -> локальная (mirror)

    Синхронизация — зеркальная (robocopy /MIR): файлы, удалённые в источнике,
    удаляются и в приёмнике. Перед запуском закройте браузер Camoufox в обеих
    копиях, иначе занятые файлы профиля могут не скопироваться.

    Никогда не синхронизируются: .git (у каждой копии своя история; каноническая —
    в локальной), .zwork, __pycache__, *.pyc/*.pyo.

    -CodeOnly : синхронизирует только код/документацию/батники (без profiles/,
                python/, camoufox_bin/, wheelhouse/, backups/, logs/) — быстрый
                режим после правок кода.
    -DryRun   : только показать план robocopy /L, ничего не менять.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction ToWork
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction FromWork -CodeOnly
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction ToWork -DryRun

.NOTES
    Git: коммиты делать в ЛОКАЛЬНОЙ копии. В рабочей .git — снимок на момент
    первичной копии; код после коммита расходится по файлам через этот скрипт,
    а история не зеркалится (см. docs/WORK-COPY-AND-GIT.md).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('ToWork', 'FromWork')]
    [string]$Direction,

    [switch]$CodeOnly,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

$LocalPath = 'E:\AutoClaw2_projects\brauzer_script'
$WorkPath  = 'G:\brauzer_script'

if ($Direction -eq 'ToWork') {
    $Source = $LocalPath
    $Dest   = $WorkPath
    $Label  = 'локальная -> рабочая (G:)'
} else {
    $Source = $WorkPath
    $Dest   = $LocalPath
    $Label  = 'рабочая (G:) -> локальная'
}

if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
    throw "Источник не найден: $Source"
}
if (-not (Test-Path -LiteralPath $Dest -PathType Container)) {
    throw "Приёмник не найден: $Dest`nСначала создайте рабочую копию (см. docs/WORK-COPY-AND-GIT.md)."
}

# Защита от запуска не из той папки / случайного зеркалирования чужого диска
$ThisCopy = (Resolve-Path -LiteralPath $PSScriptRoot).Path
if ($ThisCopy -notin @($LocalPath, $WorkPath)) {
    Write-Warning "Скрипт запущен из неожиданной папки: $ThisCopy"
    Write-Warning "Синхронизация всё равно идёт по фиксированным путям ниже; проверьте направление."
}

Write-Host "Синхронизация: $Label" -ForegroundColor Cyan
Write-Host "  Источник : $Source"
Write-Host "  Приёмник : $Dest"
Write-Host "  Режим    : $(if ($CodeOnly) { 'только код (CodeOnly)' } elseif ($DryRun) { 'полная, dry-run' } else { 'полная' })"
Write-Host "  Внимание: зеркало /MIR — лишнее в приёмнике будет удалено." -ForegroundColor Yellow
Write-Host ""

$ExcludeDirs = @('.git', '.zwork', '__pycache__')
if ($CodeOnly) {
    $ExcludeDirs += @('profiles', 'python', 'camoufox_bin', 'wheelhouse', 'backups', 'logs')
}

$RoboArgs = @(
    $Source
    $Dest
    '/MIR'
    '/R:2'
    '/W:3'
    '/NP'
    '/XD'
) + $ExcludeDirs + @(
    '/XF'
    '*.pyc'
    '*.pyo'
)

if ($DryRun) {
    $RoboArgs += '/L'
    Write-Host "(dry-run: изменения не вносятся)`n" -ForegroundColor DarkGray
}

& robocopy @RoboArgs
$Code = $LASTEXITCODE

# robocopy: 0-7 — успех (есть различия/скопировано), 8+ — ошибка
if ($Code -lt 8) {
    Write-Host ""
    Write-Host "Синхронизация завершена (robocopy exit $Code)." -ForegroundColor Green
    exit 0
} else {
    Write-Host ""
    Write-Host "ОШИБКА синхронизации (robocopy exit $Code). Частая причина — браузер открыт в одной из копий." -ForegroundColor Red
    exit $Code
}
