# Hands-off 4H PAPER runner across all enabled playbooks (v3.5-cta-core-h1, cta-s2-500)
# Usage: powershell -ExecutionPolicy Bypass -File .\scripts\run-paper-daemon.ps1 [-Once]
param([switch]$Once)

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

function Get-ActivePlaybookAccounts {
  param([string]$PlaybooksPath)
  if (-not (Test-Path $PlaybooksPath)) { return @() }
  $accounts = New-Object System.Collections.Generic.List[string]
  $curKey = $null
  $curEnabled = $true
  foreach ($line in (Get-Content -Path $PlaybooksPath -Encoding UTF8)) {
    if ($line -match '^\s*-?\s*account_key:\s*["'']?([^"''\s#]+)["'']?') {
      if ($null -ne $curKey -and $curEnabled) { [void]$accounts.Add($curKey) }
      $curKey = $Matches[1]
      $curEnabled = $true
    } elseif ($null -ne $curKey -and $line -match '^\s*enabled:\s*(true|false)\b') {
      $curEnabled = ($Matches[1].ToLowerInvariant() -eq "true")
    }
  }
  if ($null -ne $curKey -and $curEnabled) { [void]$accounts.Add($curKey) }
  return $accounts.ToArray()
}

$dataDir = Join-Path $root "data"
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$lockPath = Join-Path $dataDir "paper_daemon.lock"
$lockStream = $null
try {
  $lockStream = [System.IO.FileStream]::new(
    $lockPath,
    [System.IO.FileMode]::OpenOrCreate,
    [System.IO.FileAccess]::ReadWrite,
    [System.IO.FileShare]::None
  )
} catch [System.IO.IOException] {
  Write-Error "[BTCPERP.OS] Another paper daemon instance holds $lockPath; exiting 3."
  exit 3
}

try {
  $gitSha = "untracked"
  $shaCandidate = (git -C $root rev-parse --short HEAD 2>$null)
  if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($shaCandidate)) {
    $gitSha = ($shaCandidate | Select-Object -First 1).ToString().Trim()
  }
  $dbPath = Join-Path $dataDir "state.sqlite"
  $playbooksPath = Join-Path (Join-Path $root "config") "playbooks.yaml"
  $activeAccounts = Get-ActivePlaybookAccounts -PlaybooksPath $playbooksPath
  $accountsStr = if ($activeAccounts.Count -gt 0) { $activeAccounts -join "," } else { "none" }
  $exitLabels = @{
    1 = "ERROR"
    2 = "DIRTY_TREE"
    3 = "LOCKED"
    4 = "DEGRADED_DATA"
    5 = "GAP_EXCEEDS_WARMUP"
  }

  Write-Host "[BTCPERP.OS] Startup Identity | root=$root | git_sha=$gitSha | db=$dbPath | playbooks=$playbooksPath | accounts=$accountsStr"
  Write-Host "[BTCPERP.OS] Starting hands-off 4H PAPER daemon (--all-playbooks)..."

  while ($true) {
    $ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    Write-Host "`n[$ts] Running 4H PAPER cycle (--all-playbooks) + `$0 positioning refresh..."
    python -m engine.cli positioning | Out-Null
    $posOk = $?
    $posExit = $LASTEXITCODE
    if (-not $posOk -or $posExit -ne 0) {
      Write-Warning "[$ts] engine.cli positioning exited with code $posExit"
    }

    $global:LASTEXITCODE = 0
    python -m engine.execution.paper_loop --all-playbooks
    $paperOk = $?
    $paperExit = $LASTEXITCODE
    if ($null -eq $paperExit -or (-not $paperOk -and $paperExit -eq 0)) {
      $paperExit = 1
    }
    if (-not $paperOk -or $paperExit -ne 0) {
      $exitLabel = if ($exitLabels.ContainsKey([int]$paperExit)) { $exitLabels[[int]$paperExit] } else { "UNKNOWN" }
      Write-Warning "[$ts] paper_loop failed (exit=$paperExit [$exitLabel]); sending Telegram alert..."
      python -m advisor.cli alert --text "PAPER DAEMON ERROR | paper_loop exited with code $paperExit ($exitLabel) at $ts (check git status / logs)"
    }

    if ($Once) {
      exit $paperExit
    }

    $nowUtc = (Get-Date).ToUniversalTime()
    $nextTargetUtc = Get-NextFourHourBoundaryUtc -NowUtc $nowUtc
    $sleepSec = [int][Math]::Max(30, [Math]::Ceiling(($nextTargetUtc - $nowUtc).TotalSeconds))
    Write-Host ("Sleeping {0}s until next 4H+5m boundary ({1})..." -f $sleepSec, $nextTargetUtc.ToString("yyyy-MM-ddTHH:mm:ssZ"))
    Start-Sleep -Seconds $sleepSec
  }
} finally {
  if ($null -ne $lockStream) {
    $lockStream.Dispose()
  }
}
