# Ensures tools\uv.exe exists in the project.
# Downloads a PINNED uv release (version + zip SHA256 below) only when missing.
# Hash mismatch or network failure -> exit 1, caller (setup_portable.bat)
# falls back to pip. Existing tools\uv.exe is trusted as-is (vendored copy).
#
# Pinned: uv 0.13.15, uv-x86_64-pc-windows-msvc.zip
# SHA256 below matches the official release .sha256 sidecar.
# Update procedure: bump $UvVersion + $UvZipSha256 together, re-verify with
# `uv lock --check` and a full setup_portable.bat --upgrade run.

param(
    [string]$ToolsDir,
    [string]$UvVersion = '0.13.15',
    [string]$UvZipSha256 = 'acd56d3aa1f34368c52f7f5d3230abdf3e17f43247c396c0096821f5219b5c6c'
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if (-not $ToolsDir) { $ToolsDir = Join-Path $root 'tools' }
$uvExe = Join-Path $ToolsDir 'uv.exe'

if (Test-Path $uvExe) {
    $v = & $uvExe --version 2>&1
    Write-Host "  tools\uv.exe already present: $v"
    exit 0
}

$asset = "uv-x86_64-pc-windows-msvc.zip"
$url = "https://github.com/astral-sh/uv/releases/download/$UvVersion/$asset"
$tmpZip = Join-Path $env:TEMP "uv-$UvVersion-x86_64-pc-windows-msvc.zip"
$tmpDir = Join-Path $env:TEMP ("uv_extract_" + [guid]::NewGuid().ToString('N'))

try {
    Write-Host " Downloading pinned uv $UvVersion..."
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $tmpZip -TimeoutSec 600
    $hash = (Get-FileHash $tmpZip -Algorithm SHA256).Hash.ToLower()
    if ($hash -ne $UvZipSha256.ToLower()) {
        Write-Host "  SHA256 mismatch for $asset`n  expected: $($UvZipSha256.ToLower())`n  actual:   $hash"
        exit 1
    }
    Write-Host "  SHA256 OK, unpacking uv.exe -> $ToolsDir"
    New-Item -ItemType Directory -Force -Path $tmpDir, $ToolsDir | Out-Null
    Expand-Archive -Path $tmpZip -DestinationPath $tmpDir -Force
    $found = Get-ChildItem $tmpDir -Recurse -Filter 'uv.exe' | Select-Object -First 1
    if (-not $found) { throw "uv.exe not found inside $asset" }
    Copy-Item $found.FullName $uvExe -Force
    Write-Host "  Installed: $(& $uvExe --version 2>&1)"
    exit 0
} catch {
    Write-Host "  uv download failed: $($_.Exception.Message)"
    exit 1
} finally {
    Remove-Item $tmpZip -Force -ErrorAction SilentlyContinue
    Remove-Item $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
}
