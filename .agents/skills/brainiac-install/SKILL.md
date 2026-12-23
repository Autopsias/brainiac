---
name: brainiac-install
description: One-command host install of Brainiac — install the `brain` CLI engine from PyPI (uv tool / pipx / pip --user, first success wins), verify search, register the nightly maintenance task, provision the audit signing key (idempotent), record the vault in the workspace registry, and print an explicit pass/fail report. Use when the user says "install brainiac", "/brainiac-install", or has just added the brainiac and wants the full host setup done in one shot.
---

# /brainiac-install

Runs the whole host install. Imperative steps — execute them in order, do not
ask permission between steps except where a human gate is named explicitly.

**You run every command.** The person types no terminal command; they only
answer questions. One case can still need a typed command (Step 3, the wire 6
`reload` line); say so plainly when it happens. If the person or the operating system denies access (a
permission prompt, a key store, a folder), stop that step, say what was not
done, and do not look for another way in.

**Channel:** the engine installs from **PyPI**
(`brainiac-cli` — import package + console command both stay `brain`), never
a clone, unless the user is a contributor or has no PyPI/network access. A
clone of `~/brainiac` is **dev/offline-only**, never the default path.

## Step 0 — sandbox self-check (route, don't silently degrade)

If this shell does not run directly on the user's own machine (e.g. you are
Cowork, a cloud/remote agent, or any ephemeral VM/sandbox) — do NOT run the
installer here; anything it puts on PATH gets wiped and never reaches the
user's real terminal. Route by what the user wants:

**They want a NEW vault (for Cowork or host use):** do NOT stage a sandbox
`provision-request` under `<workspace>/vault` — the sandbox drain can only
create a co-located vault inside the attached Cowork folder, which exposes
note bodies, overlay files, and `index.snapshot.sqlite` on the Cowork mount
(VULN-3385; see `docs/security/vuln-3385-risk-reduction.md`). Instead, tell
the user that creating a new relocated vault (`<vault>` outside `<workspace>`)
needs a host session or terminal: show the Consent list below and get a yes
before any host-side write, then run `/brainiac-install` on the host (in a
host terminal or host agent session) so `<vault>` is created outside the
attached Cowork workspace and wired to a separate `<workspace>`
(`~/CoworkWorkspaces/<vault-basename>`). Do NOT try to work around the missing
host steps from a sandbox (no key minting, no launchd, no registry writes).

**They want the FIRST Brainiac install on a machine with none:** say plainly
that this route needs a terminal, show the Consent list below and get a yes
before they run it, print exactly this block for the user to paste into their
own terminal, then wait for them to report back:

```
(
  d="$(mktemp -d)" && trap 'rm -rf "$d"' EXIT &&
  curl -fsSL https://raw.githubusercontent.com/Autopsias/brainiac/v0.28.2/install.sh -o "$d/install.sh" &&
  printf '%s  %s\n' '74347af8ea8684fd49d44688a6bd9d12103e43a61c6bacb60c9a7608254374f2' "$d/install.sh" | (if command -v shasum >/dev/null 2>&1; then shasum -a 256 -c -; else sha256sum -c -; fi) &&
  bash "$d/install.sh"
)
```

Cowork runtime staging into an EXISTING workspace remains
`/brainiac-cowork-setup` (host-side) — never conflate the two.

## Consent — one step, before the first write

First look, without writing: the operating system, `command -v brain`, whether
the folder already holds notes, and on macOS whether
`~/Library/LaunchAgents/com.brainiac.synthesis.plist` exists. Then ask for the
vault folder (default `~/brainiac-vault`) and show this list (the Cowork
workspace is a separate folder, default `~/CoworkWorkspaces/<vault-basename>`,
never an ancestor of the vault):

- **What gets installed:** the engine (Python packages from PyPI) and the
  search model, a download of about 563 MB.
- **What gets written:** `<vault>` (the vault itself) and `<workspace>` (the
  separate Cowork workspace runtime — zero note bodies, zero overlay files,
  zero snapshot database); an audit signing key file;
  `~/.brainiac/workspaces.json`; a `brainiac-<vault-basename>` server in the
  Claude Desktop config; a session-start hook in `~/.claude`; the client
  settings of Step 9 (`CLAUDE.md`, `AGENTS.md` or `.gemini/settings.json` in
  `<vault>`, and for Claude Code the `brainiac-kernel` plugin).
