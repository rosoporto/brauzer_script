$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$root=Join-Path $env:TEMP ("pinterest-acceptance-" + [Guid]::NewGuid().ToString("N"))
$mother=Join-Path $root "mother"
$work=Join-Path $root "work"
foreach ($copy in @($mother,$work)) {
    [void](New-Item -Path (Join-Path $copy "engine") -ItemType Directory -Force)
    Set-Content (Join-Path $copy "engine\launcher.py") "# fixture"
    Set-Content (Join-Path $copy "sync_work.ps1") "# fixture"
}
[void](New-Item -Path (Join-Path $work "profiles\acc") -ItemType Directory -Force)
Set-Content (Join-Path $work "profiles\acc\marker") "generation1"
function Run-Transfer([string]$Direction,[string[]]$Options=@(),[int]$Expect=0) {
  & powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $ProjectRoot "sync_work.ps1") -Direction $Direction -LocalPath $mother -WorkPath $work @Options
  if ($LASTEXITCODE -ne $Expect) { throw "Unexpected exit $LASTEXITCODE expected $Expect" }
}
try {
  $preview = (& powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $ProjectRoot "sync_work.ps1") -Direction FromWork -LocalPath $mother -WorkPath $work -DryRun 2>&1 | Out-String)
  if ($LASTEXITCODE -ne 0 -or $preview -notmatch 'profiles/acc:') { throw "missing FromWork preview" }
  Run-Transfer FromWork @('-DryRun')
  if (Test-Path (Join-Path $mother "profiles")) { throw "dry-run writes" }
  Run-Transfer FromWork
  Set-Content (Join-Path $work "profiles\acc\marker") "generation2"
  Run-Transfer FromWork @() 2
  if ((Get-Content (Join-Path $mother "profiles\acc\marker")) -ne 'generation1') { throw "conflict lost" }
  Run-Transfer FromWork @('-Full')
  if ((Get-Content (Join-Path $mother "profiles\acc\marker")) -ne 'generation2') { throw "failed Full" }
  $preview = (& powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $ProjectRoot "sync_work.ps1") -Direction ToWork -LocalPath $mother -WorkPath $work -Full -DryRun 2>&1 | Out-String)
  if ($LASTEXITCODE -ne 0 -or $preview -notmatch 'profiles/acc:') { throw "missing ToWork preview" }
  Run-Transfer ToWork @('-Full')
  $pending = Join-Path $work '.zwork\application.pending'
  $codeFile = Join-Path $work 'partial.py'
  Set-Content $codeFile '# incomplete'
  Set-Content $pending (@{source=$mother} | ConvertTo-Json) -Encoding UTF8
  Run-Transfer FromWork @('-CodeMerge') 2
  Run-Transfer FromWork @('-CodeOnly') 2
  Run-Transfer FromWork @('-Full') 2
  Run-Transfer ToWork @('-Force') 2
  if ((Test-Path (Join-Path $mother 'partial.py')) -or -not (Test-Path $pending)) { throw "pending bypass" }
  Run-Transfer ToWork @('-Full') 2
  if (-not (Test-Path $pending)) { throw "unverifiable legacy marker removed" }
  Remove-Item $pending
  Run-Transfer ToWork @('-Full')
  $busy = [IO.File]::Open((Join-Path $mother '.zwork\transfer.lock'), 'Open', 'ReadWrite', 'ReadWrite')
  try { Run-Transfer FromWork @('-CodeMerge') 2 } finally { $busy.Dispose() }
  Run-Transfer FromWork @('-CodeMerge')
  if (-not (Test-Path (Join-Path $mother 'partial.py'))) { throw "code copy failed after release" }
  $hidden = Join-Path $work "profiles\hidden"
  [void](New-Item -ItemType Directory -Path $hidden)
  (Get-Item $hidden).Attributes = [IO.FileAttributes]::Hidden
  Set-Content (Join-Path $hidden "marker") "hidden-record"
  Run-Transfer FromWork
  if (-not (Test-Path (Join-Path $mother "profiles\hidden\marker"))) { throw "hidden profile missing" }
  $junction = Join-Path $root "alias"
  [void](New-Item -ItemType Junction -Path $junction -Target $work)
  try {
      $ErrorActionPreference = "Continue"
      & powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $ProjectRoot "sync_work.ps1") -Direction ToWork -LocalPath $work -WorkPath $junction -Full *> $null
      $code = $LASTEXITCODE
      $ErrorActionPreference = "Stop"
      if ($code -eq 0) { throw "junction accepted" }
  } finally { [IO.Directory]::Delete($junction) }
  # Make the native CIM probe unavailable in a child PowerShell session.
  $probe = Join-Path $root 'no-cim.ps1'
  Set-Content $probe @'
param($Script, $Mother, $Work)
function Get-CimInstance { throw "synthetic CIM failure" }
& $Script -Direction FromWork -LocalPath $Mother -WorkPath $Work
exit $LASTEXITCODE
'@
  & powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $probe (Join-Path $ProjectRoot 'sync_work.ps1') $mother $work
  if ($LASTEXITCODE -ne 2) { throw "CIM failure was not reported" }

  $wrappers = Join-Path $root 'wrappers'
  [void](New-Item -ItemType Directory -Path $wrappers)
  foreach ($code in @(0, 2, 8)) {
      Set-Content (Join-Path $wrappers 'sync_work.ps1') "exit $code"
      foreach ($name in @('sync_from_work.bat','sync_to_work.bat','sync_code_from_work.bat')) {
          $bat = Join-Path $wrappers $name
          Copy-Item -LiteralPath (Join-Path $ProjectRoot $name) -Destination $bat
          & cmd.exe /d /c "call `"$bat`" <nul >nul"
          if ($LASTEXITCODE -ne $code) { throw "wrapper $name returned $LASTEXITCODE, expected $code" }
      }
  }
  Write-Output "PASS sync_work Windows PowerShell both directions, conflict, Full and dry-run"
} finally { Remove-Item -LiteralPath $root -Recurse -Force }
