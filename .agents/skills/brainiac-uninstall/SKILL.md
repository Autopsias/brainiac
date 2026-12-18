---
name: brainiac-uninstall
description: Removal path for a Brainiac host install — remove this vault's scheduled task (macOS launchd, Linux systemd user timer or Windows scheduled task), keep the shared engine while another vault uses it, CHANNEL-AWARE engine removal (uv tool uninstall / pipx uninstall / pip uninstall / the legacy ~/.brainiac/venv), and drop this host's registry entries. Idempotent and safe to re-run if a piece is already gone. Use when the user says "uninstall brainiac", "/brainiac-uninstall", "remove brainiac", or "deregister this vault".
---

# /brainiac-uninstall

Tears down what `/brainiac-install` / `/brainiac-update` persist on **this
host** — nothing else. Safe to re-run: every step checks "already gone?"
before acting.

**NEVER touches:** any vault content, `raw/`, `brain/` notes, the overlay
(`vault/overlay/`), the audit chain, or the **signing key**. This removes
the framework's runtime, not the data. The `~/brainiac` clone and the
`brainiac-manager` plugin itself are left in place — reported as manual
follow-ups, never deleted here (this is a pre-existing checkout the skill
did not create; no unattended `rm -rf` on it).

"Vault content" explicitly includes every ADR-0003 state surface, none of
which any step below reads or writes: `<vault>/.brain/memory/` (session
memory), `<vault>/.brain/maintain-state.json` + `<vault>/.brain/maintain.lock`
(the maintain heartbeat/lock), `<vault>/.brain/brief/` (rendered brief/digest
HTML), `<vault>/.brain/graph/` (graphify build output), `<vault>/inbox/`
+ `inbox/_quarantine/` (the ingestion drop zone), and
`<vault>/.brain/memory/recommendations-open.jsonl` /
`recommendations-log.md`. None of these are ever deleted, moved, or read by
this skill — only `~/.brainiac/` (host-global) and this vault's scheduled job
are in scope.

## Modes

- `/brainiac-uninstall` (no args) — full teardown: every registry entry this
  host owns.
- A single vault: ask "which vault?" if not already clear from context, then
  scope every step below to just that entry.

## Step 1 — enumerate what this host owns

Run with the installed engine's interpreter (`ENGINE_PY`, the `brain` launcher's first line, as in Step 3):

```python
from brain.setup.workspaces import list_entries
import socket, platform

this_host = socket.gethostname()
this_arch = platform.machine()
owned = [e for e in list_entries() if e["host"] == this_host and e["arch"] == this_arch]
```

If `owned` is empty, report "nothing registered for this host — checking
for orphaned launchd labels / systemd timers / venv anyway" and continue (idempotent: a
partial prior failure can leave a venv or a plist without a registry entry).

## Step 2 — the scheduled task (PER-VAULT, macOS, Linux or Windows)

Each registered vault owns its OWN scheduled job, named from the 8-hex
per-vault slug `<id>` (sha256 of the resolved vault path, first 8): macOS
launchd label `com.brainiac.nightly.<id>` (`scripts/install-brief-mac.sh`),
Linux systemd user timer + service `brainiac-nightly-<id>`
(`scripts/install-brief-linux.sh`), Windows task `brain-daily-brief-<id>`.
Removing one vault removes only that vault's job — **other vaults are
unaffected**.

Every block below is complete on its own and runs itself through `bash`
(`bash <<'SH'`), so it behaves the same from zsh, the macOS default shell.
Paste each whole block, with `VAULT` set to the vault being removed (full
teardown: repeat Steps 2 and 3 for every vault in `owned`). A block removes
or reports `removed` only on an explicit answer from the service manager; a
failed query, or one it cannot read, exits non-zero with a `❌` line. Report
that line, never `✅`.