- **Scheduled jobs:** an hourly maintenance task (`com.brainiac.nightly.<id>`,
  on Windows `brain-daily-brief-<id>`) and, on macOS, a weekly synthesis task
  (`com.brainiac.synthesis`, Sunday 08:00).
- **Existing notes:** *index* reads a folder that is already a vault, where it
  is. *Import* copies a plain folder of notes into the vault and leaves the
  original alone (Step 3b).

Then ask, and wait for each answer:

1. "Go ahead with these changes? [yes/no]" **no** → stop. Change nothing.
2. macOS only (Windows gets no synthesis job). It needs its own yes.
   - No job yet: "Weekly synthesis runs a model every Sunday and **can cost
     money**. Turn it on? [yes/no]" Without a yes, put `BRAIN_SYNTHESIS=off`
     directly before `brain` in the Step 3 command. With one,
     `BRAIN_SYNTHESIS=on`.
   - Job already there: "A weekly synthesis job is already on for this Mac. It
     will also cover this vault and **can cost money**. OK? [yes/no]" Set no
     variable. **no** → set up nothing, and say the only other choice: turn the
     job off for every vault, which needs its own yes.
3. "Download the search model now, or later? [now/later]" **later** → set
   `BRAIN_EMBEDDER=hash` on every `brain` command in Steps 3, 3b and 9: on macOS
   or Linux directly before the word `brain`, in Windows PowerShell as
   `$env:BRAIN_EMBEDDER='hash';` before the line. Search then matches words
   only, and the download starts at the next `brain sync`, which the hourly
   task runs.

## Step 1 — run the installer (PyPI-first)

```
(
  d="$(mktemp -d)" && trap 'rm -rf "$d"' EXIT &&
  curl -fsSL https://raw.githubusercontent.com/Autopsias/brainiac/v0.28.2/install.sh -o "$d/install.sh" &&
  printf '%s  %s\n' '74347af8ea8684fd49d44688a6bd9d12103e43a61c6bacb60c9a7608254374f2' "$d/install.sh" | (if command -v shasum >/dev/null 2>&1; then shasum -a 256 -c -; else sha256sum -c -; fi) &&
  bash "$d/install.sh"
)
```

On Windows, run this in PowerShell instead:

```powershell
$d = Join-Path ([System.IO.Path]::GetTempPath()) ("brainiac-" + [System.Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $d -ErrorAction Stop | Out-Null
try {
  $f = Join-Path $d 'install.ps1'
  irm https://raw.githubusercontent.com/Autopsias/brainiac/v0.28.2/install.ps1 -OutFile $f -ErrorAction Stop
  if ((Get-FileHash -Path $f -Algorithm SHA256).Hash.ToLower() -ne '9ea18511c763f58529e6a8fc561fd1d803a413178a3413ad06470f683c00b2ea') { throw 'Checksum mismatch' }
  powershell -ExecutionPolicy Bypass -File $f
  if ($LASTEXITCODE -ne 0) { throw "Installer failed ($LASTEXITCODE)" }
} finally { Remove-Item -Recurse -Force $d }
```

`install.sh` itself tries, in order, `uv tool install 'brainiac-cli[mcp]'` →
`pipx install 'brainiac-cli[mcp]'` → `python3 -m pip install --user
'brainiac-cli[mcp]'` — first success wins, and it prints which one it used.
Report ✅/❌ for this step based on exit code, and relay the "Installed via:
<channel>" line verbatim into the final report. On failure, show the exact
error and stop — do not proceed to later steps against a broken install.

**No network / no PyPI access / contributing to Brainiac itself (dev/offline
fallback — never the default):**

```
git -C "$HOME/brainiac" pull --ff-only 2>/dev/null || git clone https://github.com/Autopsias/brainiac.git "$HOME/brainiac"
cd "$HOME/brainiac" && ./install.sh --dev
```

This is an **editable install from the clone** — only use it when the human
explicitly asks for dev/offline mode, or Step 1's PyPI attempt fails and the
user confirms they want the clone fallback instead of fixing network/PyPI
access. Never clone silently as a first resort.

## Step 2 — verify the engine

```
brain --version
```

