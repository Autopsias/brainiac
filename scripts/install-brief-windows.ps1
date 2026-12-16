# install-brief-windows.ps1 - install brain-daily-brief as a Windows Scheduled Task (UX-02)
#
# Usage (run as the same user who will run brain, NOT as Administrator):
#   .\scripts\install-brief-windows.ps1 -VaultPath C:\Users\you\brain\vault
#
# Prerequisites:
#   - brain.exe must be on PATH (test: brain --version)
#
# Uninstall:
#   Unregister-ScheduledTask -TaskName "brain-daily-brief" -Confirm:$false
#
# Threat model: the signing key lives in an owner-only key file (ADR-0017) and is
# resolved AT RUNTIME by the brain process itself (check: brain keystore status).
# It is NEVER embedded in this script, the task action, or the task XML. See
# docs/operations/s09-evidence.md section Scheduled-task threat model.
param(
    [Parameter(Mandatory=$true)]
    [string]$VaultPath,

    [string]$BrainExe   = "brain",
    [string]$TaskName   = "",
    [string]$LogDir     = "$env:USERPROFILE\.brain\logs"
)
$ErrorActionPreference = "Stop"

# The task, its name and its records all carry ONE absolute vault path: a relative one would
# resolve against the task's own folder later, and uninstall could not prove it owns the task.
# This resolves against the shell's location, as the user typed it (the vault need not exist yet).
$VaultPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($VaultPath).TrimEnd('\')

# Per-vault task name (mirrors brain.config.nightly_label's sha256(resolved-vault)[:8]
# slug) so two registered vaults don't install to one shared Scheduled Task and
# clobber each other's job. Pass -TaskName explicitly to override.
$LegacyTask = "brain-daily-brief"
if ([string]::IsNullOrEmpty($TaskName)) {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($VaultPath)
    $hash  = ([System.Security.Cryptography.SHA256]::Create().ComputeHash($bytes) |
              ForEach-Object { $_.ToString('x2') }) -join ''
    $TaskName = "brain-daily-brief-" + $hash.Substring(0, 8)
}

# The task does not inherit this shell. ONE absolute app-data (key) folder serves the
# key check below and the task; unset keeps what the installed task carries.
$appData = $env:BRAIN_APP_DATA_DIR
if (-not $appData) {
    $installed = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($installed) {
        $found = [regex]::Match((($installed.Actions | ForEach-Object { $_.Arguments }) -join "`n"),
                                "\`$env:BRAIN_APP_DATA_DIR = '((?:[^']|'')*)'")
        if ($found.Success) { $appData = $found.Groups[1].Value.Replace("''", "'") }
    }
}
if ($appData) {
    if ($appData -notmatch '^([A-Za-z]:[\\/]|\\\\)') {
        Write-Host "BRAIN_APP_DATA_DIR must be an absolute path: no task was installed or changed."
        exit 3
    }
    $appData = [System.IO.Path]::GetFullPath($appData)
    $env:BRAIN_APP_DATA_DIR = $appData
}

# Audit signing key file: create-if-absent (never rotates); the job reads it at
# runtime, so nothing key-shaped goes into the task action below. A native
# non-zero exit does not throw: check it, and touch no task without a key file.
# Exit 3 = key refused, nothing changed (provisioning reads it).
& $BrainExe --vault $VaultPath audit-key
if ($LASTEXITCODE -ne 0) {
    Write-Host "No audit key file: no task was installed or changed."
    Write-Host "Existing key elsewhere: run '$BrainExe keystore migrate', then run this again."
    exit 3
}

# One-time migration off the legacy SHARED task name.
if ($TaskName -ne $LegacyTask) {
    $existing = Get-ScheduledTask -TaskName $LegacyTask -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $LegacyTask -Confirm:$false
        Write-Host "migrated: retired legacy shared task $LegacyTask (now per-vault)"
    }
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$logFile = "$LogDir\brief-$(Get-Date -Format 'yyyy-MM-dd').log"

# Task action: the `maintain` umbrella -- sync --publish + brief, PLUS the
# date-gated branches (Mon=health, Tue=integrity, Sun=digest,
# 1st=graphify-documented-only). This is THE single sanctioned OS task
# (`brain-nightly`, routines/manifest.json THE LOCK) -- see
# src/brain/core/ BrainCore.maintain. routines/manifest.json id "brain-nightly".
# The task does not inherit this shell: carry the app-data (key) folder the check used,
# and the legacy key-store NAMES (never a key) it ran with.
$appDataLine = ""
if ($appData) {
    $appDataLine = '$env:BRAIN_APP_DATA_DIR = ''' + $appData.Replace("'", "''") + "'"
}
$identityLines = @()
foreach ($name in 'BRAIN_AUDIT_KEYCHAIN_SERVICE', 'BRAIN_AUDIT_KEYCHAIN_ACCOUNT',
                  'BRAIN_ENCRYPTION_KEYCHAIN_SERVICE', 'BRAIN_ENCRYPTION_KEYCHAIN_ACCOUNT') {
    $value = [Environment]::GetEnvironmentVariable($name)
    if ($value) { $identityLines += ('$env:' + $name + " = '" + $value.Replace("'", "''") + "'") }
}
# The update opt-out lives in the installed task (ADR-0005 Ruling 6): set it here to
# carry it, or leave it unset and a re-register keeps the one the task already has.
$noAuto = [Environment]::GetEnvironmentVariable('BRAIN_NO_AUTO_UPDATE')
if ($null -eq $noAuto) {
    $priorTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($priorTask) {
        $m = [regex]::Match([string](@($priorTask.Actions)[0].Arguments), "BRAIN_NO_AUTO_UPDATE = '((?:[^']|'')*)'")
        if ($m.Success) { $noAuto = $m.Groups[1].Value.Replace("''", "'") }
    }
}
if ($noAuto) { $identityLines += ("`$env:BRAIN_NO_AUTO_UPDATE = '" + $noAuto.Replace("'", "''") + "'") }
$identityLine = $identityLines -join "`n"

# Same contract as scripts/brain-brief.sh. The task returns early only when the
# last success STARTED under 50 minutes ago (3000 s). It records that start time
# only when indexing completed. It keeps a nonzero engine exit, and returns 75
# for a skipped run and 70 for a run whose indexing did not complete: the engine
# exits 0 for both. Success is the engine's own results.indexing verdict.
# The block holds no double quote: it rides inside -Command "...".
$record = Join-Path $VaultPath '.brain\scheduled-last-success.json'
$busyRecord = Join-Path $VaultPath '.brain\scheduled-last-busy.json'
$registration = Join-Path $VaultPath '.brain\scheduled-registration.json'
# Quoted before the block: it rides inside -Command "..." and may hold no double quote.
$VaultPathQuoted = $VaultPath.Replace("'", "''")
# Run the engine through its own python.exe when it has one: a running brain.exe
# is locked, so an update of the engine inside this task could not replace it.
# $BrainExe may be a bare name on PATH or a pipx link in the bin folder: find the real file first.
$engineFile = $BrainExe
$found = Get-Command $BrainExe -ErrorAction SilentlyContinue | Select-Object -First 1
if ($found -and $found.Source) { $engineFile = $found.Source }
$item = Get-Item -LiteralPath $engineFile -ErrorAction SilentlyContinue
if ($item -and $item.LinkType -and $item.Target) { $engineFile = @($item.Target)[0] }
# Candidates: python.exe beside the real launcher, then the tool environment's
# own (uv tool and pipx copy brain.exe into a bin folder without a link).
$pyCandidates = @()
$engineDir = Split-Path -Parent $engineFile
if ($engineDir) { $pyCandidates += (Join-Path $engineDir 'python.exe') }
# Probes run with Continue: under Stop, Windows PowerShell 5.1 turns a native
# command's stderr into a terminating error and would abort setup half done.
$savedEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    foreach ($tool in @(@('uv', 'tool', 'dir'), @('pipx', 'environment', '--value', 'PIPX_LOCAL_VENVS'))) {
        if (Get-Command $tool[0] -ErrorAction SilentlyContinue) {
            $root = (& $tool[0] @($tool[1..($tool.Count - 1)]) 2>$null | Out-String).Trim()
            if ($LASTEXITCODE -eq 0 -and $root) { $pyCandidates += (Join-Path $root 'brainiac-cli\Scripts\python.exe') }
        }
    }
    $exeVersion = (& $BrainExe --version 2>$null | Out-String).Trim()
    $exeOk = ($LASTEXITCODE -eq 0) -and $exeVersion
    # Use a candidate only when it IS this engine: the same version as $BrainExe.
    $sameEngine = $false
    $enginePy = ''
    foreach ($cand in $pyCandidates) {
        if (-not $exeOk -or -not (Test-Path -LiteralPath $cand)) { continue }
        $pyVersion = (& $cand -I -m brain --version 2>$null | Out-String).Trim()
        if (($LASTEXITCODE -eq 0) -and ($pyVersion -eq $exeVersion)) { $sameEngine = $true; $enginePy = $cand; break }
    }
} catch {
    $sameEngine = $false
} finally {
    $ErrorActionPreference = $savedEap
}
if ($sameEngine) { $EngineCall = "& '" + $enginePy.Replace("'", "''") + "' -I -m brain" }
else { $EngineCall = "& '" + $BrainExe.Replace("'", "''") + "'" }
$TaskNameQuoted = $TaskName.Replace("'", "''")
$scriptBlock = @"
`$env:BRAIN_VAULT = '$VaultPathQuoted'
$appDataLine
$identityLine
# One log per task: tasks that catch up together must not share one open log file.
`$log = '$LogDir\brief-' + '$TaskNameQuoted-' + (Get-Date -Format 'yyyy-MM-dd') + '.log'
`$rec = '$record'
`$busy = '$busyRecord'
`$regRec = '$registration'
# Rotate logs older than 30 days
Get-ChildItem '$LogDir\brief-*.log' | Where-Object { `$_.LastWriteTime -lt (Get-Date).AddDays(-30) } | Remove-Item -Force
`$start = [DateTimeOffset]::UtcNow
# A success counts only when it started at or after the current registration.
if (Test-Path -LiteralPath `$rec) {
  try {
    `$last = [int64](Get-Content -Raw -LiteralPath `$rec | ConvertFrom-Json).started_epoch
    `$reg = 0
    if (Test-Path -LiteralPath `$regRec) { `$reg = [int64](Get-Content -Raw -LiteralPath `$regRec | ConvertFrom-Json).registered_epoch }
    `$age = -1
    if (`$last -ge `$reg) { `$age = `$start.ToUnixTimeSeconds() - `$last }
  } catch { `$age = -1 }
  if (`$age -ge 0 -and `$age -lt 3000) { '=== brain-nightly: last success started ' + `$age + 's ago, nothing to do ===' | Out-File -Append -FilePath `$log; exit 75 }
}
'=== brain-daily-brief / brain-nightly ' + `$start.ToString('yyyy-MM-ddTHH:mm:ssZ') + ' ===' | Out-File -Append -FilePath `$log
# Opt in to the unattended engine update here only, as brain-brief.sh does (ADR-0005 Ruling 6):
# an attested release, with a kept copy of the working engine to switch back to.
`$env:BRAIN_AUTO_UPDATE = '1'
`$out = $EngineCall maintain --json 2>> `$log
`$code = `$LASTEXITCODE
# No exit code means the engine never started (missing, broken or blocked).
if (`$null -eq `$code) { `$code = 127 }
`$out | Out-File -Append -FilePath `$log
if (`$code -ne 0) { '=== brain-nightly: engine exit ' + `$code + ', no success recorded ===' | Out-File -Append -FilePath `$log; exit `$code }
`$result = 'failed'
try {
  `$r = (`$out -join [char]10) | ConvertFrom-Json
  if ([string]`$r.status -eq 'skipped-writer-busy') { `$result = 'busy' }
  elseif (`$null -ne `$r.skipped -or ([string]`$r.status).StartsWith('skipped')) { `$result = 'skipped' }
  elseif ([string]`$r.results.indexing -eq 'completed') { `$result = 'completed' }
} catch {}
New-Item -ItemType Directory -Force -Path (Split-Path -Parent `$rec) | Out-Null
if (`$result -ne 'completed') {
  '=== brain-nightly: run ' + `$result + ', no success recorded ===' | Out-File -Append -FilePath `$log
  if (`$result -eq 'busy') {
    try {
      [ordered]@{ epoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); consecutive_skips = `$r.consecutive_skips } | ConvertTo-Json -Compress | Set-Content -LiteralPath (`$busy + '.tmp') -Encoding Ascii -ErrorAction Stop
      Move-Item -Force -LiteralPath (`$busy + '.tmp') -Destination `$busy -ErrorAction Stop
    } catch { '=== brain-nightly: could not write ' + `$busy + ' ===' | Out-File -Append -FilePath `$log; exit 74 }
  }
  if (`$result -eq 'busy' -or `$result -eq 'skipped') { exit 75 }
  exit 70
}
# Atomic, and loud: a record that cannot be written fails the task (74).
try {
  [ordered]@{ started_at = `$start.ToString('yyyy-MM-ddTHH:mm:ssZ'); started_epoch = `$start.ToUnixTimeSeconds(); finished_at = [DateTimeOffset]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ') } | ConvertTo-Json -Compress | Set-Content -LiteralPath (`$rec + '.tmp') -Encoding Ascii -ErrorAction Stop
  Move-Item -Force -LiteralPath (`$rec + '.tmp') -Destination `$rec -ErrorAction Stop
} catch { '=== brain-nightly: could not write ' + `$rec + ' ===' | Out-File -Append -FilePath `$log; exit 74 }
exit 0
"@

$action   = New-ScheduledTaskAction -Execute "powershell.exe" `
              -Argument "-NonInteractive -WindowStyle Hidden -Command `"$scriptBlock`""
# HOURLY (owner decision 2026-07-11, parity with the macOS installer):
# ingestion is frequent - every firing runs the incremental/idempotent work;
# weekly/monthly branches stay date-gated inside `brain maintain`.
$trigger  = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
              -RepetitionInterval (New-TimeSpan -Hours 1)
# Laptops: the defaults never start the task on battery and stop it after 10
# minutes. StartWhenAvailable runs a missed fire about 10 minutes after the
# computer is back. The run opts in to automatic updates unless BRAIN_NO_AUTO_UPDATE is set.
$settings = New-ScheduledTaskSettingsSet `
              -RunOnlyIfNetworkAvailable:$false `
              -StartWhenAvailable `
              -AllowStartIfOnBatteries `
              -DontStopIfGoingOnBatteries `
              -ExecutionTimeLimit (New-TimeSpan -Hours 2)

# A task that is already there keeps its first registration time, so running
# setup again never pushes the never-ran alert back.
$existed = $null -ne (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -RunLevel Limited -Force | Out-Null

# When this vault's task was registered: `brain alerts` reports a task with no
# successful run two hours after it (src/brain/alerts/scheduled.py).
if (-not ($existed -and (Test-Path -LiteralPath $registration))) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $registration) | Out-Null
    $now = [DateTimeOffset]::UtcNow
    [ordered]@{ registered_at = $now.ToString('yyyy-MM-ddTHH:mm:ssZ'); registered_epoch = $now.ToUnixTimeSeconds(); label = $TaskName } |
        ConvertTo-Json -Compress | Set-Content -LiteralPath $registration -Encoding Ascii -ErrorAction Stop
}

# The hourly trigger starts at the next whole hour; run once now so the first
# run (and any first-run failure) shows within minutes, not up to an hour later.
Start-ScheduledTask -TaskName $TaskName

Write-Host "Installed: $TaskName (hourly umbrella)"
Write-Host "  Logs:      $LogDir\brief-$TaskName-YYYY-MM-DD.log"
Write-Host "  Status:    Get-ScheduledTask -TaskName '$TaskName'"
Write-Host "  Run now:   Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "  Uninstall: Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
Write-Host "             then delete $VaultPath\.brain\scheduled-*.json"