macOS (removes this vault's job and the pre-0.9.0 legacy shared plist):

```
bash <<'SH'
# remove-job-macos
VAULT="<vault-being-removed>"
[ -n "$VAULT" ] || { echo "❌ no vault path given — nothing removed"; exit 1; }
REAL="$(python3 -c 'import os,sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$VAULT")" || { echo "❌ cannot resolve '$VAULT' — nothing removed"; exit 1; }
ID="$(printf '%s' "$REAL" | shasum -a 256 | cut -c1-8)"
printf '%s' "$ID" | grep -Eq '^[0-9a-f]{8}$' || { echo "❌ no vault id for '$VAULT' — nothing removed"; exit 1; }
D="gui/$(id -u)"
launchctl print "$D" >/dev/null 2>&1 || { echo "❌ launchctl does not answer for $D: run this as the vault's user in a login session — nothing removed"; exit 1; }
for L in "com.brainiac.nightly.$ID" com.profile-a-brain.daily-brief; do  # this vault's job + the pre-0.9.0 shared plist
  launchctl bootout "$D/$L" >/dev/null 2>&1 || true  # absent is fine: the checks decide
  rm -f "$HOME/Library/LaunchAgents/$L.plist"
done
LIST="$(launchctl print "$D" 2>/dev/null)" || { echo "❌ launchctl stopped answering — cannot prove removal"; exit 1; }
printf '%s\n' "$LIST" | grep -q 'services = {' || { echo "❌ launchctl lists no services for $D — cannot prove removal"; exit 1; }
for L in "com.brainiac.nightly.$ID" com.profile-a-brain.daily-brief; do
  if printf '%s\n' "$LIST" | grep -v '=>' | grep -qwF "$L" || launchctl print "$D/$L" >/dev/null 2>&1 || [ -e "$HOME/Library/LaunchAgents/$L.plist" ]; then
    echo "❌ $L is still loaded or its plist is still there"; exit 1
  fi
done
echo "✅ removed: com.brainiac.nightly.$ID and the legacy job (not loaded, plists gone)"
SH
```

Linux (removes the timer, the service and the timer's catch-up stamp). An
unreachable user manager (`su`/`sudo` without a login session) is a failure:
the block then removes nothing:

```
bash <<'SH'
# remove-job-linux
VAULT="<vault-being-removed>"
[ -n "$VAULT" ] || { echo "❌ no vault path given — nothing removed"; exit 1; }
REAL="$(python3 -c 'import os,sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$VAULT")" || { echo "❌ cannot resolve '$VAULT' — nothing removed"; exit 1; }
ID="$(printf '%s' "$REAL" | sha256sum | cut -c1-8)"
printf '%s' "$ID" | grep -Eq '^[0-9a-f]{8}$' || { echo "❌ no vault id for '$VAULT' — nothing removed"; exit 1; }
UNIT="brainiac-nightly-$ID"
UDIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
STAMP="${XDG_DATA_HOME:-$HOME/.local/share}/systemd/timers/stamp-$UNIT.timer"
systemctl --user show-environment >/dev/null 2>&1 || { echo "❌ systemctl --user does not answer: run this as the vault's user in a login session — nothing removed"; exit 1; }
systemctl --user disable --now "$UNIT.timer" >/dev/null 2>&1 || true  # absent is fine: the checks decide
systemctl --user stop "$UNIT.service" >/dev/null 2>&1 || true
rm -f "$UDIR/$UNIT.timer" "$UDIR/$UNIT.service" "$STAMP"
systemctl --user daemon-reload || { echo "❌ systemctl --user daemon-reload failed"; exit 1; }
systemctl --user reset-failed "$UNIT.service" >/dev/null 2>&1 || true
for u in "$UNIT.timer" "$UNIT.service"; do  # gone only on an explicit answer
  ST="$(systemctl --user show -p LoadState -p ActiveState "$u")" || { echo "❌ systemctl --user show $u failed — cannot prove removal"; exit 1; }
  if ! printf '%s\n' "$ST" | grep -qx 'LoadState=not-found' || ! printf '%s\n' "$ST" | grep -qx 'ActiveState=inactive'; then
    echo "❌ $u is still loaded or active: $(printf '%s' "$ST" | tr '\n' ' ')"; exit 1
  fi
done
for f in "$UDIR/$UNIT.timer" "$UDIR/$UNIT.service" "$STAMP"; do [ ! -e "$f" ] || { echo "❌ $f is still there"; exit 1; }; done
echo "✅ removed: $UNIT.timer, $UNIT.service and stamp (not loaded, inactive, files gone)"
SH
```

Windows (Windows PowerShell; stops and removes this vault's task: the name the
registrar recorded in `.brain\scheduled-registration.json`, the default
`brain-daily-brief-<id>`, or any other name, but only when the task's action sets
`BRAIN_VAULT` to this vault's whole path; a named task whose action names another
vault, or any task whose action sets `BRAIN_VAULT` to a relative path, stops the block
with nothing removed; a task that will not stop, or still runs after its stop, stops the
block before it is removed; then the vault's `scheduled-*.json` records, by literal path).
It reports `removed` only when the task list answers and no task for this vault remains:

```
# remove-job-windows
$Vault = '<vault-being-removed>'
if (-not $Vault) { 'FAILED: no vault path given - nothing removed'; exit 1 }
$Real = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $Vault -ErrorAction Stop).Path).TrimEnd('\')
$Sha = [Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($Real))
$Names = @('brain-daily-brief-' + ((($Sha | ForEach-Object { $_.ToString('x2') }) -join '').Substring(0, 8)))
# The registrar records the name it really used (-TaskName can override it): read it first.
$RegRec = Join-Path $Real '.brain\scheduled-registration.json'
if (Test-Path -LiteralPath $RegRec) {
  try { $Label = (Get-Content -Raw -LiteralPath $RegRec -ErrorAction Stop | ConvertFrom-Json).label }
  catch { "FAILED: cannot read $RegRec - nothing removed: $_"; exit 1 }
  if ($Label) { $Names = @([string]$Label) + $Names }
}
# A task is this vault's only when its action sets BRAIN_VAULT to this whole, normalized path.
# A name alone (default or recorded) never proves it: a copied vault can hold another's record.
function Get-ActionVault($T) {
  $A = ($T.Actions | ForEach-Object { $_.Arguments }) -join "`n"
  if ($A -match "\`$env:BRAIN_VAULT = '((?:[^']|'')*)'") {
    try { return [IO.Path]::GetFullPath($Matches[1].Replace("''", "'")).TrimEnd('\') } catch { }
  }
  $null
}
function Get-VaultTasks {
  @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object {
      [string]::Equals((Get-ActionVault $_), $Real, [StringComparison]::OrdinalIgnoreCase) })
}
# An old task can set BRAIN_VAULT to a relative path: it resolves against an unknown folder,
# so no one can tell whose vault it serves. Stop rather than leave it running.
function Get-RelativeTasks {
  @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object {
      $A = ($_.Actions | ForEach-Object { $_.Arguments }) -join "`n"
      $A -match "\`$env:BRAIN_VAULT = '((?:[^']|'')*)'" -and $Matches[1] -notmatch '^([A-Za-z]:[\\/]|\\\\)' })
}
try {
  $Relative = @(Get-RelativeTasks | ForEach-Object { $_.TaskName })
  $Found = Get-VaultTasks
  $Mine = @($Found | ForEach-Object { $_.TaskName })
  $Unproven = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop |
    Where-Object { $_.TaskName -in $Names -and $_.TaskName -notin $Mine } | ForEach-Object { $_.TaskName })
} catch { "FAILED: the task list does not answer - nothing removed: $_"; exit 1 }
if ($Relative.Count) { "FAILED: task $($Relative -join ', ') sets BRAIN_VAULT to a relative path - cannot tell which vault it serves; re-run the installer for its vault or remove it by hand - nothing removed"; exit 1 }
if ($Unproven.Count) { "FAILED: task $($Unproven -join ', ') has this vault's name but its action does not name this vault - ownership not proven, nothing removed"; exit 1 }
foreach ($T in $Found) {
  # A running instance must end before the task goes: a failed stop or a live instance stops here.
  try { Stop-ScheduledTask -TaskName $T.TaskName -ErrorAction Stop }
  catch { "FAILED: cannot stop task $($T.TaskName) - not removed: $_"; exit 1 }
  $Wait = 0
  while ((Get-ScheduledTask -TaskName $T.TaskName -ErrorAction Stop).State -eq 'Running' -and $Wait -lt 30) { Start-Sleep -Seconds 1; $Wait++ }
  if ((Get-ScheduledTask -TaskName $T.TaskName -ErrorAction Stop).State -eq 'Running') {
    "FAILED: task $($T.TaskName) is still running after stop - not removed"; exit 1 }
  Unregister-ScheduledTask -TaskName $T.TaskName -Confirm:$false -ErrorAction SilentlyContinue  # the check decides
}
try { $Left = Get-VaultTasks } catch { "FAILED: the task list does not answer - cannot prove removal: $_"; exit 1 }
if ($Left.Count) { "FAILED: still registered for this vault: $(($Left | ForEach-Object { $_.TaskName }) -join ', ')"; exit 1 }
# Literal paths only: a vault path with [ ] must never match a neighbour's records.
try {
  Get-ChildItem -LiteralPath (Join-Path $Real '.brain') -Filter 'scheduled-*.json' -File -ErrorAction SilentlyContinue |
    ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction Stop }
} catch { "FAILED: task removed but its records remain: $_"; exit 1 }
$Task = (@($Found | ForEach-Object { $_.TaskName }) + $Names)[0]
"removed: $Task"
```

## Step 3 — drop this vault's registry entry (BEFORE the engine goes)

Run this while the engine is still installed: it imports the registry helpers
from the engine (`brain.setup.workspaces`) with the engine's own interpreter
(read from the `brain` launcher's first line), through the flock — never
hand-edit the JSON. Only rows with a non-empty path that resolves to this
vault are dropped. It prints how many vaults this host still has registered:

```
bash <<'SH'
# drop-registry-row
VAULT="<vault-being-removed>"
ENGINE_PY="$(head -n 1 "$(command -v brain)" 2>/dev/null | sed 's/^#!//')"
[ -n "$ENGINE_PY" ] && [ -x "$ENGINE_PY" ] || { echo "❌ cannot find the engine's interpreter — registry not changed (if brain is already gone: registry: engine already absent)"; exit 1; }
"$ENGINE_PY" - "$VAULT" <<'PY' || { echo "❌ registry update failed — registry not changed; keep the engine"; exit 1; }
import os, platform, socket, sys
from brain.setup.workspaces import LOCK_PATH, REGISTRY_PATH, _load, _locked, _write_atomic
gone = os.path.realpath(os.path.expanduser(sys.argv[1]))
host, arch = socket.gethostname(), platform.machine()
mine = lambda e: e.get("host") == host and e.get("arch") == arch
paths = lambda e: {os.path.realpath(p) for p in (e.get("vault_path"), e.get("workspace_path")) if p}
with _locked(LOCK_PATH):
    data = _load(REGISTRY_PATH)
    data["entries"] = [e for e in data["entries"] if not (mine(e) and gone in paths(e))]
    _write_atomic(REGISTRY_PATH, data)