Confirm it prints a version with no error. Report ✅/❌. If `brain` is not
found, the install likely succeeded into a PATH the current shell doesn't
see yet (uv/pipx both manage their own PATH wiring, sometimes needing a new
shell) — check `install.sh`'s own PATH-hint output from Step 1 and relay it
to the user rather than guessing.

## Step 3 — wire the vault: one command (`brain provision-local`)

**Old-key check first.** Setup imports an old key by itself when no key file
exists, so ask before this step. Run:

```
brain keystore status --json
```

It reads and imports nothing. If `signing.legacy` is `"legacy-only"`, ask:
"An older Brainiac key is in your system's key store. Setup would copy it into
a key file; the old entry stays unchanged. Copy it? [yes/no]" This needs its
own yes; the go-ahead above does not cover it. **no** → stop here: run no
`provision-local`, `init`, `audit-key` or `keystore migrate`, and report the
vault as not set up. If it is `"unreadable"`, access was denied: stop the same
way.

**Layout rule (must match `/brainiac-cowork-setup`): the vault and the Cowork
workspace are two separate, disjoint directories — the vault lives outside the
attached Cowork workspace folder, and the workspace never lives inside the
vault (for example `<vault>/raw`).** Putting the vault inside `<workspace>`
(for example at `<workspace>/vault`) exposes every note body, overlay file,
and `index.snapshot.sqlite` on the Cowork VirtioFS mount, where a Cowork agent
can read Restricted/MNPI notes straight off disk and bypass the host broker's
classification filter and fail-closed read audit log — and it disables the
installer's snapshot-on-mount refusal guard (VULN-3385; see
`docs/security/vuln-3385-risk-reduction.md`). Keeping `<vault>` and
`<workspace>` disjoint puts zero note bodies, zero overlay files, and zero
snapshot database on a fresh or runtime-only Cowork mount.

Resolve both paths (after resolving symlinks and `.` / `..`) BEFORE running
anything:

- Path holds plain notes and is not a vault → never use it as the vault or
  workspace: use the default vault (`~/brainiac-vault`) and import that
  folder in Step 3b.
- Path is not itself a vault, but `<path>/vault/` already holds `brain/`,
  `raw/`, or `overlay/` (legacy workspace layout) → STOP before creating a
  second vault at `<path>`. Use `<path>/vault` as `<vault>`, confirm detaching
  `<path>` from Cowork if it is attached, and pick a separate `<workspace>`.
- Path does not exist, or exists and is not yet a vault (no `brain/`, `raw/`,
  or top-level `overlay/` inside, and no `<path>/vault/` vault) → use it as
  `<vault>` (create it).
- Path already IS a vault (has `brain/`, `raw/`, or `overlay/`) → use it as
  `<vault>`. If it sits inside an existing Cowork workspace, confirm detaching
  that original workspace in Cowork (so no remaining attachment contains the
  vault) and pick a separate `<workspace>`.

`provision-local` always takes a `--workspace` (it wires the Cowork half of
the vault too, harmlessly, whether or not this user ends up opening Cowork —
see Step 7). Default it rather than asking a second question:
`~/CoworkWorkspaces/<vault-basename>` (create if absent; must be disjoint from
`<vault>` in both directions — neither an ancestor nor a subdirectory of
`<vault>`). Before staging into an existing `<workspace>`, verify it is empty
or holds only Brainiac runtime files (`CLAUDE.md`, `deliverables/`,
`vault/.brain/`); if it holds unexpected files or notes, stop and offer a
fresh directory without deleting anything.

```bash
brain provision-local "<vault>" --workspace "<workspace>"
```

This one host-broker command wires the vault end to end: `init --full
--apply` (scaffold + audit key + nightly registration), the Cowork workspace
staging, the host and cowork-vm registry rows, this vault's Claude Desktop
`brain-mcp` entry, and the deliverables sweep dir — replacing the old
six-step hand-paste sequence (including a hand-typed Python registry-upsert
snippet) with one command whose report names each wire's
status. It is check-then-act, not short-circuited: re-running it repairs a
half-wired vault and changes nothing on a fully wired one.

**First Brainiac vault on this machine (no model staged anywhere yet)?**
Pass `--model-dir`, or the Cowork-staging wire fails until you do — see
`/brainiac-cowork-setup` Step 1 for the `stage_model.py` command. A machine
that already wired at least one Cowork vault needs no `--model-dir`;
`provision-local` finds the existing staged model automatically. Without it,
wires 2 and 4 report `no model source`: Cowork is not set up, the rest of the
install stands. Report it that way.

