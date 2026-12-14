#Requires -Version 5.1
<#
.SYNOPSIS
    Синхронизация материнской копии (E:, разработка) и рабочей копии (G: или другая буква, эксплуатация).

.DESCRIPTION
    Термины: батники sync_*.bat — кнопки-обёртки. Ядро синхронизации — этот
    скрипт (sync_work.ps1, вызывает robocopy). Обмениваются ФАЙЛАМИ две копии,
    каждая в свою сторону и только своим назначением:

      Материнская (разработка, Git)  — по умолчанию E:\AutoClaw2_projects\brauzer_script
      Рабочая (эксплуатация, аккаунты растут в profiles\) — по умолчанию G:\brauzer_script

    БУКВА ДИСКА РАБОЧЕЙ МОЖЕТ МЕНЯТЬСЯ: рабочая копия ищется не только по
    жёсткому G:\, но и сканированием всех дисков (папка brauzer_script с
    engine\launcher.py), а также по месту запуска этого скрипта. Явный путь
    можно задать: -WorkPath X:\brauzer_script (батники пробрасывают %1).

    Режимы по умолчанию:

    -Direction ToWork    : материнская -> рабочая, ТОЛЬКО КОД.
                           Профили на G: не трогаются. ЗАЩИТА: если на рабочей
                           копии найдены файлы кода новее парных на материнской
                           (возможный хотфикс, сделанный прямо на G:), ToWork
                           останавливается и печатает список — сначала забери
                           хотфикс (FromWork -CodeMerge), либо осознанно
                           -Force. -DryRun защиту не блокирует, а предупреждает.

    -Direction FromWork  : рабочая -> материнская, ТОЛЬКО ПРОФИЛИ И БЭКАПЫ,
                           слиянием без удалений. КОД НЕ ПЕРЕЗАПИСЫВАЕТСЯ —
                           то есть хотфикс кода на G: этим режимом НЕ уезжает
                           на E:. Для него есть отдельный режим ниже.

    -Direction FromWork -CodeMerge :
                           рабочая -> материнская, КОД СЛИЯНИЕМ (хотфиксы):
                           копируются только файлы кода новее на рабочей (/XO —
                           файлы новее на материнской не перезаписываются),
                           ничего не удаляется. После этого на E: нужен
                           git diff / коммит, затем обычный ToWork обратно.

    Явные аварийные режимы:

    -Full                : полное зеркало /MIR в выбранном направлении.
                           ОПАСНО: лишнее в приёмнике удаляется (включая новые
                           профили). Только для первичной выкладки.
    -CodeOnly (FromWork) : зеркало только кода G: -> E: (перезапишет и удалит
                           лишнее на материнской). Для ToWork -CodeOnly не нужен:
                           там код и так режим по умолчанию.

    Никогда не синхронизируются: .git (история — на материнской), .zwork,
    __pycache__, *.pyc/*.pyo.  -DryRun — только план robocopy /L.

    Перед FromWork (слияние профилей) закройте браузер на рабочей копии.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction ToWork
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction FromWork -CodeMerge
    powershell -ExecutionPolicy Bypass -File .\sync_work.ps1 -Direction FromWork -WorkPath H:\brauzer_script

.NOTES
    Git: коммиты — на материнской копии. Хотфикс с рабочей: сначала
    -CodeMerge на E:, потом git diff и коммит там же.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('ToWork', 'FromWork')]
    [string]$Direction,

    [string]$WorkPath,
    [string]$LocalPath,
    [switch]$CodeOnly,
    [switch]$CodeMerge,
    [switch]$Full,
    [switch]$Force,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

$DefaultMother = 'E:\AutoClaw2_projects\brauzer_script'
$DefaultWork   = 'G:\brauzer_script'

function Test-ProjectRoot {
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    return (Test-Path -LiteralPath (Join-Path $Path 'engine\launcher.py')) -and
           (Test-Path -LiteralPath (Join-Path $Path 'sync_work.ps1'))
}

function Find-ProjectRoots {
    $Roots = @()
    foreach ($Drive in (Get-PSDrive -PSProvider FileSystem)) {
        $Candidate = Join-Path $Drive.Root 'brauzer_script'
        if (Test-ProjectRoot $Candidate) { $Roots += $Candidate }
    }
    foreach ($Known in @($DefaultMother, $DefaultWork, $PSScriptRoot)) {
        if ((Test-ProjectRoot $Known) -and ($Roots -notcontains $Known)) {
            $Roots += $Known
        }
    }
    return @($Roots | Sort-Object -Unique)
}

# --- Определение пары копий: материнская / рабочая (устойчиво к смене буквы) ---
$ThisRoot = $null
if (Test-ProjectRoot $PSScriptRoot) {
    $ThisRoot = (Resolve-Path -LiteralPath $PSScriptRoot).Path
}

$FoundRoots = Find-ProjectRoots

if ($LocalPath) {
    $MotherPath = $LocalPath
} elseif ($ThisRoot -and ($ThisRoot -match 'AutoClaw2_projects')) {
    $MotherPath = $ThisRoot
} elseif (Test-ProjectRoot $DefaultMother) {
    $MotherPath = $DefaultMother
} else {
    $MotherPath = ($FoundRoots | Where-Object { $_ -ne $ThisRoot } | Select-Object -First 1)
}

if ($WorkPath) {
    $WorkResolved = $WorkPath
} elseif ($ThisRoot -and $ThisRoot -ne $MotherPath) {
    $WorkResolved = $ThisRoot
} elseif (Test-ProjectRoot $DefaultWork) {
    $WorkResolved = $DefaultWork
} else {
    $WorkResolved = ($FoundRoots | Where-Object { $_ -ne $MotherPath } | Select-Object -First 1)
}

if (-not $MotherPath -or -not (Test-ProjectRoot $MotherPath)) {
    throw "Материнская копия не найдена (укажите -LocalPath). Найдено проектов: $($FoundRoots -join '; ')"
}
if (-not $WorkResolved -or -not (Test-ProjectRoot $WorkResolved)) {
    throw "Рабочая копия не найдена ни на G:, ни сканированием дисков (укажите -WorkPath X:\brauzer_script). Найдено проектов: $($FoundRoots -join '; ')"
}

if ($Direction -eq 'ToWork') {
    $Source = $MotherPath
    $Dest   = $WorkResolved
} else {
    $Source = $WorkResolved
    $Dest   = $MotherPath
}

# --- Защита от source == dest: зеркало каталога самого в себя запрещено ---
$SourceFull = [System.IO.Path]::GetFullPath($Source).TrimEnd('\')
$DestFull = [System.IO.Path]::GetFullPath($Dest).TrimEnd('\')
if ($SourceFull.Equals($DestFull, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Источник и приёмник синхронизации совпадают ($SourceFull): зеркальное копирование каталога самого в себя запрещено."
}

# --- Выбор режима ---
$UseMirror = $false
$MergePairs = @()
$ExcludeDirs = @('.git', '.zwork', '__pycache__', 'rewies')
$CodeExcludeDirs = @('.git', '.zwork', '__pycache__', 'rewies', 'profiles', 'python', 'camoufox_bin', 'wheelhouse', 'backups', 'logs')

if ($Full) {
    $ModeLabel = 'полное зеркало /MIR (ОПАСНО: лишнее в приёмнике удаляется)'
    $UseMirror = $true
} elseif ($Direction -eq 'ToWork') {
    $ModeLabel = 'материнская -> рабочая, только код (профили на G: не трогаем)'
    $UseMirror = $true
    $ExcludeDirs = $CodeExcludeDirs
} elseif ($CodeMerge) {
    $ModeLabel = 'рабочая -> материнская, КОД-СЛИЯНИЕ хотфиксов (без удалений, новее на E: не перезаписываем)'
    $UseMirror = $false
    $ExcludeDirs = $CodeExcludeDirs
} elseif ($CodeOnly) {
    $ModeLabel = 'рабочая -> материнская, только код, ЗЕРКАЛО (перезапишет код на E!)'
    $UseMirror = $true
    $ExcludeDirs = $CodeExcludeDirs
} else {
    $ModeLabel = 'рабочая -> материнская, только профили и бэкапы, слияние без удалений'
    $UseMirror = $false
    $MergePairs = @('profiles', 'backups')
}

Write-Host "Синхронизация ($Direction): $ModeLabel" -ForegroundColor Cyan
Write-Host "  Материнская : $MotherPath"
Write-Host "  Рабочая     : $WorkResolved"
Write-Host "  Источник    : $Source"
Write-Host "  Приёмник    : $Dest"
if ($DryRun) {
    Write-Host "  (dry-run: изменения не вносятся)" -ForegroundColor DarkGray
}
Write-Host ""

# --- Защита ToWork от затирания хотфиксов, сделанных прямо на рабочей копии ---
if ($Direction -eq 'ToWork' -and -not $Full) {
    $CodeExtensions = @('.py', '.ps1', '.bat', '.md', '.txt', '.toml', '.lock')
    $Hotfixes = @()
    $WorkCodeFiles = Get-ChildItem -LiteralPath $WorkResolved -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object {
            $_.FullName -notmatch '\\(profiles|python|camoufox_bin|wheelhouse|backups|logs|rewies|\.git|\.zwork|__pycache__)\\' -and
            ($CodeExtensions -contains $_.Extension.ToLower() -or $_.Name -in @('.gitignore', '.gitattributes', '.python-version'))
        }
    foreach ($WorkFile in $WorkCodeFiles) {
        $Relative = $WorkFile.FullName.Substring($WorkResolved.Length).TrimStart('\')
        $MotherFile = Join-Path $MotherPath $Relative
        if (-not (Test-Path -LiteralPath $MotherFile)) { $Hotfixes += "$Relative (только на рабочей копии)"; continue }
        $MotherItem = Get-Item -LiteralPath $MotherFile
        if ($WorkFile.LastWriteTime -gt $MotherItem.LastWriteTime.AddSeconds(2)) {
            if ((Get-FileHash -LiteralPath $WorkFile.FullName).Hash -ne (Get-FileHash -LiteralPath $MotherFile).Hash) {
                $Hotfixes += $Relative
            }
        }
    }
    if ($Hotfixes.Count -gt 0) {
        Write-Host "ВНИМАНИЕ: на рабочей копии есть код, отсутствующий на материнской или новее парных файлов (возможный хотфикс):" -ForegroundColor Yellow
        $Hotfixes | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
        if ($DryRun) {
            Write-Host "Dry-run: блокировки нет, но перед настоящим ToWork забери хотфикс: -Direction FromWork -CodeMerge`n" -ForegroundColor DarkYellow
        } elseif (-not $Force) {
            Write-Host "`nToWork остановлен, чтобы не затёрть хотфикс. Дальше: sync_code_from_work.bat (FromWork -CodeMerge)," -ForegroundColor Red
            Write-Host "потом git diff/коммит на материнской, потом ToWork. Либо осознанно: -Direction ToWork -Force" -ForegroundColor Red
            exit 2
        } else {
            Write-Host "(-Force: продолжаю, хотфиксы на рабочей будут перезаписаны материнской версией)`n" -ForegroundColor Yellow
        }
    }
}

# --- Защита профилей от sync при запущенном браузере (P0-02, частично) ---
# Режимы с профилями: слияние FromWork (profiles+backups) и -Full (зеркало всего).
# Полная транзакционная sync с журналом версий здесь НЕ реализуется; обязательный
# минимум — не копировать профиль, пока он открыт в любой из копий (иначе robocopy
# может собрать несогласованный набор файлов сессии). Проба: (1) OS-блокировка нашего
# profile.session.lock (msvcrt byte-lock из launcher, проба через .NET FileStream.Lock
# на байт 0), (2) процесс camoufox.exe, в командной строке которого есть путь профиля.
$ProfilesTouched = ($MergePairs -contains 'profiles') -or $Full
if ($ProfilesTouched) {
    function Test-ProfileLocked([string]$ProfileDir) {
        $lockPath = Join-Path $ProfileDir 'profile.session.lock'
        if (-not (Test-Path -LiteralPath $lockPath)) { return $false }
        $fs = $null
        try {
            $fs = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::ReadWrite)
            if ($fs.Length -gt 0) {
                try { $fs.Lock(0, 1); $fs.Unlock(0, 1) } catch { return $true }
            }
        } catch {
            # Открыть не смогли (шаринг/права) — не считаем занятым по этой пробе,
            # вторая проба по процессу ниже всё равно сработает для живого браузера.
        } finally {
            if ($null -ne $fs) { $fs.Dispose() }
        }
        return $false
    }
    $CamoufoxCmdLines = @()
    try {
        $CamoufoxCmdLines = @(Get-CimInstance Win32_Process -Filter "Name='camoufox.exe'" -ErrorAction SilentlyContinue | ForEach-Object { $_.CommandLine })
    } catch { }
    function Test-ProfileRunningProcess([string]$ProfileDir) {
        $needle = $ProfileDir.TrimEnd('\').ToLower().Replace('/', '\')
        foreach ($cl in $CamoufoxCmdLines) {
            if ($cl -and $cl.ToLower().Replace('/', '\').Contains($needle)) { return $true }
        }
        return $false
    }
    $LockedProfiles = @()
    foreach ($rootPath in @($Source, $Dest)) {
        $profilesDir = Join-Path $rootPath 'profiles'
        if (Test-Path -LiteralPath $profilesDir) {
            foreach ($prof in Get-ChildItem -LiteralPath $profilesDir -Directory) {
                if ((Test-ProfileLocked $prof.FullName) -or (Test-ProfileRunningProcess $prof.FullName)) {
                    $LockedProfiles += $prof.FullName
                }
            }
        }
    }
    if ($LockedProfiles.Count -gt 0) {
        if ($DryRun) {
            Write-Host "ВНИМАНИЕ (dry-run): профили выглядят запущенными, настоящий sync был бы остановлен:" -ForegroundColor Yellow
            $LockedProfiles | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
            Write-Host "Закройте окна браузеров этих профилей перед синхронизацией.`n" -ForegroundColor Yellow
        } else {
            Write-Host "Синхронизация остановлена: следующие профили запущены (копирование открытой сессии может дать несогласованный набор файлов):" -ForegroundColor Red
            $LockedProfiles | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
            Write-Host "Закройте окна браузеров этих профилей в обеих копиях и повторите.`n" -ForegroundColor Red
            exit 2
        }
    }
}

$WorstCode = 0

function Invoke-Robo {
    param([string[]]$RoboArgs)
    & robocopy @RoboArgs
    $script:WorstCode = [Math]::Max($script:WorstCode, $LASTEXITCODE)
}

if ($UseMirror) {
    $RoboArgs = @($Source, $Dest, '/MIR', '/R:2', '/W:3', '/NP', '/XD') + $ExcludeDirs + @('/XF', '*.pyc', '*.pyo', '.env')
    if ($DryRun) { $RoboArgs += '/L' }
    Invoke-Robo -RoboArgs $RoboArgs
} elseif ($CodeMerge) {
    # Слияние кода без /MIR: /E копирует новое/изменённое, /XO не перезаписывает файлы новее на приёмнике
    $RoboArgs = @($Source, $Dest, '/E', '/XO', '/R:2', '/W:3', '/NP', '/XD') + $ExcludeDirs + @('/XF', '*.pyc', '*.pyo', '.env')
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
        if (-not $DryRun -and -not (Test-Path -LiteralPath $DstSub -PathType Container)) {
            New-Item -ItemType Directory -Path $DstSub -Force | Out-Null
        }
        Write-Host "Слияние: $SrcSub -> $DstSub" -ForegroundColor Cyan
        Write-Host "  Внимание: перед слиянием профилей закройте браузер на рабочей копии." -ForegroundColor Yellow
        $RoboArgs = @($SrcSub, $DstSub, '/E', '/R:2', '/W:3', '/NP', '/XF', '*.pyc', '*.pyo', '.env')
        if ($DryRun) { $RoboArgs += '/L' }
        Invoke-Robo -RoboArgs $RoboArgs
    }
}

if ($WorstCode -lt 8) {
    Write-Host ""
    Write-Host "Синхронизация завершена (robocopy exit $WorstCode)." -ForegroundColor Green
    exit 0
} else {
    Write-Host ""
    Write-Host "ОШИБКА синхронизации (robocopy exit $WorstCode). Частая причина — браузер открыт в одной из копий." -ForegroundColor Red
    exit $WorstCode
}