print("vaults still registered on this host:", sum(1 for e in data["entries"] if mine(e)))
PY
SH
```

(Full teardown: run it once per vault; the last run prints 0.)

## Step 4 — remove the engine only when no other vault uses it (channel-aware, PYP-04)

One block. It removes the engine only when this host has exactly 0
registered vaults AND exactly 0 Brainiac scheduled jobs left (a vault set up
by `brain init --full --apply` alone has a job but no registry row). Any
other count, or a registry or job folder it cannot read, keeps the engine:
report `✅ engine kept — <reason>`. Jobs are counted by Python, not shell globs. The channel is detected the way `brain
doctor`/`brain update` do — from the PATH-resolved `brain` binary, with its
links followed (uv tool and pipx link it from `~/.local/bin`) — and
removed with THAT channel's own uninstall of the PACKAGE `brainiac-cli`
(never the console command `brain`, never a blind `rm -rf`):

```
bash <<'SH'
# remove-engine
REMAINING="$(python3 - <<'PY'
import json, os, platform, socket
p = os.path.join(os.environ.get("BRAINIAC_HOME") or os.path.expanduser("~/.brainiac"), "workspaces.json")
try:
    rows = json.load(open(p))["entries"]
except FileNotFoundError:
    rows = []
print(sum(1 for e in rows if e.get("host") == socket.gethostname() and e.get("arch") == platform.machine()))
PY
)" || REMAINING=""
JOBS="$(python3 - <<'PY'
import os
home = os.path.expanduser("~")
places = ((os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "systemd", "user"), "brainiac-nightly-", ".timer"),
          (os.path.join(home, "Library", "LaunchAgents"), "com.brainiac.nightly.", ".plist"))
