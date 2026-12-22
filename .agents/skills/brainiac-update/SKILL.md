---
name: brainiac-update
description: One-command attended refresh of an existing Brainiac host install — runs `brain update` to refresh the marketplace, apply downgrade-safe CLI-plugin updates, upgrade the engine on its active install channel (uv tool / pipx / pip --user / venv-wheel / editable-checkout), refresh registered workspaces, and verify with `brain doctor`. Use when the user says "update brainiac", "/brainiac-update", "refresh brainiac", or asks to run an attended update after an escalated auto-update failure.
---

# /brainiac-update

Runs the attended host update path via `brain update`
(`src/brain/update/__init__.py`, dispatched by `src/brain/cli.py`). The engine
owns version comparison, channel detection, workspace refresh, and `brain
doctor` verification; this skill runs `brain update` and relays its report
without reimplementing those checks in prose.

## Routine vs attended updates

- **Routine updates require no user action.** The scheduled `brain-nightly`
  host task checks for updates and auto-applies eligible releases unattended.
- **Unattended provenance requirement (A-03):** scheduled auto-updates require
  verified publisher attestation (PEP 740 Trusted Publisher provenance on
  public PyPI, or verified signed TUF pilot target origin) and fresh signed
  release eligibility before switching. Unattested, expired, replayed, or
  withdrawn releases are held without installing.
- **Bounded retry on failure:** a failed unattended update retries on a
  bounded schedule — at most once per calendar day, up to 3 attempts
  (`UPDATE_RETRY_ESCALATE_AFTER`) for the same version — before escalating.
  Transient lookup outages never report current and never consume a retry
  attempt. A newer version or an attended `brain update` starts fresh.
- **Attended update path preserved:** invoking `/brainiac-update` or `brain
  update` directly runs the attended path without routing through the
  unattended auto-update gate. Use it when the owner explicitly asks to update
  now, when an auto-update escalated after retries, or to force a re-stage.

## Workflow checklist

Copy and follow in order:

```
- [ ] Step 0: Check for old-name plugin/marketplace registrations (NAM-03)
- [ ] Step 1: Only if on an editable dev checkout, verify and pull `--engine-src`
- [ ] Step 2: Run `brain update` and relay its report verbatim
- [ ] Step 3: Relay any real `action_needed: true` items and explicit owner gates
```

## Never-touch boundaries

An update never edits `vault/brain/` notes, `vault/raw/` (including
`raw/originals/`), the audit chain or WAL, the signing key, `vault/overlay/`,
`.brain/memory/`, `.brain/maintain-state.json`, `.brain/maintain.lock`,
`.brain/brief/`, `.brain/graph/`, `vault/inbox/`, `inbox/_quarantine/`, or
`capture-inbox/`. It never widens the host/VM trust split: `brain update` is
host-only and refuses `--role vm`.

## Step 0 — migrate an old-name install if present (NAM-03)

Detect pre-rename registrations (`profile-a-marketplace`, `profile-a-kernel`,
`profile-a-extras`) with the engine's own check:

```bash
brain doctor --json | python3 -c \
  'import json,sys; r=json.load(sys.stdin); \
   row=[x for x in r["rows"] if x["surface"]=="Stale-name plugin/marketplace install"][0]; \
   print(row["status"])'
```

If the status is `not-detectable`, skip to Step 1. If it is `stale`, migrate
strictly **install-new-before-remove-old** so a mid-step failure never strands
the host:

1. Snapshot prior plugin state:
   ```bash
   ts=$(date +%Y%m%dT%H%M%S)
   mkdir -p "$HOME/.brainiac/migration-state"
   cp "$HOME/.claude/plugins/known_marketplaces.json" \
      "$HOME/.brainiac/migration-state/known_marketplaces-$ts.json" 2>/dev/null
   cp "$HOME/.claude/plugins/installed_plugins.json" \
      "$HOME/.brainiac/migration-state/installed_plugins-$ts.json" 2>/dev/null
   ```
2. Add the current marketplace and mirror whichever old plugins were installed
   (read from `installed_plugins-$ts.json`):
   ```bash
   claude plugin marketplace add Autopsias/brainiac
   claude plugin install brainiac-manager@brainiac
   claude plugin install brainiac-kernel@brainiac    # only if profile-a-kernel was installed
   claude plugin install brainiac-extras@brainiac    # only if profile-a-extras was installed
   ```
3. **Verify the new install resolves BEFORE removing anything old** — confirm
   `brainiac-manager@brainiac` (and every other mirrored new-name plugin) is
   present in `installed_plugins.json` **and** that the replacement lifecycle
   skills (`/brainiac-install`, `/brainiac-update`, `/brainiac-uninstall`,
   `/brainiac-cowork-setup`) are listed as available skills in this session.
   If either check fails, stop here — do not remove the old marketplace or
   plugins. Report the snapshot path (`~/.brainiac/migration-state/*-$ts.json`)
   and the exact commands from step 2 so a human can retry or investigate.
4. Remove the old registrations only after verification succeeds:
   ```bash
   claude plugin uninstall brainiac-manager@profile-a-marketplace 2>/dev/null
   claude plugin uninstall profile-a-kernel@profile-a-marketplace 2>/dev/null
   claude plugin uninstall profile-a-extras@profile-a-marketplace 2>/dev/null
   claude plugin marketplace remove profile-a-marketplace
   ```
