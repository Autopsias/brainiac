---
name: brainiac-install
description: One-command host install of Brainiac — install the `brain` CLI engine from PyPI (uv tool / pipx / pip --user, first success wins), verify search, register the nightly maintenance task, provision the audit signing key (idempotent), record the vault in the workspace registry, and print an explicit pass/fail report. Use when the user says "install brainiac", "/brainiac-install", or has just added the brainiac and wants the full host setup done in one shot.
---

# /brainiac-install

Runs the whole host install. Imperative steps — execute them in order, do not
ask permission between steps except where a human gate is named explicitly.

**Channel:** the engine installs from **PyPI**
(`brainiac-cli` — import package + console command both stay `brain`), never
a clone, unless the user is a contributor or has no PyPI/network access. A
clone of `~/brainiac` is **dev/offline-only**, never the default path.

## Step 0 — sandbox self-check (route, don't silently degrade)

If this shell does not run directly on the user's own machine (e.g. you are
Cowork, a cloud/remote agent, or any ephemeral VM/sandbox) — do NOT run the
installer here; anything it puts on PATH gets wiped and never reaches the
user's real terminal. Route by what the user wants:

**They want a NEW vault, from this sandbox (PRV-10 — the normal Cowork
path, works whenever the host already runs at least one Brainiac vault):**

1. The vault lives at `<workspace>/vault` — never the workspace root.
2. If `brain` is not on PATH here, `pip install --user brainiac-cli`
   (the sandbox proxy allows PyPI).
3. `BRAIN_VAULT=<workspace>/vault brain --role vm provision-request`
4. Tell the user: the HOST completes provisioning on its next hourly
   maintenance run (signing key check, per-vault nightly task, model
   staging, registry). The outcome appears at
   `vault/.brain/provision-result.json` — read it back to them when it
   lands. Do NOT try to work around the missing host steps yourself (no
   key minting, no launchd, no registry writes from a sandbox).

**They want the FIRST Brainiac install on a machine with none:** the drain
has no nightly to ride there — print exactly this block for the user to
paste into their own terminal, then wait for them to report back:

```
curl -fsSL https://raw.githubusercontent.com/Autopsias/brainiac/main/install.sh -o /tmp/brainiac-install.sh
bash /tmp/brainiac-install.sh
```

Cowork runtime staging into an EXISTING workspace remains
`/brainiac-cowork-setup` (host-side) — never conflate the three.

## Step 1 — run the installer (PyPI-first)

```
curl -fsSL https://raw.githubusercontent.com/Autopsias/brainiac/main/install.sh -o /tmp/brainiac-install.sh
bash /tmp/brainiac-install.sh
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

**Layout rule (must match `/brainiac-cowork-setup` and the Cowork session
prompt): the vault always lives at `<workspace>/vault`.** Resolve the path
the user gave BEFORE running anything:

- Path does not exist, or exists but is not yet a vault (no `brain/`, `raw/`,
  or top-level `overlay/` inside) → it is the **workspace**; the vault is
  `<path>/vault` (create it).
- Path already IS a vault (has `brain/`, `raw/`, or `overlay/`) → use it as
  the vault; its **parent** is the workspace. If its basename is not `vault`,
  tell the user Cowork setup will need a `<workspace>/vault` layout and ask
  before proceeding.

Never scaffold a vault directly into the folder the user named — that is
what causes a second, split-brain vault when a later step creates
`<path>/vault`.

`provision-local` always takes a `--workspace` (it wires the Cowork half of
the vault too, harmlessly, whether or not this user ends up opening Cowork —
see Step 7). Default it rather than asking a second question:
`~/CoworkWorkspaces/<vault-basename>` (create if absent) unless the user
already named one.

```
brain provision-local <workspace>/vault --workspace <workspace>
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
`provision-local` finds the existing staged model automatically.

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
brain search "hybrid search vs pure vector" --json
```

Confirm the JSON output has: results with `classification` tiers present, an
egress/filter block, and **no embedder warning** in stderr/stdout. If the
vault was NOT empty (an existing vault the user pointed at), search against
whatever term is likely to hit their own content instead. Report ✅/❌.

**Wire 6 may need one manual step.** If its status is `pending` or the report
carries a `reload` field, the plist changed underneath a nightly job that is
already loaded — print that `launchctl bootout … bootstrap … print` line
verbatim for the user to run in their own terminal (an unattended process
cannot reload another job into the login domain). `bootstrap` alone can fail
with `Load failed: 5` on a job that's registered but stopped, which is why
the printed line runs `bootout` first.

Report each wire's status + which vault it points at in the final report.

## Step 4 — audit signing key (idempotent — PRESERVE, never rotate)

Step 3's `provision-local` (wire 1, `init --full --apply`) already provisions
the key automatically (engine-side `provision_signing_key()` — create-if-absent,
**never rotates**; stored in an owner-only key file under the app-data folder,
ADR-0017). Read wire 1's `init` sub-report for the `audit_key` field:
`present` / `created` are both ✅. Nothing else to do in the common case.

**An install refuses (exit 3) until a usable key file exists.** A host with a key
in an older place (OS key store, plist PEM, key command) runs
`brain keystore migrate`; a new host runs `brain audit-key`. `brain audit-key`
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

## Final report — mandatory template

Always end with this exact shape, one line per check, ✅ or ❌ (never
omitted, never replaced with prose):

```
Brainiac install report
------------------------
✅/❌ install — channel: uv tool | pipx | pip --user | editable-checkout (--dev)
✅/❌ engine verify (brain --version)
✅/❌ search verify (tiers + egress block, no embedder warning)
✅/❌ brain-nightly registered — label: com.brainiac.nightly.<id> (per-vault), vault: <workspace>/vault, schedule: <time>
✅/⏳/❌ audit key: present (preserved) | created (by user) | pending user command
✅/❌ workspace registry: recorded <vault_path> (target: host)
✅/❌ session-start alert hook: registered | already-registered (~/.claude/settings.json)
```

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

<!-- SKILL_VERSION: 0.23.1 (generated by tools/package_clients.py — do not hand-edit) -->
