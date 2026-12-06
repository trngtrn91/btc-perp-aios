# Hands-off 4H PAPER runner for v3.5-cta-core-h1
# Usage: powershell -ExecutionPolicy Bypass -File .\scripts\run-paper-daemon.ps1
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "[BTCPERP.OS] Starting hands-off 4H PAPER daemon (v3.5-cta-core-h1)..."
while ($true) {
  $ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
  Write-Host "`n[$ts] Running 4H PAPER cycle + $0 positioning refresh..."
  python -m engine.cli positioning | Out-Null
  python -m engine.execution.paper_loop
  $paperOk = $?
  $paperExit = $LASTEXITCODE
  if (-not $paperOk -or $paperExit -ne 0) {
    Write-Warning "[$ts] paper_loop failed (exit=$paperExit); sending Telegram alert..."
    python -m advisor.cli alert --text "PAPER DAEMON ERROR | paper_loop exited with code $paperExit at $ts (check git status / logs)"
  }
  Write-Host "Sleeping 4 hours until next 4H bar close..."
  Start-Sleep -Seconds 14400
}