This registers the maintenance tasks as part of wire 1 — a **per-vault**
launchd label `com.brainiac.nightly.<id>` (`<id>` = the vault's 8-hex slug;
Windows: `brain-daily-brief-<id>`), running **hourly** (`StartInterval 3600`),
plus the shared host-wide weekly synthesis task `com.brainiac.synthesis`
(Sunday 08:00), matching `routines/manifest.json`'s locked budget (host 2 /
VM 0, AGENTS.md §6). Each vault owns its own nightly plist, so wiring a second
vault never disturbs the first. The installer retires the legacy
`com.profile-a-brain.daily-brief` plist on first per-vault run.
**Idempotent:** `already` for a wire on the same vault = success, not
failure. Since `vault/brain/` is genuinely empty on a first-time install,
wire 1 also seeds 3 generic sample notes — so this same call gives you
content to verify search against, right here:

```
brain --vault "<vault>" search "hybrid search vs pure vector" --json
```

Confirm the JSON output has: results with `classification` tiers present, an
egress/filter block, and **no embedder warning** in stderr/stdout. If the
vault was NOT empty (an existing vault the user pointed at), setup did not index
it: do Step 3b, then search for their own content instead. Report ✅/❌.

**Wire 6 may need one manual step.** If its status is `pending` or the report
carries a `reload` field, the plist changed underneath a nightly job that is
already loaded — print that `launchctl bootout … bootstrap … print` line
verbatim for the user to run in their own terminal (an unattended process
cannot reload another job into the login domain). `bootstrap` alone can fail
with `Load failed: 5` on a job that's registered but stopped, which is why
the printed line runs `bootout` first.

Report each wire's status + which vault it points at in the final report.

## Step 3b — existing notes only: index or import

Setup does not index notes that were already there. Skip this for a new vault.

**The folder is already a vault:**

```
brain --vault "<vault>" rebuild --json
```

`indexed` counts the notes search can see. A Markdown file with no `---` header
block is not read. If `indexed` is lower than the number of notes, say how many
are missing. To add them, copy only those files into a new folder outside the
vault and import that folder as below.

**A plain folder of notes:** first list the files whose label is not `Public` or `Internal` (an
empty or list label shows too, and import counts it as `MNPI`):

```bash
grep -rioE "^[\"']?classification[\"']? *:.*" <folder> | grep -viE ": *[\"']?(public|internal|interno|interna)[\"']? *$"
```

```powershell
Get-ChildItem <folder> -Recurse -File | Select-String '^\W?classification\W?\s*:' | Where-Object { $_.Line -notmatch ':\s*\W?(public|internal|interno|interna)\W?\s*$' }
```

Import keeps that label: a file's own label is never lowered, and a label that
is not one of the five tiers counts as `MNPI` (`Interno` counts as `Internal`).
Name those files: Claude Desktop at `Internal` will not see them. Then ask, and
wait: "Import copies your notes into the vault; the originals stay as they are.
Each copy is labelled `Internal` (emails `MNPI`) unless its own header says
something higher, which it keeps. Claude Desktop can read the `Internal` ones.
Import them? [yes/no]" It needs its own yes. **no** →
import nothing. **yes** → the first command only lists what would be imported
(it exits 2), the second imports:

```
brain --vault "<vault>" init --full --import-from "<folder>" --json
brain --vault "<vault>" init --full --import-from "<folder>" --yes --json
brain --vault "<vault>" rebuild --json
```

Name every file the report lists as quarantined: it was not imported.

## Step 4 — audit signing key (idempotent — PRESERVE, never rotate)

Step 3's `provision-local` (wire 1, `init --full --apply`) already provisions
the key automatically (engine-side `provision_signing_key()` — create-if-absent,
**never rotates**; stored in an owner-only key file under the app-data folder,
ADR-0017). Read wire 1's `init` sub-report for the `audit_key` field:
`present` / `created` are both ✅. Nothing else to do in the common case.

