# Hands-off 4H PAPER runner across all enabled playbooks (v3.5-cta-core-h1, cta-s2-500)
# Usage: powershell -ExecutionPolicy Bypass -File .\scripts\run-paper-daemon.ps1
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Get-NextFourHourBoundaryUtc {
  param([datetime]$NowUtc)
  $baseHour = [int]([Math]::Floor($NowUtc.Hour / 4.0) * 4)
  $candidate = [datetime]::new($NowUtc.Year, $NowUtc.Month, $NowUtc.Day, $baseHour, 0, 0, [System.DateTimeKind]::Utc).AddMinutes(5)
  while ($candidate -le $NowUtc.AddSeconds(30)) {
    $candidate = $candidate.AddHours(4)
  }
  return $candidate
}

Write-Host "[BTCPERP.OS] Starting hands-off 4H PAPER daemon (--all-playbooks)..."
while ($true) {
  $ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
  Write-Host "`n[$ts] Running 4H PAPER cycle (--all-playbooks) + $0 positioning refresh..."
  python -m engine.cli positioning | Out-Null
  python -m engine.execution.paper_loop --all-playbooks
  $paperOk = $?
  $paperExit = $LASTEXITCODE
  if (-not $paperOk -or $paperExit -ne 0) {
    Write-Warning "[$ts] paper_loop failed (exit=$paperExit); sending Telegram alert..."
    python -m advisor.cli alert --text "PAPER DAEMON ERROR | paper_loop exited with code $paperExit at $ts (check git status / logs)"
  }
  $nowUtc = (Get-Date).ToUniversalTime()
  $nextTargetUtc = Get-NextFourHourBoundaryUtc -NowUtc $nowUtc
  $sleepSec = [int][Math]::Max(30, [Math]::Ceiling(($nextTargetUtc - $nowUtc).TotalSeconds))
  Write-Host ("Sleeping {0}s until next 4H+5m boundary ({1})..." -f $sleepSec, $nextTargetUtc.ToString("yyyy-MM-ddTHH:mm:ssZ"))
  Start-Sleep -Seconds $sleepSec
}