5. Re-run the Step 0 detector to confirm `not-detectable`.

## Step 1 — source checkout is NOT required for ordinary installs

Ordinary installs do **not** need a git source checkout (`git clone` or
`--engine-src`) for engine updates or routine Cowork workspace refreshes:

- Engine upgrades run in place on the detected channel (`uv tool upgrade`,
  `pipx upgrade`, `pip install --user --upgrade`, or `venv-wheel`).
- Registered Cowork workspaces refresh from signed workspace release archives
  (`workspace_release`), and Cowork skill guides load directly from the
  installed host engine.

Skip straight to Step 2 unless this host is an editable developer checkout or
explicitly rebuilding local `dist/` artifacts. If passing `--engine-src`,
verify its version matches `brain --version` first — never pass `$HOME/brainiac`
by habit:

```bash
grep -m1 '^version' "<checkout>/pyproject.toml"
git -C "<checkout>" pull --ff-only
```

If the pull fails, report the exact error and stop. After a version bump on a
developer checkout, also ensure `dist/brain-linux-aarch64` and
`dist/brain-linux-x86_64` are built for the new SSOT version (rebuild with
`tools/build_brain_binary_linux.sh` first) so `brain update --engine-src` does
not fail late during workspace re-staging on stale VM binaries.

## Step 2 — run `brain update`

Invoke `brain update` directly and relay its output verbatim:

```bash
brain update                                # standard attended update
brain update --engine-src "<checkout>"      # developer editable checkout only
```

Useful flags: `--dry-run` previews decisions without mutating state; `--json`
emits machine-readable output; `--marketplace <name>` overrides `brainiac`.

`brain update` executes in order:

1. **Preflight capability probe** — verifies `claude plugin` subcommands exist
   before any destructive call; stops with `BLOCKED` and manual fallback
   commands if not.
2. **Marketplace refresh** — refreshes the local marketplace metadata first so
   version checks compare against current state.
3. **Downgrade-safe CLI-plugin update** — compares versions numerically
   (`installed > marketplace` runs clean uninstall+install; `installed <
   marketplace` runs `claude plugin update`; equal skips), detects no-op
   updates and half-applied reinstalls (`INCOMPLETE`), and reports exact
   recovery commands on failure.
4. **Channel-aware engine upgrade** — upgrades the active install channel
   (`uv tool`, `pipx`, `pip --user`, `venv-wheel`, or `editable-checkout`).
   A version-moving update re-execs once so post-install steps run from the
   newly installed code (`BRAIN_UPDATE_REEXECED` guards against loops; never
   set it manually).
5. **Workspace & session-hook refresh** — refreshes registered workspaces
   (from signed release archives, or local `dist/` when `--engine-src` is
   passed), refreshes `~/.claude/hooks/brainiac-alerts.sh`, and publishes the
   VM snapshot.
6. **`brain doctor` verification** — confirms all required scriptable surfaces
   are `current`.

If `brain update` reports `BLOCKED` or `INCOMPLETE`, stop and relay its
`notes` field verbatim rather than summarizing it as healthy.

## Step 3 — Cowork / Desktop plugins and explicit owner gates

- **No routine clicks or manual replacements:** Cowork/Desktop plugins
  (`brainiac-kernel`, `brainiac-extras`) use pointer skills whose guides load
  from the installed host engine. Routine updates require no manual upload,
  reinstall, or Save-and-Replace flow.
- **Never recommend replacing a plugin solely because the displayed version is
  old.** Cowork's marketplace version label can lag behind the host engine
  while the active guides are current.
- **Optional `brainiac-manager` is host-only:** its absence from Cowork is
  expected and informational — never ask the user to install it in Cowork.
- **Act only on real faults (`action_needed: true`):** if `brain doctor`
  reports a missing required plugin or an incompatible skill route, relay its
  exact recovery steps: in Claude Desktop, open Plugins, select Check for
  updates on the Brainiac marketplace, select Update for the affected Brainiac
  plugins, and restart Claude Desktop once after a first upgrade.
- **Keep owner-gated boundaries explicit:**
  - *First-time enrollment:* initial host install (`/brainiac-install`),
    first-time Cowork plugin install, and opt-in pilot enrollment require
    explicit owner action.
  - *Owner consent:* backups, spending limits, and quarantine/unreadable
    document decisions require owner confirmation while keeping originals
    intact.
  - *Operating system permissions:* scheduler registration (`launchd`,
    `systemd --user`, Task Scheduler), Full Disk Access, and keystore access
    require OS-level user approval.
  - *Ambiguous repairs:* `BLOCKED`/`INCOMPLETE` updates, managed endpoints,
    incompatible rollback holds, and unexplained audit drift require explicit
    human review.

## Teardown

Full removal (engine, scheduled jobs, registry entries) is a separate command:
`/brainiac-uninstall`. This skill never removes the engine or deregisters
vaults on its own.

<!-- SKILL_VERSION: 0.28.0 (generated by tools/package_clients.py — do not hand-edit) -->