**An install refuses (exit 3) until a usable key file exists.** A host with a key
in an older place (OS key store, plist PEM, key command) runs
`brain keystore migrate`, only after its own yes (Step 3's question); a new host
runs `brain audit-key`. `brain audit-key`
refuses a key that comes only from the environment or a command, because a
scheduled job cannot see it.

**Do NOT touch the key yourself** — never read, print or copy the key file, and no
`security` / keychain commands in any form (agent-side credential access is
blocked by safety policy, and correctly so). If the report says `unavailable` or
`refused`, run `brain keystore status` to see why and relay the reported error to
the user; a one-time macOS Keychain approval prompt during `migrate` may need
their click.

Tell the user in one sentence what the key does (signs every committed note
so the audit chain is tamper-evident). NEVER print, persist, or regenerate
key material.

Report ✅ "audit key: present (preserved)" / ✅ "created" / ❌ "unavailable —
<reason>" (and then the install is NOT done).

## Step 5 — workspace registry write

Already done by Step 3's `brain provision-local` (wire 3, the host registry
row) — it upserts `~/.brainiac/workspaces.json` through the same locked
helper (`workspace_registry.upsert_entry`, keyed on
`(host, arch, target, realpath(vault_path), realpath(workspace_path))`)
directly, with no separate checkout or hand-run snippet needed. Read wire
3's status (`already`/`done`/`failed`) from Step 3's report; nothing else to
do here.

## Step 6 — SessionStart alert hook (Claude Code)

```
brain install-hook
```

This places `~/.claude/hooks/brainiac-alerts.sh` and registers it as a
`SessionStart` hook, so every session opens with the `brain alerts` banner
instead of relying on the model to remember the AGENTS.md line. Idempotent —
re-running reports `already-registered`. It only ever ADDS its own entry and
never touches `permissions` or any other settings key.

Report its two lines verbatim. Three outcomes are NOT success and must be
said plainly: `settings: unparseable` means the owner's `settings.json` could
not be parsed and was left untouched (they add the entry by hand, or fix the
JSON and re-run); `script: missing` means the packaged hook could not be
resolved, so nothing was registered; and
`settings: harness-managed-UNREGISTERED` means a harness repo deploys this
`~/.claude`, so Brainiac will not write its `settings.json` — and no
SessionStart entry exists, so the owner must add it in that repo.

**On a harness-managed `~/.claude` this writes NOTHING but the script**
(owner ruling 2026-08-20). A deploy target has exactly one writer: the engine
ships its own artifact, the harness declares the wiring. It reports
`settings: harness-managed` and moves on. A standalone host registers itself
as normal.

`brain update` re-runs this same leg on every update, so a host carrying an
older copy of the hook is repaired there.

**Codex is separate and stays manual.** `~/.codex/hooks.json` takes the same
script, but a Codex hook stays inert until the owner trusts it once
interactively — do not write that file here.

## Step 7 — Cowork: already wired, tell the user what to do with it

Step 3's `provision-local` already staged the Cowork half (wires 2/4/5/6) —
there is nothing left to run. Ask ONE question: "Do you also use Claude
Desktop's Cowork and want this brain available there?" If no, tell them the
workspace is staged and idle — it costs nothing sitting unused, and they can
add the folder in Cowork any time later with no re-run needed. If yes, print
what `/brainiac-cowork-setup`'s final report prints: the workspace folder to
add in Cowork, the full contents of the engine's own
`docs/install/cowork-session-prompt.md` (never the copy staged on the Cowork
mount, which a Cowork session can rewrite — `/brainiac-cowork-setup` (b) says
how to find and check it), and the skill-upload order
(`docs/install/cowork.md` step 2) — or just hand off to
`/brainiac-cowork-setup` if it's installed and the user wants the fuller
walkthrough (it re-runs `provision-local` too, which is a no-op here).

## Step 8 — Owner profile: offer to fill the overlay

`brain init` scaffolds `<vault>/overlay/` with template comments only. Until
`keywords/glossary.md` lists the owner's private names, the outbound guard
catches no term (`brain check-egress` says "maps NO keyword tiers"). Ask ONE
question: "Fill your profile now (about 5 short questions) or later?" On
"now", follow `docs/install/LLM-INSTALL.md` §7 "Q5 = now" exactly (it
writes `people/`, `keywords/` and `voice/`, puts `MNPI` on each private
term unless the owner names a tier, then runs `brain init --validate-overlay`
and one `brain check-egress` probe that must refuse). On "later", change
nothing and report the profile as empty.

## Step 9 — connect the person's client, then search through it

