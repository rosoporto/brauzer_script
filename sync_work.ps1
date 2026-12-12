#Requires -Version 5.1
<#
.SYNOPSIS
    Синхронизация материнской копии (E:, разработка) и рабочей копии (G:, аккаунты).

.DESCRIPTION
    Термины: батники sync_to_work.bat / sync_from_work.bat — это кнопки-обёртки.
    Ядро синхронизации — этот скрипт (sync_work.ps1): он вызывает robocopy.
    Обмениваются не «ядро» и не код как таковой, а ФАЙЛЫ, каждый в свою сторону
    и по своему назначению:

      Материнская E:\AutoClaw2_projects\brauzer_script
        — разработка: здесь правят код и баги, здесь живёт Git.
      Рабочая G:\brauzer_script
        — эксплуатация: здесь запускают браузер, здесь «растут» аккаунты
          (папка profiles\ с сессиями и прокси).

    Режимы по умолчанию (без лишних флагов):

    -Direction ToWork   : материнская -> рабочая, ТОЛЬКО КОД
                          (engine/, docs/, *.bat, *.ps1, README, requirements...).
                          Профили, python/, camoufox_bin/, wheelhouse/, backups/,
                          logs/ на G: НЕ трогаются — новые аккаунты на рабочей
                          копии не могут быть снесены отправкой фикса с материнской.
                          Удаления файлов кода на материнской зеркалятся на G:.

    -Direction FromWork : рабочая -> материнская, ТОЛЬКО ПРОФИЛИ И БЭКАПЫ
                          (profiles\, backups\), СЛИЯНИЕМ без удалений:
                          новые аккаунты с G: дописываются на E:, изменённые
                          файлы обновляются, но ничего на E: не удаляется и
                          код на материнской не перезаписывается.

    Явные аварийные/легаси режимы:

    -Full               : полное зеркало /MIR в выбранном направлении.
                          ОПАСНО: лишнее в приёмнике удаляется (включая новые
                          профили). Только для первичной выкладки на пустую копию.
    -CodeOnly           : для FromWork — зеркало только кода G: -> E:
                          (перезапишет код материнской рабочей версией).
                          Для ToWork это и есть режим по умолчанию.

    Никогда не синхронизируются: .git (каноническая история — на материнской),
    .zwork, __pycache__, *.pyc/*.pyo.

    -DryRun             : только план robocopy /L, ничего не менять.

    Перед FromWork (слияние профилей) закройте браузер в рабочей копии,
    иначе занятые файлы сессии могут не скопироваться.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction ToWork
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction FromWork
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction ToWork -DryRun
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction ToWork -Full

.NOTES
    Git: коммиты делать на материнской копии. В рабочей .git — снимок на момент
    первичной копии; код после коммита отправляется через ToWork, а история
    не зеркалится (см. docs/WORK-COPY-AND-GIT.md).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('ToWork', 'FromWork')]
    [string]$Direction,

    [switch]$CodeOnly,
    [switch]$Full,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

$LocalPath = 'E:\AutoClaw2_projects\brauzer_script'
$WorkPath  = 'G:\brauzer_script'

if ($Direction -eq 'ToWork') {
    $Source = $LocalPath
    $Dest   = $WorkPath
} else {
    $Source = $WorkPath
    $Dest   = $LocalPath
}

if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
    throw "Источник не найден: $Source"
}
if (-not (Test-Path -LiteralPath $Dest -PathType Container)) {
    throw "Приёмник не найден: $Dest`nСначала создайте рабочую копию (см. docs/WORK-COPY-AND-GIT.md)."
}

$ThisCopy = (Resolve-Path -LiteralPath $PSScriptRoot).Path
if ($ThisCopy -notin @($LocalPath, $WorkPath)) {
    Write-Warning "Скрипт запущен из неожиданной папки: $ThisCopy"
    Write-Warning "Синхронизация всё равно идёт по фиксированным путям ниже; проверьте направление."
}

# --- Выбор режима ---
$ModeLabel = ''
$MergePairs = @()   # пары (подпапка) для слияния без удалений
if ($Full) {
    $ModeLabel = 'полное зеркало /MIR (ОПАСНО: лишнее в приёмнике удаляется)'
    $MirrorCodeDirs = @()  # пусто = зеркалится всё, кроме исключений
    $UseMirror = $true
    $ExcludeDirs = @('.git', '.zwork', '__pycache__')
} elseif ($Direction -eq 'ToWork') {
    $ModeLabel = 'материнская -> рабочая, только код (профили на G: не трогаем)'
    $UseMirror = $true
    $ExcludeDirs = @('.git', '.zwork', '__pycache__', 'profiles', 'python', 'camoufox_bin', 'wheelhouse', 'backups', 'logs')
} elseif ($CodeOnly) {
    $ModeLabel = 'рабочая -> материнская, только код (перезапишет код на E!)'
    $UseMirror = $true
    $ExcludeDirs = @('.git', '.zwork', '__pycache__', 'profiles', 'python', 'camoufox_bin', 'wheelhouse', 'backups', 'logs')
} else {
    $ModeLabel = 'рабочая -> материнская, только профили и бэкапы, слияние без удалений'
    $UseMirror = $false
    $MergePairs = @('profiles', 'backups')
}

Write-Host "Синхронизация ($Direction): $ModeLabel" -ForegroundColor Cyan
Write-Host "  Источник : $Source"
Write-Host "  Приёмник : $Dest"
if ($DryRun) {
    Write-Host "  (dry-run: изменения не вносятся)" -ForegroundColor DarkGray
}
if ($Direction -eq 'FromWork' -and -not $UseMirror) {
    Write-Host "  Внимание: перед слиянием профилей закройте браузер на G:." -ForegroundColor Yellow
}
Write-Host ""

$WorstCode = 0

function Invoke-Robo {
    param([string[]]$RoboArgs)
    & robocopy @RoboArgs
    $script:WorstCode = [Math]::Max($script:WorstCode, $LASTEXITCODE)
}

if ($UseMirror) {
    $RoboArgs = @($Source, $Dest, '/MIR', '/R:2', '/W:3', '/NP', '/XD') + $ExcludeDirs + @('/XF', '*.pyc', '*.pyo')
    if ($DryRun) { $RoboArgs += '/L' }
    Invoke-Robo -RoboArgs $RoboArgs
} else {
    foreach ($Sub in $MergePairs) {
        $SrcSub = Join-Path $Source $Sub
        $DstSub = Join-Path $Dest $Sub
        if (-not (Test-Path -LiteralPath $SrcSub -PathType Container)) {
            Write-Host "Пропуск (нет на источнике): $SrcSub" -ForegroundColor DarkGray
            continue
        }
        if (-not (Test-Path -LiteralPath $DstSub -PathType Container)) {
            New-Item -ItemType Directory -Path $DstSub -Force | Out-Null
        }
        Write-Host "Слияние: $SrcSub -> $DstSub" -ForegroundColor Cyan
        # /E без /MIR: копируем новые и изменённые, ничего не удаляем
        $RoboArgs = @($SrcSub, $DstSub, '/E', '/R:2', '/W:3', '/NP', '/XF', '*.pyc', '*.pyo')
        if ($DryRun) { $RoboArgs += '/L' }
        Invoke-Robo -RoboArgs $RoboArgs
    }
}

# robocopy: 0-7 — успех (есть различия/скопировано), 8+ — ошибка
if ($WorstCode -lt 8) {
    Write-Host ""
    Write-Host "Синхронизация завершена (robocopy exit $WorstCode)." -ForegroundColor Green
    exit 0
} else {
    Write-Host ""
    Write-Host "ОШИБКА синхронизации (robocopy exit $WorstCode). Частая причина — браузер открыт в одной из копий." -ForegroundColor Red
    exit $WorstCode
}
