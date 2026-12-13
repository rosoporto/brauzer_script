# Verifies that requirements.txt matches the frozen uv resolution.
# Two checks:
#   1. uv lock --check (pyproject.toml vs uv.lock, strict flags)
#   2. uv export --frozen vs requirements.txt (name==version sets;
#      export entries whose sys_platform marker excludes Windows are ignored)
# Exit: 0 = in sync, 1 = drift found, 2 = uv not found.
# Note: `uv lock` itself is generated ONLINE on the mother/dev machine only;
# this script never re-locks, it only checks against the committed lock.

param(
    [string]$RequirementsPath
)

$ErrorActionPreference = 'Continue'

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if (-not $RequirementsPath) { $RequirementsPath = Join-Path $root 'requirements.txt' }

$uvExe = Join-Path $root 'tools\uv.exe'
if (-not (Test-Path $uvExe)) {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { $uvExe = $cmd.Source } else {
        Write-Host "uv not found (tools\uv.exe missing, not in PATH) - run engine\ensure_uv.ps1 or install uv"
        exit 2
    }
}
Write-Host "uv: $(& $uvExe --version 2>$null)"

function Normalize-Name([string]$Name) {
    return (($Name.Trim().ToLower() -replace '_', '-') -replace '\.', '-')
}

function Parse-RequirementLines([string[]]$Lines, [bool]$FilterNonWindows) {
    $map = @{}
    foreach ($line in $Lines) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith('#')) { continue }
        $marker = ''
        if ($t.Contains(';')) {
            $parts = $t -split ';', 2
            $t = $parts[0].Trim()
            if ($parts.Count -gt 1) { $marker = $parts[1] }
        }
        if ($FilterNonWindows -and $marker) {
            if ($marker -match "sys_platform\s*==\s*'([^']+)'" -and $Matches[1] -notin @('win32', 'windows')) { continue }
            if ($marker -match "sys_platform\s*!=\s*'win32'") { continue }
        }
        $t = ($t -split '\s')[0]
        if ($t -match '^([A-Za-z0-9_.-]+)==([^\s]+)$') {
            $map[(Normalize-Name $matches[1])] = $matches[2]
        }
    }
    return $map
}

$Problems = @()

# --- 1. lock check ---
Write-Host "`n[1/2] uv lock --check"
$pythonExe = Join-Path $root 'python\python.exe'
$lockArgs = @('lock', '--check')
if (Test-Path $pythonExe) {
    $lockArgs += @('--python', $pythonExe, '--no-managed-python', '--no-python-downloads')
}
Push-Location $root
try {
    & $uvExe @lockArgs > $null 2>&1
    if ($LASTEXITCODE -ne 0) {
        $Problems += 'uv.lock is out of sync with pyproject.toml (run: tools\uv.exe lock --python python\python.exe --no-managed-python --no-python-downloads)'
    } else {
        Write-Host "  lock OK"
    }
} catch {
    $Problems += 'uv lock --check failed to run'
} finally {
    # Pop-Location below, after uv export: both checks share one project context
}

# --- 2. export vs requirements.txt ---
Write-Host "`n[2/2] uv export --frozen vs requirements.txt"
$exportLines = & $uvExe export --frozen --no-hashes --format requirements-txt --no-emit-project 2>$null
if ($LASTEXITCODE -ne 0 -or -not $exportLines) {
    $Problems += 'uv export failed'
    $exportMap = @{}
} else {
    $exportMap = Parse-RequirementLines -Lines $exportLines -FilterNonWindows $true
}
Pop-Location
$reqMap = Parse-RequirementLines -Lines (Get-Content $RequirementsPath) -FilterNonWindows $false

foreach ($name in ($reqMap.Keys | Sort-Object)) {
    if (-not $exportMap.ContainsKey($name)) {
        $Problems += "in requirements.txt but not in uv export: $name==$($reqMap[$name])"
    } elseif ($exportMap[$name] -ne $reqMap[$name]) {
        $Problems += "version drift: $name requirements=$($reqMap[$name]) export=$($exportMap[$name])"
    }
}
foreach ($name in ($exportMap.Keys | Sort-Object)) {
    if (-not $reqMap.ContainsKey($name)) {
        $Problems += "in uv export but not in requirements.txt: $name==$($exportMap[$name])"
    }
}

Write-Host ""
if ($Problems.Count -gt 0) {
    Write-Host "MISMATCH ($($Problems.Count)):" -ForegroundColor Red
    $Problems | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    Write-Host "`nFix: edit pyproject.toml, then on mother (online): tools\uv.exe lock --python python\python.exe --no-managed-python --no-python-downloads; then tools\uv.exe export --frozen --no-hashes --format requirements-txt --no-emit-project > requirements.txt (keep header comments), re-run check_uv.bat"
    exit 1
}

Write-Host "OK: uv.lock and requirements.txt in sync ($($reqMap.Count) packages)" -ForegroundColor Green
exit 0