def names(d):
    try:
        return os.listdir(d)
    except FileNotFoundError:
        return []
print(sum(1 for d, a, b in places for f in names(d) if f.startswith(a) and f.endswith(b)))
PY
)" || JOBS=""
if [ "$REMAINING" != 0 ] || [ "$JOBS" != 0 ]; then
  echo "✅ engine kept — registered vaults: ${REMAINING:-unreadable registry}, scheduled jobs: ${JOBS:-unreadable job folders}"; exit 0
fi
B="$(command -v brain || true)"
R=""
[ -z "$B" ] || R="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$B")" || { echo "❌ cannot resolve $B — engine not removed"; exit 1; }
ENGINE_PY="$(head -n 1 "$B" 2>/dev/null | sed 's/^#!//')"
case "$R" in
  "") if [ -d "$HOME/.brainiac/venv" ]; then rm -rf "$HOME/.brainiac/venv" && CH="editable-checkout (~/.brainiac/venv)"; else CH="already absent"; fi ;;
  *.brainiac/venv*) rm -rf "$HOME/.brainiac/venv" && CH="editable-checkout (~/.brainiac/venv)" ;;
  */uv/tools/*) uv tool uninstall brainiac-cli && CH="uv tool" ;;
  */pipx/*) pipx uninstall brainiac-cli && CH="pipx" ;;
  *) "${ENGINE_PY:-python3}" -m pip uninstall -y brainiac-cli && CH="pip" ;;
esac
[ -n "${CH:-}" ] || { echo "❌ engine removal failed (brain: $B -> $R)"; exit 1; }
echo "✅ engine removed — channel: $CH"
SH
```

Windows: the same rule in PowerShell. It counts this host's registry rows and
every `brain-daily-brief*` task or task whose action sets `BRAIN_VAULT`, so a vault that has a task but no registry row
keeps the engine too:

```
# remove-engine-windows
$Home2 = $env:BRAINIAC_HOME
if (-not $Home2) { $Home2 = Join-Path $env:USERPROFILE '.brainiac' }
$RegFile = Join-Path $Home2 'workspaces.json'
try {
  $Rows = 0
  if (Test-Path -LiteralPath $RegFile) {
    $Data = Get-Content -Raw -LiteralPath $RegFile -ErrorAction Stop | ConvertFrom-Json
    # A row without host or arch is this host's (brain.setup.workspaces reads it so).
    $Rows = @($Data.entries | Where-Object { (-not $_.host -or $_.host -eq [Net.Dns]::GetHostName()) -and
                                            (-not $_.arch -or $_.arch -eq $env:PROCESSOR_ARCHITECTURE) }).Count
  }
  # Any task whose action sets BRAIN_VAULT is a Brainiac task, whatever its name (-TaskName overrides it).
  $Jobs = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Where-Object { $_.TaskName -like 'brain-daily-brief*' -or
              (($_.Actions | ForEach-Object { $_.Arguments }) -join "`n") -match '\$env:BRAIN_VAULT = ' }).Count
} catch { "engine kept - cannot read the registry or the task list: $_"; exit 0 }
if ($Rows -ne 0 -or $Jobs -ne 0) { "engine kept - registered vaults: $Rows, scheduled tasks: $Jobs"; exit 0 }
$B = Get-Command brain -ErrorAction SilentlyContinue
if (-not $B) { 'engine removed - channel: already absent'; exit 0 }
$Uv = (Get-Command uv -ErrorAction SilentlyContinue) -and ((& uv tool list) -match '^brainiac-cli ')
$Px = (-not $Uv) -and (Get-Command pipx -ErrorAction SilentlyContinue) -and ((& pipx list --short) -match '^brainiac-cli ')
if ($Uv) { & uv tool uninstall brainiac-cli; $Ch = 'uv tool' }
elseif ($Px) { & pipx uninstall brainiac-cli; $Ch = 'pipx' }
else { & py -m pip uninstall -y brainiac-cli; $Ch = 'pip' }
if ($LASTEXITCODE -ne 0) { "FAILED: engine removal failed (brain: $($B.Source))"; exit 1 }
"engine removed - channel: $Ch"
```

If `--purge-models` was explicitly requested, also:

```
rm -rf "$HOME/.brainiac/models"
```

Otherwise leave `models/` — it's a reusable download cache, not per-install
state. Report ✅/❌ (❌ only on an actual error — "already absent" is a
pass) with the detected channel named in the report line.

`~/.brainiac/` itself (the registry file, its lock, models and state) stays:
another vault's job can run from it even when the registry is empty. It is
listed under "left in place" in the report.

## Final report — mandatory template

```
Brainiac uninstall report
------------------------
✅/❌ scheduled task: removed | already absent — com.brainiac.nightly.<id> (macOS) or brainiac-nightly-<id>.timer/.service + stamp (Linux)
✅/❌ engine removed — channel: uv tool | pipx | pip --user | editable-checkout (~/.brainiac/venv) | already absent | kept (<N> other vault(s) use it)
✅/❌ registry entries dropped: <N> (host: <hostname>)
ℹ️  left in place (delete yourself if you want it gone):
    - <index dir>/cos-corpus/ — MNPI: up to 30 nights of real MAIL BODIES the
      COS runs read (see `brain status` -> cos.capture_corpus). The nightly
      aged it out at 30 days — but you just removed the nightly, so what is
      left stays at rest forever: keep it deliberately as replay evidence, or
      delete it deliberately.
    - ~/brainiac (the code clone)
    - ~/.brainiac/ (registry file, models, update state; the engine step above removed only the engine)
    - <vault_path> and its data — never touched
    - key files in <app-data base>/keys/ (audit signing and encryption keys; any
      old Keychain/Credential Manager entry too) — archive deliberately, don't delete blind
    - to remove the plugin itself: /plugin uninstall brainiac-manager
```

Re-running this skill after a successful teardown reports every step as
"already absent" — that's success, not an error.

<!-- SKILL_VERSION: 0.25.6 (generated by tools/package_clients.py — do not hand-edit) -->
