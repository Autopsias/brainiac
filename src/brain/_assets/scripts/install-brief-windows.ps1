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

# Every value written into a task's text goes through ONE rule: this check, then .Replace("'", "''")
# inside single quotes. The check refuses what doubling cannot make safe: a double quote ends
# -Command "...", PowerShell reads U+2018 to U+201B as single quotes (and the readers of the task
# text undouble only the plain one), and Task Scheduler expands %NAME% and $(Arg0) in the arguments
# when the task runs, so a %NAME% that is undefined during setup is refused too.
function Test-UnsafeTaskText {
    param([string]$s)
    return $s -match '["\x00-\x1F\u2018-\u201B]|\$\(Arg[0-9]|%[^%]+%'
}
function Assert-TaskText {
    param([string]$name, [string]$value)
    if (Test-UnsafeTaskText $value) {
        Write-Host ($name + " contains a disallowed quote, control character or %variable%: no task was installed or changed.")
        exit 2
    }
}

# The task, its name and its records all carry ONE absolute vault path: a relative one would
# resolve against the task's own folder later, and uninstall could not prove it owns the task.
# This resolves against the shell's location, as the user typed it (the vault need not exist yet).
$VaultPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($VaultPath).TrimEnd('\')

# Per-vault slug (mirrors brain.config.nightly_label's sha256(resolved-vault)[:8]).
# Computed unconditionally so passing -TaskName explicitly still populates $hash and $slug.
$LegacyTask = "brain-daily-brief"
$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($VaultPath)
    $hash  = ($sha.ComputeHash($bytes) | ForEach-Object { $_.ToString('x2') }) -join ''
} finally {
    $sha.Dispose()
}
$slug = $hash.Substring(0, 8)
if ([string]::IsNullOrEmpty($TaskName)) {
    $TaskName = "brain-daily-brief-" + $slug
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
foreach ($chkPair in @(
    @('VaultPath', $VaultPath), @('LogDir', $LogDir), @('TaskName', $TaskName), @('BrainExe', $BrainExe),
    @('BRAIN_APP_DATA_DIR', $appData), @('BRAINIAC_HOME', $env:BRAINIAC_HOME)
)) { Assert-TaskText $chkPair[0] $chkPair[1] }
foreach ($name in 'BRAIN_AUDIT_KEYCHAIN_SERVICE', 'BRAIN_AUDIT_KEYCHAIN_ACCOUNT', 'BRAIN_NO_AUTO_UPDATE',
                  'BRAIN_ENCRYPTION_KEYCHAIN_SERVICE', 'BRAIN_ENCRYPTION_KEYCHAIN_ACCOUNT') {
    Assert-TaskText $name ([Environment]::GetEnvironmentVariable($name))
}

# Values an earlier task or the Windows profile supplies: read and checked here too, so a
# refusal always comes before the first change to this computer (the key file below).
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
Assert-TaskText 'BRAIN_NO_AUTO_UPDATE' $noAuto
$hostAppBase = if ($appData) { $appData } else { Join-Path $env:LOCALAPPDATA 'profile-a-brain' }
$careDir = Join-Path $hostAppBase 'autonomous-care'
$hostHome = $env:BRAINIAC_HOME
if (-not $hostHome) {
    $priorHomeTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($priorHomeTask) {
        $mh = [regex]::Match((($priorHomeTask.Actions | ForEach-Object { $_.Arguments }) -join "`n"),
                             "\`$hostHome = '((?:[^']|'')*)'")
        if ($mh.Success) { $hostHome = $mh.Groups[1].Value.Replace("''", "'") }
    }
}
if ($hostHome) {
    if ($hostHome -notmatch '^([A-Za-z]:[\\/]|\\\\)') {
        Write-Host "BRAINIAC_HOME must be an absolute path: no task was installed or changed."
        exit 3
    }
    $hostHome = [System.IO.Path]::GetFullPath($hostHome).TrimEnd('\')
} else {
    $hostHome = Join-Path $env:USERPROFILE '.brainiac'
}
Assert-TaskText 'BRAINIAC_HOME' $hostHome
Assert-TaskText 'LOCALAPPDATA' $careDir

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

# One-time migration off the legacy SHARED task name (never during repair).
if (($env:BRAIN_CARE_REPAIR -ne '1') -and ($TaskName -ne $LegacyTask)) {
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
$hostComp = Join-Path $careDir ('completion-' + $slug + '.json')
$hostReg = Join-Path $careDir ('enrollment-' + $slug + '.json')
$hostBusy = Join-Path $careDir ('busy-' + $slug + '.json')
$hostHandoff = Join-Path $hostHome 'repair-handoff.json'
# Quoted before the block: it rides inside -Command "..." and may hold no double quote.
$VaultPathQuoted = $VaultPath.Replace("'", "''")
$LogDirQuoted = $LogDir.Replace("'", "''")
$recordQuoted = $record.Replace("'", "''")
$busyRecordQuoted = $busyRecord.Replace("'", "''")
$registrationQuoted = $registration.Replace("'", "''")
$careDirQuoted = $careDir.Replace("'", "''")
$hostCompQuoted = $hostComp.Replace("'", "''")
$hostRegQuoted = $hostReg.Replace("'", "''")
$hostBusyQuoted = $hostBusy.Replace("'", "''")
$hostHomeQuoted = $hostHome.Replace("'", "''")
$hostHandoffQuoted = $hostHandoff.Replace("'", "''")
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
        if (-not $exeOk -or (Test-UnsafeTaskText $cand) -or -not (Test-Path -LiteralPath $cand)) { continue }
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

# Single shared host-care guard library (reused by this installer, the monitor
# interpreter selector, and the scheduled task scriptBlock via Function:).
# Every exported helper body below MUST contain zero double quotes because it
# is interpolated into powershell.exe -Command "$scriptBlock".
function ConvertTo-WinCleanPath {
    param([string]$p)
    if ([string]::IsNullOrWhiteSpace($p) -or ($p.IndexOf([char]0) -ge 0)) { return $null }
    $s = $p.Trim().Replace('/', '\')
    $ic = [System.StringComparison]::OrdinalIgnoreCase
    if ($s.StartsWith('\\?\UNC\', $ic)) { $s = '\\' + $s.Substring(8) }
    elseif ($s.StartsWith('\\?\', $ic)) { $s = $s.Substring(4) }
    if ($s.StartsWith('\\.\', $ic)) { return $null }
    if ($s -match '[*<>|?]' -or ($s.IndexOf([char]34) -ge 0)) { return $null }
    if ($s -notmatch '^([A-Za-z]:\\|\\\\[^\\]+\\[^\\]+)') { return $null }
    if ($s.StartsWith('\\')) {
        if ($s.IndexOf(':') -ge 0) { return $null }
    } elseif ($s.IndexOf(':', 2) -ge 0) { return $null }
    return $s
}

function Test-WinNoReparse {
    param([string]$p)
    $s = ConvertTo-WinCleanPath $p
    if (-not $s) { return $false }
    try {
        $cur = [System.IO.Path]::GetFullPath($s)
        while ($cur) {
            try {
                $attr = [System.IO.File]::GetAttributes($cur)
                if (($attr -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { return $false }
            } catch [System.IO.FileNotFoundException], [System.IO.DirectoryNotFoundException] {
                $null = $null
            }
            $cur = [System.IO.Path]::GetDirectoryName($cur)
        }
        return $true
    } catch { return $false }
}

function Test-WinEntryExists {
    param([string]$p)
    if ([string]::IsNullOrWhiteSpace($p) -or ($p.IndexOf([char]0) -ge 0)) { return $false }
    try {
        [void][System.IO.File]::GetAttributes($p)
        return $true
    } catch [System.IO.FileNotFoundException], [System.IO.DirectoryNotFoundException] {
        return $false
    } catch { return $true }
}

function Get-WinSubstMap {
    $map = @{}
    if (-not $env:SystemRoot) { return $map }
    $exe = Join-Path $env:SystemRoot 'System32\subst.exe'
    if (-not (Test-WinNoReparse $exe)) { return $null }
    if (-not (Test-Path -LiteralPath $exe)) { return $map }
    try {
        $lines = @(& $exe 2>$null)
        if (($null -ne $LASTEXITCODE) -and ($LASTEXITCODE -ne 0)) { return $null }
        foreach ($ln in $lines) {
            if ($ln -match '^([A-Za-z]:)\\: => (.+)$') {
                $map[$Matches[1].ToLowerInvariant()] = $Matches[2].Trim().TrimEnd('\')
            }
        }
        return $map
    } catch { return $null }
}

function Resolve-WinCanonicalPath {
    param([string]$p, [hashtable]$substMap)
    if ($null -eq $substMap) { return $null }
    $s = ConvertTo-WinCleanPath $p
    if (-not $s) { return $null }
    $ic = [System.StringComparison]::OrdinalIgnoreCase
    try {
        $s = [System.IO.Path]::GetFullPath($s).TrimEnd('\')
        if ($s.Length -eq 2 -and $s[1] -ceq ':') { $s = $s + '\' }
        for ($hop = 0; $hop -lt 16; $hop++) {
            if ($s -match '^([A-Za-z]:)(.*)$') {
                $drv = $Matches[1].ToLowerInvariant()
                if ($substMap.ContainsKey($drv)) {
                    $mapped = ConvertTo-WinCleanPath ($substMap[$drv] + '\')
                    if (-not $mapped) { return $null }
                    $s = [System.IO.Path]::GetFullPath($mapped.TrimEnd('\') + $Matches[2]).TrimEnd('\')
                    if ($s.Length -eq 2 -and $s[1] -ceq ':') { $s = $s + '\' }
                    continue
                }
            }
            $root = [System.IO.Path]::GetPathRoot($s)
            if (-not $root) { return $null }
            $rest = ''
            if ($s.Length -gt $root.Length) { $rest = $s.Substring($root.Length).Trim('\') }
            [string[]]$parts = @()
            if ($rest) { $parts = @($rest.Split([char]92)) }
            $built = $root.TrimEnd('\')
            if ($built.Length -eq 2 -and $built[1] -ceq ':') { $built = $built + '\' }
            $redirected = $false
            for ($i = 0; $i -lt $parts.Length; $i++) {
                $seg = $parts[$i]
                if (-not $seg) { continue }
                $cand = $built + '\' + $seg
                if ($built.EndsWith('\')) { $cand = $built + $seg }
                $exists = $false
                $attr = $null
                try {
                    $attr = [System.IO.File]::GetAttributes($cand)
                    $exists = $true
                } catch [System.IO.FileNotFoundException], [System.IO.DirectoryNotFoundException] {
                    $exists = $false
                }
                if ($exists) {
                    if (($attr -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                        $it = Get-Item -LiteralPath $cand -Force -ErrorAction Stop
                        $tgt = $null
                        if ($it.PSObject.Methods['ResolveLinkTarget']) {
                            $rtObj = $it.ResolveLinkTarget($false)
                            if ($rtObj) { $tgt = $rtObj.FullName }
                        }
                        if (-not $tgt -and $it.Target) {
                            $tarr = @($it.Target)
                            if ($tarr.Length -gt 0) { $tgt = [string]$tarr[0] }
                        }
                        if ([string]::IsNullOrWhiteSpace($tgt)) { return $null }
                        $tgt = $tgt.Trim().Replace('/', '\')
                        if ($tgt.IndexOf([char]0) -ge 0) { return $null }
                        if ($tgt.StartsWith('\??\UNC\', $ic) -or $tgt.StartsWith('\\?\UNC\', $ic)) { $tgt = '\\' + $tgt.Substring(8) }
                        elseif ($tgt.StartsWith('\??\', $ic) -or $tgt.StartsWith('\\?\', $ic)) { $tgt = $tgt.Substring(4) }
                        if ($tgt.StartsWith('Volume{', $ic) -or $tgt.StartsWith('GLOBALROOT', $ic) -or $tgt.StartsWith('\Device\', $ic) -or $tgt.StartsWith('\\.\', $ic)) { return $null }
                        if ($tgt -match '^[A-Za-z]:(?!\\)') { return $null }
                        if ($tgt.StartsWith('\') -and (-not $tgt.StartsWith('\\'))) {
                            $tgt = $root.TrimEnd('\') + $tgt
                        } elseif ($tgt -notmatch '^([A-Za-z]:\\|\\\\[^\\]+\\[^\\]+)') {
                            $tgt = Join-Path $built $tgt
                        }
                        $tail = ''
                        if ($i + 1 -lt $parts.Length) {
                            [string[]]$tailParts = @($parts[($i + 1)..($parts.Length - 1)])
                            $tail = $tailParts -join '\'
                        }
                        $next = $tgt
                        if ($tail) { $next = Join-Path $tgt $tail }
                        $cleanNext = ConvertTo-WinCleanPath $next
                        if (-not $cleanNext) { return $null }
                        $s = [System.IO.Path]::GetFullPath($cleanNext).TrimEnd('\')
                        if ($s.Length -eq 2 -and $s[1] -ceq ':') { $s = $s + '\' }
                        $redirected = $true
                        break
                    }
                    try {
                        $di = [System.IO.DirectoryInfo]::new($built)
                        $hits = @($di.GetFileSystemInfos($seg))
                        if ($hits.Length -eq 1) { $cand = $hits[0].FullName }
                        elseif ($seg.Contains('~')) { return $null }
                    } catch { if ($seg.Contains('~')) { return $null } }
                } elseif ($seg.Contains('~')) { return $null }
                $built = $cand
            }
            if (-not $redirected) {
                return $built.TrimEnd('\').Normalize([System.Text.NormalizationForm]::FormC).ToLowerInvariant()
            }
        }
        return $null
    } catch { return $null }
}

function Test-WinTreeOverlap {
    param([string]$a, [string]$b)
    return ($a -ceq $b) -or $a.StartsWith($b + '\') -or $b.StartsWith($a + '\')
}

function Test-WinOverlapsAny {
    param([string]$cand, [string[]]$roots, [hashtable]$substMap)
    if ($null -eq $substMap) { return $true }
    $cx = Resolve-WinCanonicalPath $cand $substMap
    $cClean = ConvertTo-WinCleanPath $cand
    if (-not $cx -or -not $cClean) { return $true }
    try { $cxRaw = [System.IO.Path]::GetFullPath($cClean).TrimEnd('\').Normalize([System.Text.NormalizationForm]::FormC).ToLowerInvariant() } catch { return $true }
    foreach ($r in @($roots)) {
        if ([string]::IsNullOrWhiteSpace($r)) { continue }
        $rx = Resolve-WinCanonicalPath $r $substMap
        $rClean = ConvertTo-WinCleanPath $r
        if (-not $rx -or -not $rClean) { return $true }
        try { $rxRaw = [System.IO.Path]::GetFullPath($rClean).TrimEnd('\').Normalize([System.Text.NormalizationForm]::FormC).ToLowerInvariant() } catch { return $true }
        if ((Test-WinTreeOverlap $cx $rx) -or (Test-WinTreeOverlap $cxRaw $rxRaw) -or (Test-WinTreeOverlap $cx $rxRaw) -or (Test-WinTreeOverlap $cxRaw $rx)) { return $true }
    }
    return $false
}

function Read-WinStrictJson {
    param([string]$path, [bool]$requireObject)
    if (-not (Test-WinNoReparse $path)) { return $null }
    try {
        $info = Get-Item -LiteralPath $path -Force -ErrorAction Stop
        if ($info.PSIsContainer -or (($info.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) -or $info.Length -gt 65536 -or $info.Length -le 0) { return $null }
        $fs = [System.IO.File]::Open($info.FullName, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {
            $buf = New-Object byte[] 65537
            $tot = 0
            while ($tot -lt 65537) {
                $n = $fs.Read($buf, $tot, 65537 - $tot)
                if ($n -le 0) { break }
                $tot += $n
            }
        } finally { $fs.Dispose() }
        if ($tot -gt 65536 -or $tot -le 0) { return $null }
        $utf8 = [System.Text.UTF8Encoding]::new($false, $true)
        $raw = $utf8.GetString($buf, 0, $tot)
        if ($raw.Length -gt 0 -and [int][char]$raw[0] -eq 0xFEFF) { $raw = $raw.Substring(1) }
        $len = $raw.Length
        $dq = [char]34
        $bs = [char]92
        $numRx = [regex]::new('\G-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
        $hexRx = [regex]::new('^[0-9a-fA-F]{4}$')
        $st = @{ p = 0 }
        $skipWs = {
            while ($st.p -lt $len) {
                $code = [int][char]$raw[$st.p]
                if ($code -eq 32 -or $code -eq 9 -or $code -eq 10 -or $code -eq 13) { $st.p++ } else { break }
            }
        }
        $readStr = {
            if ($st.p -ge $len -or [char]$raw[$st.p] -cne $dq) { throw 'str' }
            $st.p++
            $sb = [System.Text.StringBuilder]::new()
            while ($st.p -lt $len) {
                $c = [char]$raw[$st.p]
                $st.p++
                if ($c -ceq $dq) { return $sb.ToString() }
                if ([int]$c -lt 32) { throw 'ctrl' }
                if ($c -ceq $bs) {
                    if ($st.p -ge $len) { throw 'esc' }
                    $e = [char]$raw[$st.p]
                    $st.p++
                    if ($e -ceq $dq -or $e -ceq $bs -or $e -ceq '/') { [void]$sb.Append($e) }
                    elseif ($e -ceq 'b') { [void]$sb.Append([char]8) }
                    elseif ($e -ceq 'f') { [void]$sb.Append([char]12) }
                    elseif ($e -ceq 'n') { [void]$sb.Append([char]10) }
                    elseif ($e -ceq 'r') { [void]$sb.Append([char]13) }
                    elseif ($e -ceq 't') { [void]$sb.Append([char]9) }
                    elseif ($e -ceq 'u') {
                        if ($st.p + 4 -gt $len) { throw 'uesc' }
                        $hx = $raw.Substring($st.p, 4)
                        if (-not $hexRx.IsMatch($hx)) { throw 'uhex' }
                        [void]$sb.Append([char][System.Convert]::ToInt32($hx, 16))
                        $st.p += 4
                    } else { throw 'bad_esc' }
                } else { [void]$sb.Append($c) }
            }
            throw 'unterm'
        }
        $readVal = $null
        $readVal = {
            param([int]$depth)
            if ($depth -gt 32) { throw 'depth' }
            & $skipWs
            if ($st.p -ge $len) { throw 'eof' }
            $c = [char]$raw[$st.p]
            if ($c -ceq $dq) { [void](& $readStr); return }
            if ($c -ceq '{') {
                $st.p++
                $seen = [hashtable]::new([System.StringComparer]::OrdinalIgnoreCase)
                & $skipWs
                if ($st.p -lt $len -and [char]$raw[$st.p] -ceq '}') { $st.p++; return }
                while ($true) {
                    & $skipWs
                    $k = [string](& $readStr)
                    if ($seen.ContainsKey($k)) { throw 'dup_key' }
                    $seen[$k] = $true
                    & $skipWs
                    if ($st.p -ge $len -or [char]$raw[$st.p] -cne ':') { throw 'colon' }
                    $st.p++
                    & $readVal ($depth + 1)
                    & $skipWs
                    if ($st.p -lt $len -and [char]$raw[$st.p] -ceq ',') { $st.p++; continue }
                    if ($st.p -lt $len -and [char]$raw[$st.p] -ceq '}') { $st.p++; return }
                    throw 'obj_end'
                }
            }
            if ($c -ceq '[') {
                $st.p++
                & $skipWs
                if ($st.p -lt $len -and [char]$raw[$st.p] -ceq ']') { $st.p++; return }
                while ($true) {
                    & $readVal ($depth + 1)
                    & $skipWs
                    if ($st.p -lt $len -and [char]$raw[$st.p] -ceq ',') { $st.p++; continue }
                    if ($st.p -lt $len -and [char]$raw[$st.p] -ceq ']') { $st.p++; return }
                    throw 'arr_end'
                }
            }
            if ($c -ceq 't' -and $st.p + 4 -le $len -and [string]::CompareOrdinal($raw, $st.p, 'true', 0, 4) -eq 0) { $st.p += 4; return }
            if ($c -ceq 'f' -and $st.p + 5 -le $len -and [string]::CompareOrdinal($raw, $st.p, 'false', 0, 5) -eq 0) { $st.p += 5; return }
            if ($c -ceq 'n' -and $st.p + 4 -le $len -and [string]::CompareOrdinal($raw, $st.p, 'null', 0, 4) -eq 0) { $st.p += 4; return }
            $m = $numRx.Match($raw, $st.p)
            if ($m.Success -and $m.Index -eq $st.p) {
                $dv = [double]::Parse($m.Value, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture)
                if ([double]::IsNaN($dv) -or [double]::IsInfinity($dv)) { throw 'nonfinite' }
                $st.p += $m.Length
                return
            }
            throw 'token'
        }
        & $skipWs
        if ($requireObject -and ($st.p -ge $len -or [char]$raw[$st.p] -cne '{')) { return $null }
        & $readVal 0
        & $skipWs
        if ($st.p -ne $len) { return $null }
        return ($raw | ConvertFrom-Json -ErrorAction Stop)
    } catch { return $null }
}

function Get-WinForbiddenRoots {
    param([string]$vault, [string]$hostHome, [hashtable]$substMap)
    if ($null -eq $substMap -or (-not (ConvertTo-WinCleanPath $vault))) { return @{ ok = $false; roots = [string[]]@() } }
    $roots = [System.Collections.ArrayList]::new()
    [void]$roots.Add($vault)
    if ($env:BRAIN_WORKSPACE_ROOT) {
        foreach ($wr in @($env:BRAIN_WORKSPACE_ROOT.Split([char]59))) {
            $wt = $wr.Trim()
            if ($wt) {
                if (-not (ConvertTo-WinCleanPath $wt)) { return @{ ok = $false; roots = [string[]]@() } }
                [void]$roots.Add($wt)
            }
        }
    }
    if ($env:BRAIN_RUNTIME_DIR) {
        $rt = $env:BRAIN_RUNTIME_DIR.Trim()
        if ($rt) {
            if (-not (ConvertTo-WinCleanPath $rt)) { return @{ ok = $false; roots = [string[]]@() } }
            [void]$roots.Add($rt)
        }
    }
    [string[]]$curRoots = [string[]]$roots.ToArray([string])
    if (-not (Test-WinNoReparse $hostHome) -or (Test-WinOverlapsAny $hostHome $curRoots $substMap)) { return @{ ok = $false; roots = [string[]]@() } }
    $wsFile = Join-Path $hostHome 'workspaces.json'
    if (Test-WinEntryExists $wsFile) {
        $wsDoc = Read-WinStrictJson $wsFile $true
        if ($null -eq $wsDoc) { return @{ ok = $false; roots = [string[]]@() } }
        $ep = $wsDoc.PSObject.Properties['entries']
        if ($null -eq $ep -or $null -eq $ep.Value -or ($ep.Value -is [string]) -or (-not ($ep.Value -is [System.Collections.IList]))) { return @{ ok = $false; roots = [string[]]@() } }
        foreach ($ent in @($ep.Value)) {
            if (-not ($ent -is [System.Management.Automation.PSCustomObject])) { return @{ ok = $false; roots = [string[]]@() } }
            $added = $false
            foreach ($ek in @('vault_path', 'workspace_path')) {
                $kp = $ent.PSObject.Properties[$ek]
                if ($null -ne $kp) {
                    $kv = $kp.Value
                    if (-not ($kv -is [string]) -or [string]::IsNullOrWhiteSpace($kv) -or (-not (ConvertTo-WinCleanPath $kv))) { return @{ ok = $false; roots = [string[]]@() } }
                    [void]$roots.Add($kv.Trim())
                    $added = $true
                }
            }
            if (-not $added) { return @{ ok = $false; roots = [string[]]@() } }
        }
        [string[]]$curRoots = [string[]]$roots.ToArray([string])
        if (Test-WinOverlapsAny $hostHome $curRoots $substMap) { return @{ ok = $false; roots = [string[]]@() } }
    }
    return @{ ok = $true; roots = [string[]]$roots.ToArray([string]) }
}

function Get-WinFiniteNum {
    param($v)
    if ($null -eq $v -or ($v -is [bool]) -or ($v -is [string])) { return $null }
    if (-not (($v -is [int]) -or ($v -is [long]) -or ($v -is [double]) -or ($v -is [decimal]))) { return $null }
    try {
        $d = [double]$v
        if ([double]::IsNaN($d) -or [double]::IsInfinity($d)) { return $null }
        return $d
    } catch { return $null }
}

function Write-WinHostJson {
    param([string]$target, [string]$jsonText)
    if (-not (Test-WinNoReparse $target)) { throw 'unsafe host target' }
    $parent = [System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($target))
    if (-not $parent -or (-not (Test-WinNoReparse $parent))) { throw 'unsafe host parent' }
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $name = [System.IO.Path]::GetFileName($target)
    $tmp = Join-Path $parent ('.' + $name + '.' + [System.IO.Path]::GetRandomFileName() + '.tmp')
    try {
        [System.IO.File]::WriteAllText($tmp, $jsonText, [System.Text.UTF8Encoding]::new($false))
        Move-Item -Force -LiteralPath $tmp -Destination $target -ErrorAction Stop
    } catch {
        Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath $tmp
        throw
    }
}

$winHelperNames = @(
    'ConvertTo-WinCleanPath', 'Test-WinNoReparse', 'Test-WinEntryExists', 'Get-WinSubstMap',
    'Resolve-WinCanonicalPath', 'Test-WinTreeOverlap', 'Test-WinOverlapsAny',
    'Read-WinStrictJson', 'Get-WinForbiddenRoots', 'Get-WinFiniteNum', 'Write-WinHostJson'
)
$winHelperDefs = ($winHelperNames | ForEach-Object {
    $rawDef = ((Get-Item -LiteralPath "Function:$_").Definition -replace '(?m)^[ \t]+', '').Trim()
    "function $_ {`n$rawDef`n}"
}) -join "`n"
if ($winHelperDefs.Contains('"')) {
    Write-Host "internal error: host-care helper contains a disallowed double quote"
    exit 2
}

$scriptBlock = @"
`$env:BRAIN_VAULT = '$VaultPathQuoted'
$appDataLine
$identityLine
# One log per task: tasks that catch up together must not share one open log file.
`$log = '$LogDirQuoted\brief-' + '$TaskNameQuoted-' + (Get-Date -Format 'yyyy-MM-dd') + '.log'
`$rec = '$recordQuoted'
`$busy = '$busyRecordQuoted'
`$regRec = '$registrationQuoted'
`$careDir = '$careDirQuoted'
`$hostComp = '$hostCompQuoted'
`$hostReg = '$hostRegQuoted'
`$hostBusy = '$hostBusyQuoted'
`$hostHome = '$hostHomeQuoted'
`$hostHandoff = '$hostHandoffQuoted'
# Rotate logs older than 30 days
Get-ChildItem '$LogDirQuoted\brief-*.log' | Where-Object { `$_.LastWriteTime -lt (Get-Date).AddDays(-30) } | Remove-Item -Force
`$start = [DateTimeOffset]::UtcNow
`$startEp = `$start.ToUnixTimeSeconds()
# Throttle reads ONLY host-owned completion and enrollment records off ALL mounted workspaces,
# using the shared strict RFC-8259 duplicate-key JSON parser and canonical reparse-point resolver.
$winHelperDefs
`$careSafe = `$false
`$handoffSafe = `$false
`$substMap = Get-WinSubstMap
`$rootRes = Get-WinForbiddenRoots '$VaultPathQuoted' `$hostHome `$substMap
if (`$null -ne `$rootRes -and `$rootRes.ok) {
  [string[]]`$forbiddenRoots = `$rootRes.roots
  `$careSafe = (Test-WinNoReparse `$careDir) -and (Test-WinNoReparse `$hostComp) -and (Test-WinNoReparse `$hostReg) -and (Test-WinNoReparse `$hostBusy) -and (-not (Test-WinOverlapsAny `$careDir `$forbiddenRoots `$substMap))
  `$handoffSafe = (Test-WinNoReparse `$hostHandoff) -and (-not (Test-WinOverlapsAny `$hostHandoff `$forbiddenRoots `$substMap))
}
if (`$careSafe -and (Test-WinEntryExists `$hostComp)) {
  `$age = -1
  try {
    `$cdoc = Read-WinStrictJson `$hostComp `$true
    if (`$null -ne `$cdoc) {
      `$cst = ''
      if (`$cdoc.status -is [string]) { `$cst = `$cdoc.status }
      `$crc = `$cdoc.exit_code
      `$isOk = (`$cst -ceq 'completed') -and (`$null -ne `$crc) -and (-not (`$crc -is [bool])) -and (-not (`$crc -is [string])) -and ([int]`$crc -eq 0)
      `$lastNum = Get-WinFiniteNum `$cdoc.started_epoch
      if (`$null -eq `$lastNum -or `$lastNum -lt 0 -or `$lastNum -gt (`$startEp + 300)) { `$isOk = `$false }
      `$finPrev = `$lastNum
      if (`$null -ne `$cdoc.PSObject.Properties['finished_epoch']) { `$finPrev = Get-WinFiniteNum `$cdoc.finished_epoch }
      if (`$null -eq `$finPrev -or `$null -eq `$lastNum -or `$finPrev -lt `$lastNum -or `$finPrev -gt (`$startEp + 300)) { `$isOk = `$false }
      `$last = -1
      if (`$isOk) { `$last = [int64][math]::Floor(`$lastNum) }
      `$reg = 0
      if (Test-WinEntryExists `$hostReg) {
        `$rdoc = Read-WinStrictJson `$hostReg `$true
        if (`$null -eq `$rdoc) { `$isOk = `$false }
        elseif (`$null -ne `$rdoc.PSObject.Properties['registered_epoch']) {
          `$reNum = Get-WinFiniteNum `$rdoc.registered_epoch
          if (`$null -eq `$reNum -or `$reNum -lt 0) { `$isOk = `$false }
          else { `$reg = [int64][math]::Floor(`$reNum) }
        }
      }
      `$bypassHandoff = `$false
      if (Test-WinEntryExists `$hostHandoff) {
        if (-not `$handoffSafe) { `$bypassHandoff = `$true }
        else {
          `$hdoc = Read-WinStrictJson `$hostHandoff `$true
          if (`$null -eq `$hdoc) { `$bypassHandoff = `$true }
          elseif ([string]`$hdoc.state -ceq 'claimed') { `$bypassHandoff = `$true }
          elseif ([string]`$hdoc.state -ceq 'applied') {
            `$apNum = Get-WinFiniteNum `$hdoc.applied_epoch
            if (`$null -eq `$apNum -or `$null -eq `$finPrev -or `$finPrev -lt `$apNum) { `$bypassHandoff = `$true }
          }
        }
      }
      if (`$isOk -and (-not `$bypassHandoff)) { if (`$last -ge `$reg) { `$age = `$startEp - `$last } }
    }
  } catch { `$age = -1 }
  if (`$age -ge 0 -and `$age -lt 3000) { '=== brain-nightly: last host-verified success started ' + `$age + 's ago, nothing to do ===' | Out-File -Append -FilePath `$log; exit 75 }
}
function Write-WinFailureReceipt([int]`$exitCode) {
  if (-not `$careSafe) { return }
  try {
    `$prevOk = `$null
    if (Test-WinEntryExists `$hostComp) {
      `$pdoc = Read-WinStrictJson `$hostComp `$true
      if (`$null -ne `$pdoc) {
        `$prc = `$pdoc.exit_code
        if (([string]`$pdoc.status -ceq 'completed') -and (`$null -ne `$prc) -and (-not (`$prc -is [bool])) -and (-not (`$prc -is [string])) -and ([int]`$prc -eq 0)) {
          `$prevOk = `$pdoc.started_epoch
          if (`$null -ne `$pdoc.finished_epoch) { `$prevOk = `$pdoc.finished_epoch }
        } elseif (`$null -ne `$pdoc.last_completed_epoch) { `$prevOk = `$pdoc.last_completed_epoch }
      }
    }
    `$nowFail = [DateTimeOffset]::UtcNow
    `$fpay = [ordered]@{ started_at = `$start.ToString('yyyy-MM-ddTHH:mm:ssZ'); started_epoch = `$startEp; finished_at = `$nowFail.ToString('yyyy-MM-ddTHH:mm:ssZ'); finished_epoch = `$nowFail.ToUnixTimeSeconds(); status = 'failed'; exit_code = `$exitCode; trigger = 'scheduled' }
    if (`$null -ne `$prevOk) { `$fpay.last_completed_epoch = `$prevOk }
    Write-WinHostJson `$hostComp (`$fpay | ConvertTo-Json -Compress)
  } catch {}
}
'=== brain-daily-brief / brain-nightly ' + `$start.ToString('yyyy-MM-ddTHH:mm:ssZ') + ' ===' | Out-File -Append -FilePath `$log
# Opt in to the unattended engine update here only, as brain-brief.sh does (ADR-0005 Ruling 6):
# an attested release, with a kept copy of the working engine to switch back to.
`$env:BRAIN_AUTO_UPDATE = '1'
# An earlier command (subst.exe) leaves 0 here, and an engine that never starts sets nothing.
`$global:LASTEXITCODE = `$null
`$out = $EngineCall maintain --json 2>> `$log
`$code = `$LASTEXITCODE
# No exit code means the engine never started (missing, broken or blocked).
if (`$null -eq `$code) { `$code = 127 }
`$out | Out-File -Append -FilePath `$log
if (`$code -ne 0) {
  '=== brain-nightly: engine exit ' + `$code + ', no success recorded ===' | Out-File -Append -FilePath `$log
  Write-WinFailureReceipt ([int]`$code)
  exit `$code
}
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
    if (`$careSafe) { try { Write-WinHostJson `$hostBusy ([ordered]@{ epoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); consecutive_skips = `$r.consecutive_skips } | ConvertTo-Json -Compress) } catch {} }
  } elseif (`$result -eq 'failed') {
    Write-WinFailureReceipt 70
  }
  if (`$result -eq 'busy' -or `$result -eq 'skipped') { exit 75 }
  exit 70
}
# Atomic, and loud: a record that cannot be written fails the task (74).
try {
  `$fin = [DateTimeOffset]::UtcNow
  [ordered]@{ started_at = `$start.ToString('yyyy-MM-ddTHH:mm:ssZ'); started_epoch = `$startEp; finished_at = `$fin.ToString('yyyy-MM-ddTHH:mm:ssZ') } | ConvertTo-Json -Compress | Set-Content -LiteralPath (`$rec + '.tmp') -Encoding Ascii -ErrorAction Stop
  Move-Item -Force -LiteralPath (`$rec + '.tmp') -Destination `$rec -ErrorAction Stop
  if (-not `$careSafe) { throw 'unsafe care dir' }
  `$okPay = [ordered]@{ started_at = `$start.ToString('yyyy-MM-ddTHH:mm:ssZ'); started_epoch = `$startEp; finished_at = `$fin.ToString('yyyy-MM-ddTHH:mm:ssZ'); finished_epoch = `$fin.ToUnixTimeSeconds(); status = 'completed'; exit_code = 0; trigger = 'scheduled'; last_completed_epoch = `$fin.ToUnixTimeSeconds() }
  Write-WinHostJson `$hostComp (`$okPay | ConvertTo-Json -Compress)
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

function Test-ScheduledTaskPaused($TaskObj) {
    if ($null -eq $TaskObj) { return $true }
    if ([string]$TaskObj.State -eq 'Disabled') { return $true }
    if (-not $TaskObj.Settings -or ($TaskObj.Settings.Enabled -ne $true)) { return $true }
    $trigs = @($TaskObj.Triggers)
    if ($trigs.Count -eq 0) { return $true }
    $enTrigs = @($trigs | Where-Object { $_.Enabled -eq $true })
    $disTrigs = @($trigs | Where-Object { $_.Enabled -eq $false })
    if (($enTrigs.Count -eq 0) -or ($disTrigs.Count -gt 0)) { return $true }
    return $false
}

$hostSubstMap = Get-WinSubstMap
$hostRootRes = Get-WinForbiddenRoots $VaultPath $hostHome $hostSubstMap

# A task that is already there keeps its first registration time, so running
# setup again never pushes the never-ran alert back.
$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$existed = $null -ne $existingTask
$priorXml = $null
if ($existed) {
    try { $priorXml = Export-ScheduledTask -TaskName $TaskName } catch { $priorXml = $null }
}
if ($env:BRAIN_CARE_REPAIR -eq '1') {
    if (-not $existed) {
        Write-Host "repair: task $TaskName is absent - refusing to reconstruct"
        exit 77
    }
    if (Test-ScheduledTaskPaused $existingTask) {
        Write-Host "repair: task $TaskName or its triggers are paused/off - keeping it off"
        exit 77
    }
    if ([string]::IsNullOrWhiteSpace($priorXml)) {
        Write-Host "repair: could not export prior XML for $TaskName - refusing to replace without backup"
        exit 1
    }
}

# Toggling BRAIN_CARE_MONITOR=on/off MUST NEVER re-enable or start a paused primary task.
$skipPrimary = ($env:BRAIN_CARE_REPAIR -ne '1') -and `
    (($env:BRAIN_CARE_MONITOR -eq 'on') -or ($env:BRAIN_CARE_MONITOR -eq 'off')) -and `
    $existed -and (Test-ScheduledTaskPaused $existingTask)

if (-not $skipPrimary) {
    $now = [DateTimeOffset]::UtcNow
    $hadReg = $false; $priorRegBytes = $null; $wroteReg = $false
    $hadHostReg = $false; $priorHostRegBytes = $null; $wroteHostReg = $false
    $hostCareSafe = ($null -ne $hostRootRes -and $hostRootRes.ok) -and (Test-WinNoReparse $careDir) -and (Test-WinNoReparse $hostReg) -and (-not (Test-WinOverlapsAny $careDir $hostRootRes.roots $hostSubstMap))
    if ((Test-Path -LiteralPath $registration) -and (Test-WinNoReparse $registration)) {
        try { $priorRegBytes = [System.IO.File]::ReadAllBytes($registration); $hadReg = $true } catch {}
    }
    if ($hostCareSafe -and (Test-Path -LiteralPath $hostReg)) {
        try { $priorHostRegBytes = [System.IO.File]::ReadAllBytes($hostReg); $hadHostReg = $true } catch {}
    }
    try {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
            -Settings $settings -RunLevel Limited -Force | Out-Null

        # The hourly trigger starts at the next whole hour; run once now so the first
        # run (and any first-run failure) shows within minutes, not up to an hour later.
        # Record registration and host enrollment ONLY after activation succeeds.
        Start-ScheduledTask -TaskName $TaskName

        # When this vault's task was registered: `brain alerts` reports a task with no
        # successful run two hours after it (src/brain/alerts/scheduled.py).
        if (-not ($existed -and (Test-Path -LiteralPath $registration))) {
            $regPayload = [ordered]@{ registered_at = $now.ToString('yyyy-MM-ddTHH:mm:ssZ'); registered_epoch = $now.ToUnixTimeSeconds(); label = $TaskName; status = 'enrolled' } | ConvertTo-Json -Compress
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $registration) | Out-Null
            if (Test-WinNoReparse $registration) {
                $regTmp = $registration + '.' + [System.IO.Path]::GetRandomFileName() + '.tmp'
                try {
                    [System.IO.File]::WriteAllText($regTmp, $regPayload, [System.Text.UTF8Encoding]::new($false))
                    Move-Item -Force -LiteralPath $regTmp -Destination $registration -ErrorAction Stop
                    $wroteReg = $true
                } catch {
                    Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath $regTmp
                    throw
                }
            }
            if ($hostCareSafe) {
                Write-WinHostJson $hostReg $regPayload
                $wroteHostReg = $true
            }
        }
    } catch {
        if ($wroteHostReg -and $hostCareSafe -and (Test-WinNoReparse $hostReg)) {
            try {
                if ($hadHostReg -and $null -ne $priorHostRegBytes) {
                    $hTmp = $hostReg + '.restore.' + [System.IO.Path]::GetRandomFileName() + '.tmp'
                    try { [System.IO.File]::WriteAllBytes($hTmp, $priorHostRegBytes); Move-Item -Force -LiteralPath $hTmp -Destination $hostReg -ErrorAction Stop }
                    catch { Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath $hTmp }
                } elseif (-not $hadHostReg) {
                    Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath $hostReg
                }
            } catch {}
        }
        if ($wroteReg -and (Test-WinNoReparse $registration)) {
            try {
                if ($hadReg -and $null -ne $priorRegBytes) {
                    $rTmp = $registration + '.restore.' + [System.IO.Path]::GetRandomFileName() + '.tmp'
                    try { [System.IO.File]::WriteAllBytes($rTmp, $priorRegBytes); Move-Item -Force -LiteralPath $rTmp -Destination $registration -ErrorAction Stop }
                    catch { Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath $rTmp }
                } elseif (-not $hadReg) {
                    Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath $registration
                }
            } catch {}
        }
        if ($existed -and $priorXml) {
            try { Register-ScheduledTask -TaskName $TaskName -Xml $priorXml -Force | Out-Null } catch {}
        } elseif (-not $existed) {
            try { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue } catch {}
        }
        throw
    }
} else {
    Write-Host "primary: task $TaskName is paused/disabled - leaving untouched while updating monitor consent"
}

if ($env:BRAIN_CARE_REPAIR -eq '1') {
    Write-Host "Repaired: $TaskName"
    exit 0
}

# Opt-in independent care monitor (brain-care-monitor, host budget = 3).
# Fresh BRAIN_CARE_MONITOR=on installs or enables it; an implicit reinstall with
# a retained marker only refreshes an already-present, non-paused task.
$brainiacHome = $hostHome
$careEnroll = Join-Path $brainiacHome 'care-monitor-enrolled'
if ($env:BRAIN_CARE_MONITOR -eq 'on') {
    if ($null -eq $hostRootRes -or (-not $hostRootRes.ok) -or (-not (Test-WinNoReparse $careEnroll))) {
        Write-Host "error: unsafe BRAINIAC_HOME or invalid workspaces.json - refusing care monitor enrollment"
        exit 2
    }
    New-Item -ItemType Directory -Force -Path $brainiacHome | Out-Null
    Set-Content -LiteralPath $careEnroll -Value '' -Encoding Ascii
} elseif ($env:BRAIN_CARE_MONITOR -eq 'off') {
    if (Test-WinNoReparse $brainiacHome) {
        Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath $careEnroll
    }
    $existingCare = Get-ScheduledTask -TaskName 'brain-care-monitor' -ErrorAction SilentlyContinue
    if ($existingCare) {
        Unregister-ScheduledTask -TaskName 'brain-care-monitor' -Confirm:$false
    }
}
$careScript = Join-Path $PSScriptRoot 'brainiac-care-check.py'
if ((Test-Path -LiteralPath $careEnroll -PathType Leaf) -and (Test-WinNoReparse $careEnroll) -and ($env:BRAIN_CARE_MONITOR -ne 'off') -and (Test-Path -LiteralPath $careScript -PathType Leaf)) {
    $careExisting = Get-ScheduledTask -TaskName 'brain-care-monitor' -ErrorAction SilentlyContinue
    $careShouldApply = ($env:BRAIN_CARE_MONITOR -eq 'on') -or (($null -ne $careExisting) -and (-not (Test-ScheduledTaskPaused $careExisting)))
    if ($careShouldApply -and ($null -ne $hostRootRes) -and $hostRootRes.ok) {
        $pyRootList = [System.Collections.ArrayList]::new()
        foreach ($rr in @($hostRootRes.roots)) { [void]$pyRootList.Add($rr) }
        foreach ($extraRoot in @($brainiacHome, (Join-Path $env:USERPROFILE '.brainiac'), $env:VIRTUAL_ENV)) {
            if ($extraRoot -and (ConvertTo-WinCleanPath $extraRoot)) { [void]$pyRootList.Add($extraRoot) }
        }
        foreach ($engCand in @($engineFile, $enginePy)) {
            if ($engCand) {
                $ed = Split-Path -Parent $engCand
                if ($ed -and (ConvertTo-WinCleanPath $ed)) {
                    [void]$pyRootList.Add($ed)
                    $epDir = Split-Path -Parent $ed
                    if ($epDir -and (ConvertTo-WinCleanPath $epDir)) { [void]$pyRootList.Add($epDir) }
                }
            }
        }
        [string[]]$forbiddenPyRoots = [string[]]$pyRootList.ToArray([string])
        $sysPyPath = $null
        foreach ($candCmd in @(Get-Command python -All -ErrorAction SilentlyContinue)) {
            $src = $candCmd.Source
            if (-not $src -or (Test-UnsafeTaskText $src) -or (-not (Test-WinNoReparse $src))) { continue }
            if ($src -match '(?i)\\Microsoft\\WindowsApps\\') { continue }
            $candDir = Split-Path -Parent $src
            $candParent = Split-Path -Parent $candDir
            if ((Test-Path -LiteralPath (Join-Path $candDir 'pyvenv.cfg')) -or ($candParent -and (Test-Path -LiteralPath (Join-Path $candParent 'pyvenv.cfg')))) { continue }
            if (Test-WinOverlapsAny $src $forbiddenPyRoots $hostSubstMap) { continue }
            $sysPyPath = $src
            break
        }
        if ($sysPyPath -and (-not (Test-UnsafeTaskText $careScript))) {
            # Windows Scheduled Tasks do not carry an EnvironmentVariables map; launch via
            # powershell.exe so BRAINIAC_HOME, BRAIN_APP_DATA_DIR, BRAIN_LOG_DIR, and
            # BRAIN_NO_AUTO_UPDATE propagate and single quotes are parsed by PowerShell
            # (never passed as literal apostrophes to python.exe).
            $careEnvLines = @(
                ('$env:BRAINIAC_HOME = ''' + $brainiacHome.Replace("'", "''") + "'"),
                ('$env:BRAIN_LOG_DIR = ''' + $LogDir.Replace("'", "''") + "'")
            )
            if ($appData) { $careEnvLines += ('$env:BRAIN_APP_DATA_DIR = ''' + $appData.Replace("'", "''") + "'") }
            if ($noAuto) { $careEnvLines += ('$env:BRAIN_NO_AUTO_UPDATE = ''' + $noAuto.Replace("'", "''") + "'") }
            if ($engineFile -and (-not (Test-UnsafeTaskText $engineFile))) {
                $careEnvLines += ('$env:BRAIN_BIN = ''' + $engineFile.Replace("'", "''") + "'")
            }
            $sysPyQuoted = $sysPyPath.Replace("'", "''")
            $careScriptQuoted = $careScript.Replace("'", "''")
            $careBlock = ($careEnvLines -join "`n") + "`n`$global:LASTEXITCODE = `$null`n& '$sysPyQuoted' -I '$careScriptQuoted' --trigger scheduled --consume-handoff --json`nif (`$null -eq `$LASTEXITCODE) { exit 127 }`nexit `$LASTEXITCODE"
            $careAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NonInteractive -WindowStyle Hidden -Command `"$careBlock`""
            $careTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 15)
            $priorCareXml = $null
            if ($careExisting) {
                try { $priorCareXml = Export-ScheduledTask -TaskName 'brain-care-monitor' } catch { $priorCareXml = $null }
                if ([string]::IsNullOrWhiteSpace($priorCareXml)) {
                    Write-Host "care: could not export prior XML for brain-care-monitor - refusing to replace without backup"
                    exit 1
                }
            }
            try {
                Register-ScheduledTask -TaskName 'brain-care-monitor' -Action $careAction -Trigger $careTrigger -Settings $settings -RunLevel Limited -Force | Out-Null
            } catch {
                if ($priorCareXml) {
                    try { Register-ScheduledTask -TaskName 'brain-care-monitor' -Xml $priorCareXml -Force | Out-Null } catch {}
                } elseif (-not $careExisting) {
                    try { Unregister-ScheduledTask -TaskName 'brain-care-monitor' -Confirm:$false -ErrorAction SilentlyContinue } catch {}
                }
                throw
            }
        }
    }
}

Write-Host "Installed: $TaskName (hourly umbrella)"
Write-Host "  Logs:      $LogDir\brief-$TaskName-YYYY-MM-DD.log"
Write-Host "  Status:    Get-ScheduledTask -TaskName '$TaskNameQuoted'"
Write-Host "  Run now:   Start-ScheduledTask -TaskName '$TaskNameQuoted'"
Write-Host "  Uninstall: Unregister-ScheduledTask -TaskName '$TaskNameQuoted' -Confirm:`$false"
Write-Host "             then delete $VaultPath\.brain\scheduled-*.json"
