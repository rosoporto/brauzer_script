# Разворачивает Windows Embeddable Python в <корень проекта>\python.
# Идемпотентен: если python\python.exe и pip на месте — ничего не скачивает.
# Частичное повреждение (python есть, pip нет) восстанавливается отдельно
# через get-pip.py — раньше ранний exit 0 делал эту ветку недостижимой.
# Вызывается из setup_portable.bat, но можно запустить и отдельно:
#   powershell -NoProfile -ExecutionPolicy Bypass -File engine\setup_python.ps1

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$pythonDir = Join-Path $root 'python'
$pythonExe = Join-Path $pythonDir 'python.exe'

# Зафиксированная версия: должна совпадать с теми, что проверялись в requirements.txt
$pyVersion = '3.12.10'
$pyZipUrl = "https://www.python.org/ftp/python/$pyVersion/python-$pyVersion-embed-amd64.zip"
$getPipUrl = 'https://bootstrap.pypa.io/get-pip.py'

# Окружение хоста может содержать PIP_USER/PYTHONUSERBASE и увести пакеты
# в чужой site-packages — для portable-режима это недопустимо.
foreach ($var in 'PYTHONPATH', 'PYTHONHOME', 'PYTHONUSERBASE', 'PIP_USER', 'PIP_TARGET', 'PIP_PREFIX') {
    Remove-Item "Env:$var" -ErrorAction SilentlyContinue
}

if (Test-Path $pythonExe) {
    $version = & $pythonExe --version 2>&1
    $oldEAP = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    & $pythonExe -m pip --version > $null 2>&1
    $pipExit = $LASTEXITCODE; $ErrorActionPreference = $oldEAP
    if ($pipExit -eq 0) {
        Write-Host "  python\ уже развёрнут: $version (pip на месте)"
        exit 0
    }
    Write-Host "  python\ уже развёрнут: $version, но pip отсутствует — доустанавливаю только pip"
} else {
    Write-Host "  Скачиваю Windows Embeddable Python $pyVersion..."
    $tmpZip = Join-Path $env:TEMP "python-$pyVersion-embed-amd64.zip"
    Invoke-WebRequest -UseBasicParsing -Uri $pyZipUrl -OutFile $tmpZip -TimeoutSec 600

    Write-Host "  Распаковываю в $pythonDir"
    New-Item -ItemType Directory -Force -Path $pythonDir | Out-Null
    Expand-Archive -Path $tmpZip -DestinationPath $pythonDir -Force
    Remove-Item $tmpZip -Force -ErrorAction SilentlyContinue

    # В embeddable-сборке site отключён через ._pth: включаем, иначе pip и пакеты не видны.
    $pth = Get-ChildItem $pythonDir -Filter 'python*._pth' | Select-Object -First 1
    if (-not $pth) { throw "Не найден файл python*._pth в $pythonDir" }
    @(
        'python312.zip'
        '.'
        'Lib\site-packages'
        'import site'
    ) | Set-Content -Path $pth.FullName -Encoding ascii
}

Write-Host "  Устанавливаю pip..."
$getPip = Join-Path $env:TEMP 'get-pip.py'
Invoke-WebRequest -UseBasicParsing -Uri $getPipUrl -OutFile $getPip -TimeoutSec 600
& $pythonExe $getPip --no-warn-script-location
if ($LASTEXITCODE -ne 0) { throw "get-pip.py завершился с кодом $LASTEXITCODE" }
Remove-Item $getPip -Force -ErrorAction SilentlyContinue

Write-Host "  Python развёрнут: $(& $pythonExe --version 2>&1), pip: $(& $pythonExe -m pip --version 2>&1)"
exit 0
