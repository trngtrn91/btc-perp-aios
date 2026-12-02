# Read-Only Track 3 Advisor Sidecar Launcher (runs in isolated advisor worktree)
# Usage: powershell -ExecutionPolicy Bypass -File .\scripts\run-advisor-sidecar.ps1
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "[BTCPERP.OS] Starting Track 3 Read-Only Advisor Sidecar..."
python -m advisor.cli status
python -m advisor.cli daemon
