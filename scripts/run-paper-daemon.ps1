# Hands-off 4H PAPER runner for Dual-Engine cta-wick-4h-v3.1
# Usage: powershell -ExecutionPolicy Bypass -File .\scripts\run-paper-daemon.ps1
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "[BTCPERP.OS] Starting hands-off 4H PAPER daemon (cta-wick-4h-v3.1)..."
while ($true) {
  $ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
  Write-Host "`n[$ts] Running 4H PAPER cycle + $0 positioning refresh..."
  python -m engine.cli positioning | Out-Null
  python -m engine.execution.paper_loop
  Write-Host "Sleeping 4 hours until next 4H bar close..."
  Start-Sleep -Seconds 14400
}
