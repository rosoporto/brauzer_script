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

    -Full                : перенос профилей и ZIP целыми версиями.
                           Файлы приложения обновляются, прежние сохраняются в истории.
                           Используйте для первичной выкладки.
    -CodeOnly (FromWork) : зеркало только кода G: -> E: (перезапишет и удалит
                           лишнее на материнской). Для ToWork -CodeOnly не нужен:
                           там код и так режим по умолчанию.

    Никогда не синхронизируются: .git (история — на материнской), .zwork,
    __pycache__, *.pyc/*.pyo.
    -DryRun выводит план. Для данных создаётся только служебная блокировка.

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

function Only-Candidate([string[]]$Candidates) {
    if ($Candidates.Count -gt 1) { throw "Найдено несколько копий. Укажите -LocalPath и -WorkPath." }
    return $Candidates
}
$FoundRoots = if (-not ($LocalPath -and $WorkPath)) { Find-ProjectRoots }

if ($LocalPath) {
    $MotherPath = $LocalPath
} elseif ($ThisRoot -and ($ThisRoot -match 'AutoClaw2_projects')) {
    $MotherPath = $ThisRoot
} elseif (Test-ProjectRoot $DefaultMother) {
    $MotherPath = $DefaultMother
} else {
    $MotherPath = @(Only-Candidate @($FoundRoots | Where-Object { $_ -ne $ThisRoot }))[0]
}

if ($WorkPath) {
    $WorkResolved = $WorkPath
} elseif ($ThisRoot -and $ThisRoot -ne $MotherPath) {
    $WorkResolved = $ThisRoot
} elseif (Test-ProjectRoot $DefaultWork) {
    $WorkResolved = $DefaultWork
} else {
    $WorkResolved = @(Only-Candidate @($FoundRoots | Where-Object { $_ -ne $MotherPath }))[0]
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
foreach ($root in @($SourceFull, $DestFull)) {
    $item = Get-Item -LiteralPath $root -Force
    while ($null -ne $item) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Корень проходит через ссылку." }
        $item = $item.Parent
    }
}
if (($SourceFull + '\').StartsWith($DestFull + '\', [StringComparison]::OrdinalIgnoreCase) -or
    ($DestFull + '\').StartsWith($SourceFull + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw "Корни переноса совпадают или вложены."
}

# Проверка File ID также распознаёт SUBST и альтернативное представление корня.
$py = @($PSScriptRoot, $SourceFull, $DestFull | ForEach-Object {
    Join-Path $_ 'python\python.exe'
} | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1)
if ($py.Count) {
    $py = $py[0]
    & $py -B (Join-Path $PSScriptRoot 'engine\sync_data.py') $SourceFull $DestFull --check-roots
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    # A source-only checkout has no portable Python. Refuse aliased roots for its code mirror.
    $aliases = @(subst.exe | ForEach-Object { $_.Substring(0, 2) })
    foreach ($path in @($SourceFull, $DestFull)) {
        if ($path.StartsWith('\\') -or $aliases -contains $path.Substring(0, 2)) {
            throw "Для проверки сетевых путей и SUBST нужен portable Python."
        }
    }
}

# --- Выбор режима ---
$UseMirror = $false
$MergePairs = @()
$ExcludeDirs = @('.git', '.zwork', '.profile-build-*', '__pycache__', 'rewies')
$CodeExcludeDirs = @('.git', '.zwork', '.profile-build-*', '__pycache__', 'rewies', 'profiles', 'python', 'camoufox_bin', 'wheelhouse', 'backups', 'logs')

if ($Full) {
    $ModeLabel = 'перенос приложения и данных с сохранением предыдущих файлов'
    $UseMirror = $true
    $ExcludeDirs += @('profiles', 'backups')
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

# Перенос данных удерживает эксклюзивные блокировки обеих копий.
# Для внешнего запуска браузера дополнительно проверяются активные процессы.
$ProfilesTouched = ($MergePairs -contains 'profiles') -or $Full
if ($ProfilesTouched) {
    try {
        $cmdLines = @(Get-CimInstance Win32_Process -Filter "Name='camoufox.exe'" -ErrorAction Stop)
    } catch {
        Write-Host "Перенос остановлен: проверить процессы браузера через CIM не удалось."
        exit 2
    }
    foreach ($process in $cmdLines) {
        if (-not $process.CommandLine) { Write-Host "Невозможно определить профиль работающего браузера."; exit 2 }
        foreach ($root in @($SourceFull, $DestFull)) {
            $prefix = [IO.Path]::Combine($root, 'profiles') + '\'
            if ($process.CommandLine.Replace('/', '\').IndexOf($prefix, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
                Write-Host "Закройте браузер перед переносом данных."
                exit 2
            }
        }
    }
    if (-not $py) { throw "Для переноса данных требуется portable Python одной из копий." }
    $script = Join-Path $PSScriptRoot 'engine\sync_data.py'
    $options = @()
    if ($DryRun) { $options += '--dry-run' }
    if ($Full) { $options += '--full' }
    & $py -B $script $SourceFull $DestFull @options
    exit $LASTEXITCODE
}

# Выполнение копирования кода через журналируемую транзакцию.
if (-not $DryRun) {
    if (-not $py) { throw "Для безопасного обновления кода требуется portable Python." }
    $applicationMode = if ($UseMirror) { 'mirror' } else { 'merge' }
    & $py -B (Join-Path $PSScriptRoot 'engine\sync_data.py') $SourceFull $DestFull --application-mode $applicationMode
    exit $LASTEXITCODE
}

# Те же блокировки, что и в engine/transfer_lock.py. Не даём режимам
# копирования кода использовать частично обновлённую установку.
$leases = @()
try {
    foreach ($root in (@($SourceFull, $DestFull) | Sort-Object)) {
        $state = Join-Path $root '.zwork'
        $lock = Join-Path $state 'transfer.lock'
        foreach ($path in @($state, $lock)) {
            if ((Test-Path -LiteralPath $path) -and
                ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Недопустимая ссылка в каталоге блокировок."
            }
        }
        if (-not $DryRun) {
            [void][IO.Directory]::CreateDirectory($state)
            $leases += [IO.File]::Open($lock, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        }
        if (Test-Path -LiteralPath (Join-Path $state 'application.pending')) {
            Write-Host "Обновление прервано. Повторите -Full из прежнего источника в прежнем направлении."
            exit 2
        }
    }

    $WorstCode = 0

    function Invoke-Robo {
        param([string[]]$RoboArgs)
        & robocopy @RoboArgs
        $script:WorstCode = [Math]::Max($script:WorstCode, $LASTEXITCODE)
    }

    if ($UseMirror) {
        $RoboArgs = @($Source, $Dest, '/MIR', '/R:2', '/W:3', '/NP', '/XJ', '/XD') + $ExcludeDirs + @('/XF', '*.pyc', '*.pyo', '.env')
        if ($DryRun) { $RoboArgs += '/L' }
        Invoke-Robo -RoboArgs $RoboArgs
    } elseif ($CodeMerge) {
        # Слияние кода без /MIR: /E копирует новое/изменённое, /XO не перезаписывает файлы новее на приёмнике
        $RoboArgs = @($Source, $Dest, '/E', '/XO', '/R:2', '/W:3', '/NP', '/XJ', '/XD') + $ExcludeDirs + @('/XF', '*.pyc', '*.pyo', '.env')
        if ($DryRun) { $RoboArgs += '/L' }
        Invoke-Robo -RoboArgs $RoboArgs
    }
} catch [System.IO.IOException] {
    Write-Host "Копия занята или недоступна. $($_.Exception.Message)"
    exit 2
} finally {
    foreach ($lease in $leases) { $lease.Dispose() }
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