Connect the client the person uses, from the vault folder they will open it
in (the Cowork workspace `<workspace>` is for Cowork only and holds no notes):

```
brain --vault "<vault>" connect --client claude-code --target "<vault>" --yes
```

`--client` is `claude-code`, `claude-desktop`, `codex` or `gemini`; the option
is required. The Consent step covers this write. For `claude-desktop`, Step 3
already added this vault's server: run no `connect` here.

Then read through the connected client. Run this in `<vault>`, clearing any
stale `BRAIN_VAULT` so `--vault "<vault>"` picks this vault explicitly:

```bash
cd "<vault>" && env -u BRAIN_VAULT brain --vault "<vault>" search "welcome" --json
```

```powershell
Set-Location "<vault>"; Remove-Item Env:BRAIN_VAULT -ErrorAction SilentlyContinue; brain --vault "<vault>" search "welcome" --json
```

For a new vault, the hits must include `welcome-to-your-second-brain`. For an
existing folder of notes, search a word that one of those notes holds. Pass only
when that note is a hit and `brain --vault "<vault>" get <id> --json` shows its
text. Tell the person to open their host assistant in `<vault>` (and add
`<workspace>` in Cowork if they use Cowork).

**Claude Desktop reads less than this search.** Its server, added in Step 3,
reads only notes labelled `Public` or `Internal`; a note with no label counts as
`MNPI` and is hidden. So also run the search with `--max-tier Internal`, using a
word from a note with no label if the vault has one. If any of their notes has
no label or a higher one, ask: "Claude Desktop cannot see notes with no label or
a higher one. Let it read every note in this vault? [yes/no]" It needs its own
yes.

- **yes** → use the server name that wire 5 printed, then search again with
  `--max-tier MNPI`:
  `brain --vault "<vault>" connect --client claude-desktop --name <name> --max-tier MNPI --yes`
- **no** → change nothing. Report that Claude Desktop cannot see those notes.

Running `provision-local` again sets the limit back to `Internal`; ask again
then. Last, ask the person to restart Claude Desktop, then to ask it to search
for that word.

## Final report — mandatory template

Always end with this exact shape, one line per check, ✅ or ❌ (never
omitted, never replaced with prose):

```
Brainiac install report
------------------------
✅/❌ install — channel: uv tool | pipx | pip --user | editable-checkout (--dev)
✅/❌ engine verify (brain --version)
✅/❌ search verify (tiers + egress block, no embedder warning)
✅/❌ brain-nightly registered — label: com.brainiac.nightly.<id> (per-vault), vault: <vault>, schedule: <time>
✅/⏳/❌ audit key: present (preserved) | created (by user) | pending user command
✅/❌ workspace registry: recorded <vault_path> (target: host)
✅/❌ session-start alert hook: registered | already-registered (~/.claude/settings.json)
✅/❌ client connected: <client>, and a search against <vault> returned a known note
✅/⏸ weekly synthesis: on (can cost money) | already on for this Mac, covers this vault | off (declined)
✅/⚠️ Claude Desktop: reads every note | reads Public and Internal only (<what it cannot see>) | not used
✅/⚠️ owner profile: filled (<files>) | empty — the outbound guard catches no term until keywords/glossary.md lists private names
```

Then give three things to ask the assistant next (for example "what do my
notes say about <topic>?", "save this conversation to my brain", "ingest
this file"): the owner never runs `brain` by hand.

If ANY line is ❌, say so plainly and do not claim the install is done.
`/brainiac-install` is safely re-runnable — if the user hits a failure, tell
them to fix the reported error and re-run it; every step above is idempotent
by design (re-running never double-registers the nightly task, never
duplicates a registry entry, never rotates an existing key). Re-running
Step 1 on an already-current install is a fast no-op on every channel (`uv
tool install` / `pipx install` / `pip install --user` are all idempotent).

To pull a NEW Brainiac release later, the user runs `/brainiac-update` (after
`/plugin marketplace update`) — not `/brainiac-install`. This skill is for
first-time setup and registry entries; `/brainiac-update` handles version
skew (channel-aware — it detects which of the four channels above is live
and runs that channel's own upgrade command), the conditional index rebuild,
snapshot republish, and workspace refresh. Point the user there for routine
updates.

<!-- SKILL_VERSION: 0.28.2 (generated by tools/package_clients.py — do not hand-edit) -->
