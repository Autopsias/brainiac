# Harness wiring — one instruction file, six surfaces (INT-01)

**Goal:** Every harness shares one conventions contract (**`AGENTS.md`**) and
one classification/egress boundary (`BrainCore` + `ClassificationFilter`).
Shell-capable host harnesses (Codex, Claude Code CLI, Claude Desktop **Code
tab**, Gemini CLI) call the **`brain` CLI** directly; interactive sandboxed and
shell-less surfaces (**Cowork** and **Claude Desktop Chat tab**) reach the vault
through the host-selected **`brain-mcp` desk broker**
(`src/brain/mcp_adapter.py`: `interactive` 20 tools, `read_only` 17 read
tools, or the narrow opt-in `guide_only` profile serving packaged skill guides
only with zero vault read/write). **Headless weekly synthesis** (both Claude
and Codex providers) stays on the restricted host-prepared packet path with
**zero tools and no MCP servers**.

## `brain connect` — SUI-02, the automated wirer

Everything below this line is what `brain connect --client <c>` does FOR you —
read it to understand the wiring, but don't hand-copy the four JSON/Markdown
snippets anymore. `brain connect` (host-only; refused on `--role vm` at the
same gate as `supersede`/`ingest`) always shows a unified diff of the exact
change and asks before touching any user config file:

```
brain connect --client claude-code    # runs `claude plugin marketplace add` +
                                       # `claude plugin install brainiac-kernel@brainiac`
                                       # (falls back to printing the two commands,
                                       # guided not one-command, if the `claude`
                                       # plugin CLI isn't detected), then offers
                                       # to append the brain-usage paragraph to
                                       # the target project's CLAUDE.md
brain connect --client claude-desktop # merges the brain-mcp stanza into
                                       # claude_desktop_config.json (never
                                       # replaces mcpServers — only adds/updates
                                       # this vault's entry)
brain connect --client codex          # appends a marked brain-usage block to
                                       # the target project's AGENTS.md if absent
brain connect --client gemini         # merge-writes .gemini/settings.json with
                                       # contextFileName=AGENTS.md, preserving
                                       # every other key
```

Idempotent (a second run reports "already connected"), and every wire path has
an inverse: `brain connect --client <c> --remove` restores the pre-connect
backup for the two JSON-config clients and strips the marked block for the two
Markdown-append clients. `--yes` skips the interactive confirmation for
scripted/CI use; running non-interactively without it prints the diff and
exits non-zero rather than mutating anything. `brain mcp-config` remains the
PRINT-ONLY equivalent for the claude-desktop stanza (paste-it-yourself); the
two never diverge — both build the MCP entry from the same
`connect.mcp_server_entry` builder.

## The canonical file + the imports

```
AGENTS.md                ← CANONICAL conventions + the brain-usage paragraph (§5)
CLAUDE.md                ← `@AGENTS.md` (Claude Code expands the import directly at
                           startup — `AGENTS.md` fits in <=20 KB, so `.claude/rules/`
                           mirrors and `AGENTS-core.md` are retired)
.gemini/settings.json    ← { "contextFileName": "AGENTS.md" }
<cowork-ws>/CLAUDE.md    ← INLINE copy of AGENTS.md in a marked BRAIN-CONTRACT
                           block, re-synced by tools/cowork_workspace_install.sh
                           on every refresh. Inline, never an @import — VERIFIED
                           2026-07-20 on a live Cowork workspace: Cowork
                           auto-loads a workspace-root CLAUDE.md but does NOT
                           expand @-imports (canary session showed
                           "[brain contract loaded]" without the imported body)
```

`AGENTS.md` carries the one-paragraph brain-usage note (self-discovery: §5
"Self-discovery — the `brain` CLI is the one interface"). Every harness below
reaches that same paragraph; none re-states it.

## Per-harness discovery (CLI vs `brain-mcp` desk)

| Harness | Reads | Transport | How it calls brain |
|---|---|---|---|
| **Codex** | `AGENTS.md` natively (its startup convention) | Host shell CLI | `brain search … --json` |
| **Claude Code (CLI)** | `CLAUDE.md` → `@AGENTS.md` import | Host shell CLI | Bash tool: `brain …` |
| **Claude Desktop — Code tab** | `CLAUDE.md` → `@AGENTS.md` (same repo file) | Host shell CLI | its shell: `brain …` |
| **Gemini CLI** | `.gemini/settings.json` sets `contextFileName=AGENTS.md` | Host shell CLI | shell: `brain …` |
| **Cowork (Desktop VM)** | workspace-root `CLAUDE.md` auto-loaded at session start; contract INLINED in the marked BRAIN-CONTRACT block (@imports don't expand in Cowork). Probe: send `contract?` → `[brain contract loaded] [contract inlined]` = healthy; session-prompt paste = fallback | **Desk MCP (`brain-mcp`)** | Host-run 20-tool `brain-mcp` stdio broker (see below); local CLI only for optional staging probes |
| **Headless weekly synthesis (`scripts/brain-synthesis.sh`, `scripts/brain_synthesis_codex.py`)** | Host-generated strict settings + empty MCP config (`mcpServers: {}`) | **Host-prepared packet (zero tools, no MCP)** | Fail-closed OS sandbox (no Bash, no network, `--tools ""`, `--strict-mcp-config` with empty `mcpServers`); both Claude and Codex providers consume host-prepared `Internal`-capped packets with zero tools and no MCP servers (see `docs/operations/codex-synthesis.md`) |
| **Claude Desktop — Chat tab** | (cannot run a command) | **Desk MCP (`brain-mcp`)** | Host-run 20-tool `brain-mcp` stdio broker via `.mcpb` extension (`docs/install/README.md` Path G) or `brain connect --client claude-desktop` |

**Prereq for all shell harnesses:** `brain` must be on `PATH`. Local/host:
`./install.sh` / `./install.ps1` (PyPI-first — `uv tool install` / `pipx
install` / `pip install --user`, whichever succeeds first — installs the
`brain` and `brain-mcp` console scripts; `--dev`/`-Dev` for a contributor's
editable checkout instead).

## The `brain-mcp` desk transport (host-selected profiles)

Two interactive surfaces cannot or must not read the vault through a local
shell: **Cowork** (the Desktop VM, whose skills are pinned by
`docs/operations/cowork-desk-block.md` and `tests/test_cowork_skill_bundles.py`)
and the **Claude Desktop Chat tab** (which has no shell). **Headless weekly
synthesis** (`scripts/brain-synthesis.sh` and `scripts/brain_synthesis_codex.py`)
does **not** connect to `brain-mcp`: both providers run with zero tools and no
MCP servers over host-prepared `Internal`-capped packets.

Interactive desk surfaces speak stdio to the host-run **`brain-mcp`** broker
(`src/brain/mcp_adapter.py`, `python -m brain.mcp_adapter`). It wraps the same
`BrainCore` and deny-by-default `ClassificationFilter` as the CLI and enforces
three independent boundaries (`src/brain/mcp_tools/__init__.py`,
`src/brain/mcp_tools/_catalog.py`, `src/brain/mcp_tools/_mediation.py`):

1. **Sealed registration seam & host-selected profile (`src/brain/mcp_tools/`):**
   Eight modules load in fixed order — `core_read`, `retrieval`, `housekeeping`,
   `capture`, `supersession`, `skill_guide`, `intake`, `view` — filtered by the
   host-selected profile (`$BRAIN_MCP_PROFILE=interactive` for all tools,
   `read_only` for read tools only, or `guide_only` for packaged skill guides
   only with zero vault read/write and zero evidence view), ordered to the
   canonical catalog, and then sealed. `BrokerServer` refuses any late
   `add_tool`, `add_resource`, `resource()`, `add_prompt`, `completion()`, or
   `custom_route()`, and rejects hidden tool calls at discovery, dispatch, and
   wheel-update forwarding (`src/brain/update/desk.py`). Clients can never
   select a broader profile.
   On protocol `2026-07-28`, authorized host `interactive` and `guide_only`
   profiles advertise the `io.modelcontextprotocol/skills` extension via
   `server/discover` and serve `skills/list`, `skills/get`, and
   `resources/read` for listed `skill://brainiac/<skill>/<path>` files from the
   same verified packaged engine manifest (`src/brain/_assets/skills-manifest.json`),
   accepting authorized requests with or without the optional client extension
   declaration. `read_only`, legacy `2025-11-25`, revoked sessions, and VM role
   never advertise or serve native skills.
   For review-queue updates (`EVENTS-01`), eligible local interactive host
   clients that declare MCP resource subscription support and explicitly opt in
   (`$BRAIN_MCP_EVENTS_OPT_IN`) may subscribe to the single fixed URI
   `brain://brainiac/review-queue/v1` via `resources/subscribe` and receive
   `notifications/resources/updated` carrying only an opaque event ID, bounded
   caller-scoped cursor, sequence, and tier-filtered visible count (never note
   content, filenames, titles, paths, classifications, credentials, or
   instructions). Subscriptions stay disabled in unattended runs, `guide_only`,
   VM role, and revoked sessions; non-subscribers continue to read ordinary
   startup `alerts` and `exceptions` unchanged.

### Narrow opt-in `guide_only` MCP exception for Claude Code (GUIDES-01)

All Claude Code vault operations (search, read, dossier, capture, ingest, sync)
remain **CLI-only** via `brain`. An eligible Claude Code client may explicitly
opt in (through `brain connect`'s preview and confirmation flow) to one local
stdio `brain-mcp` connection pinned to `$BRAIN_MCP_PROFILE=guide_only` so it
discovers new or updated packaged skill guides natively over MCP `2026-07-28`
without reinstalling plugins. That connection exposes only `skill_guide` and
verified packaged skill files (`skill://brainiac/...`): every vault read, vault
write, evidence view resource, and unapproved URI is refused locally and across
wheel-update forwarding. Existing plugin/local routes stay intact for
unsupported clients, overlapping native entries are suppressed so each skill is
delivered once, and legacy clients still require a plugin update when a skill
name or description changes. The standalone `brainiac-manager` plugin continues
to handle installation and repair without requiring a running engine.
2. **Mediation boundary (`BrokerServer.call_tool` → `mcp_tools/_mediation.mediate`):**
   Every tool call resets the per-call egress tally (isolated per asyncio task)
   and flushes a fail-closed SEC-06 read-log record (raising `UngatedToolError`
   if a non-`BODYLESS_TOOLS` handler returns without hitting `egress.apply_gate`).
3. **Truthful tool metadata (`src/brain/mcp_tools/_catalog.py`):** Every tool
   carries a human title, specific opening sentence, concealment and
   source-trust guidance, and MCP behavior hints (`readOnlyHint`,
   `destructiveHint`, `idempotentHint`, `openWorldHint=False`), with
   compatibility aliases (`hybrid_search`, `read`, `inbox`) kept callable while
   guiding callers to prefer canonical tool names.

The broker exposes **20 tools** (`17 READ_TOOLS + 3 WRITE_TOOLS`). It is
included in a normal PyPI install (`brainiac-cli[mcp]`, what
`install.sh`/`install.ps1` install by default); a contributor's editable
checkout needs `pip install -e '.[mcp]'`. For Claude Desktop, use either the
`.mcpb` extension (`docs/install/README.md` Path G, a thin Node stdio shim
spawning the host-installed `brain-mcp`) or `brain connect --client
claude-desktop` — pick one, never both (`brain doctor` flags double
registration).

**The variant contract reaches this surface too (CON-01).** `search` takes a
`variants` list — the MCP twin of the CLI's repeatable `--variant` — routed to
the same `core.search_multi`, and `vault_languages` publishes the derived
language census so desk callers can tell whether AGENTS.md §5 rule 3 applies.
Full entry-point matrix: `docs/query-variant-entry-points.md`.

### CLI `VM_ALLOWED` (22 verbs) vs `brain-mcp` desk (`20` tools) parity table

Authority in code: `brain.cli.VM_ALLOWED` (22 CLI verbs) and
`brain.mcp_adapter.TOOLS` (`17 READ_TOOLS` + `3 WRITE_TOOLS` = 20 MCP tools).
Every host-only commit/rebuild verb (`write`, `sync`, `maintain`, `rebuild`,
`ingest`, `curate`, `health`, `integrity`, `verify-audit`, `graph-report`,
etc.) is absent from both.

| CLI `VM_ALLOWED` verb | Desk MCP tool | Desk class | Seam module | Notes |
|---|---|---|---|---|
| `search` | `search` | `READ` | `core_read` | Supports `variants=[...]` (CON-01) |
| `hybrid-search` | `hybrid_search` | `READ` | `retrieval` | Alias of `search`; reciprocal-rank hybrid retrieval |
| `get` | `get` | `READ` | `core_read` | Fetch note by id/path |
| `read` | `read` | `READ` | `retrieval` | Alias of `get` |
| `recent` | `recent` | `READ` | `core_read` | Recently updated notes |
| `bases-query` | `bases_query` | `READ` | `core_read` | Structured frontmatter query |
| `dossier` | `dossier` | `READ` | `core_read` | Decision-state + tensions sweep |
| `grep` | `grep` | `READ` | `retrieval` | Literal/regex search across gated notes |
| `graph-expand` | `graph_expand` | `READ` | `retrieval` | Neighborhood expansion from wikilink graph |
| `diagnose` | `diagnose` | `READ` | `retrieval` | Retrieval/ranking explanation for a query |
| `alerts` | `alerts` | `READ` | `housekeeping` | Degradation digest (`BODYLESS_TOOLS`, no note bodies) |
| `exceptions` | `exceptions` | `READ` | `housekeeping` | Owner exception/inbox queue (`BODYLESS_TOOLS`) |
| `capture` | `capture` | `WRITE` | `capture` | Stages unsigned draft (`status: draft`, `provenance.trust: untrusted`); refuses duplicate ids; hidden under `read_only` profile |
| *(not in `VM_ALLOWED`)* | `skill_guide` | `READ` | `skill_guide` | Installed skill text only (`BODYLESS_TOOLS`). The host command is `brain skill-guide <name>`. |
| *(not in `VM_ALLOWED`)* | `receipt_status` | `READ` | `intake` | Read-only status check for one opaque host receipt ID (`rcpt_...`), bound to the canonical local principal (`BODYLESS_TOOLS`); refuses paths, URLs, file contents, and import commands. |
| *(not in `VM_ALLOWED`)* | `evidence_view` | `READ` | `view` | Read-only decision and/or import receipt evidence view (`ui://brainiac/evidence-view/v1` for compatible hosts + identical plain-text/structured data for all clients; hidden in `guide_only`). |
| *(not in `VM_ALLOWED`)* | `inbox` | `READ` | `housekeeping` | Alias of `exceptions` (`BODYLESS_TOOLS`) |
| *(not in `VM_ALLOWED`)* | `vault_languages` | `READ` | `core_read` | Derived language census over gated notes (CON-01) |
| *(not in `VM_ALLOWED`)* | `supersede` | `WRITE` | `supersession` | Owner-declared version retirement (unrelated pair is proposed, drop-lane successor refused; SUP-01; hidden under `read_only` profile) |
| *(not in `VM_ALLOWED`)* | `unsupersede` | `WRITE` | `supersession` | Mutation verb always refused on broker (directs owner to host `brain unsupersede`; SUP-01; hidden under `read_only` profile) |
| `brief` | *(no desk tool)* | CLI-only | — | Local CLI only |
| `check-egress` | *(no desk tool)* | CLI-only | — | Local egress check |
| `digest` | *(no desk tool)* | CLI-only | — | Local CLI only |
| `doctor` | *(no desk tool)* | CLI-only | — | Local staging probe only (see `/vm-doctor`) |
| `draft-capture` | *(use `capture`)* | CLI-only | — | Legacy CLI spelling; desk serves `capture` |
| `init` | *(no desk tool)* | CLI-only | — | Local vault/overlay initialization |
| `mcp-config` | *(no desk tool)* | CLI-only | — | Prints Claude Desktop MCP config stanza |
| `provision-request` | *(no desk tool)* | CLI-only | — | Local provisioning request |
| `status` | *(no desk tool)* | CLI-only | — | Local staging probe only (see `/vm-doctor`) |

Summary counts: **13** verbs are on both CLI `VM_ALLOWED` and the desk,
**9** CLI `VM_ALLOWED` verbs have no desk tool, and **7** desk tools (`skill_guide`,
`receipt_status`, `evidence_view`, `inbox`, `vault_languages`, `supersede`,
`unsupersede`) are not in CLI `VM_ALLOWED` (13 + 9 = 22 CLI; 13 + 7 = 20 MCP).

## Explicit file import and receipt status by client (LOCAL-01 / STATUS-01)

Direct host file import (`brain ingest`) stays unavailable over `brain-mcp`,
and `capture` remains text-only. Clients check an import with the read-only
`receipt_status(receipt_id="rcpt_...")` tool (or `brain ingest --receipt`),
which accepts only an opaque receipt identifier bound to the original local
principal `(os_uid, role, max_tier, client_scope)`, destination, vault, and
current classification access. Missing, guessed, foreign, expired, or
access-revoked receipts return the same not-found payload with no private
status.

- **Claude Code, Codex, and Gemini CLI (shell fallback):** Use the host CLI
  directly — no MCP needed. Stage and import one selected regular file via
  `brain ingest --intake-dir <dedicated-dir> --submit <file> --allowed-root <root> [--project <name>] --write-ack --sync --json`,
  check status after restart with `brain ingest --receipt <receipt_id> --json`,
  and retrieve the indexed note with `brain get <note_id> --json` or
  `brain search`.
- **Claude Desktop and Cowork (selected-folder workflow):** Select one
  completed regular file from an authorized workspace or connector folder and
  stage only that copy into the dedicated off-vault intake folder (never
  `Downloads/`, vault internals, or chat caches; VM staging requires
  `BRAIN_AUTHORIZED_VM_INTAKE_DIRS` and `--stage-only`). The host claims the
  file, writes a private acknowledgment under `<intake-dir>/.brain-acks/<receipt_id>.ack.json`,
  and updates the host receipt store. From the original chat — including after
  a chat restart or wheel-update handoff — call
  `receipt_status(receipt_id="rcpt_...")` to see whether the file is still
  `received`/`processing`, `indexed` (`retrievable: true`, with `note_id` for
  `get`/`search`), or `quarantined` (with specific recovery instructions).
- **Chat-only clients without folder access (explicit export route):** Export
  or save the single completed file explicitly to your local machine, place
  that copy into the dedicated off-vault intake folder, and run host claim
  (`brain ingest --intake-dir <dedicated-dir> --write-ack --sync --json` or let the
  scheduled host job claim it). Then check the issued opaque `rcpt_...`
  identifier in chat via `receipt_status(receipt_id="rcpt_...")`.

## Alert surfacing — `brain alerts`, and why it is not a hook

A degraded vault has to reach whichever harness the owner happens to open.
Until 2026-08-14 the degradation digest existed ONLY as a Claude Code
SessionStart hook, so Codex and Cowork were blind to it by construction —
the inputs are five plain files, and nothing about reading them is
Claude-Code-specific. `brain alerts` is that logic in the engine (`VM_ALLOWED`
and served on the desk as `alerts`), and each harness reaches it by whatever
mechanism it has:

| Harness | Mechanism | Guarantee |
|---|---|---|
| **Claude Code (CLI)** | `SessionStart` hook in `~/.claude/settings.json` → `~/.claude/hooks/brainiac-alerts.sh` → `brain alerts --one-line`, placed and registered by `brain install-hook` (and re-placed by every `brain update`) | **hard** — the harness injects it |
| **Codex** | `SessionStart` in `~/.codex/hooks.json` (same schema as Claude Code) → the same script | **hard** — the harness injects it |
| **Cowork (Desktop VM)** | AGENTS.md §9 instruction, inlined into the workspace `CLAUDE.md` BRAIN-CONTRACT block → desk `alerts` tool | **soft** — Cowork has no hook mechanism; the model must follow the line |
| **Gemini CLI / Desktop Code tab** | This repo registers no Gemini CLI session-start hook; Gemini CLI relies on the `brain alerts` instruction in AGENTS.md §9 | **soft** |

Two consequences worth stating plainly. **Cowork cannot be made hard** — there
is no hook surface to register, so the contract line is the mechanism, and a
session that ignores it sees nothing. **The VM sees a subset when reading
locally, and says so:** the current-findings feed, the owner inbox and the
engine-feedback backlog live on the shared mount, while
`~/.brainiac/update-state.json` and `~/.brain/synthesis-state.json` live in
host home — calling the host-run desk `alerts` tool reads all five; local CLI
`brain --role vm alerts` lists unreachable host-home files under `unreachable`
so "no alerts" on the VM can never quietly mean "could not look".

## Why host shell harnesses stay on the CLI

The `brain` CLI already returns sourced JSON and applies the egress gate at
stdout. A command-capable host harness gets the full, self-describing contract
from `brain --help` (including host-broker verbs that the desk deliberately
excludes). The CLI remains the foundation for host shells; `brain-mcp` is the
bounded desk transport for sandboxed and shell-less surfaces.

## Session hooks — Claude Code CLI and Codex (MEM-02, ADR-0003 Ruling 4)

Both **Claude Code CLI** (`.claude/settings.json` + `.claude/hooks/`) and
**Codex** (`.codex/hooks.json` + `.codex/hooks/`) wire the same three hook
events (`SessionStart`, `PreCompact`, `PreToolUse` on `Bash`). Gemini CLI and
Cowork do not run repo hooks; those harnesses rely on `AGENTS.md` instructions
(this repo registers no Gemini CLI session-start hook).
The SEC-07 web-query guard is wired in the user-level settings, not in the project:
a project copy was removed on purpose on 2026-11-23 because it ran twice.
`brain-grill` and `publish-release` are Claude-only skills.
Full memory contract (file locations, rotation rule, entry formats):
`docs/session-memory.md`.

### Repo hook contract (`.claude/settings.json` and `.codex/hooks.json`)

The canonical hook scripts live under `.claude/hooks/` (3 events, 4 hook commands):

| Hook event | Matcher | Script | Purpose |
|---|---|---|---|
| `SessionStart` | `startup\|resume\|compact\|clear` | `.claude/hooks/session-start.sh` | Injects session handoff, hot queue, and lessons (resolves repo root via `$CLAUDE_PROJECT_DIR` in Claude Code or `git rev-parse --show-toplevel` in Codex) |
| `PreCompact` | `manual\|auto` | `.claude/hooks/pre-compact.sh` | Preserves handoff state before context compaction |
| `PreToolUse` | `Bash` | `.claude/hooks/block-vault-recursive-scan.py` | Blocks recursive vault scans that bypass `brain` retrieval |
| `PreToolUse` | `Bash` | `.claude/hooks/block-main-checkout-branch-switch.py` | Blocks destructive branch switches in the shared main checkout |

`.codex/hooks.json` mirrors `.claude/settings.json` with the exact same 3 events, matchers, and 4 hook commands, sharing the canonical implementations without drift:
- All four `.codex/hooks/` entries (`session-start.sh`, `pre-compact.sh`, `block-vault-recursive-scan.py`, `block-main-checkout-branch-switch.py`) are symlinks to `../../.claude/hooks/<script>` (rather than copied scripts).
- `.codex/hooks.json` invokes each via `$(git rev-parse --show-toplevel)/.codex/hooks/...` — including both `block-vault-recursive-scan.py` and `block-main-checkout-branch-switch.py` on `PreToolUse` (`Bash`), matching `.claude/settings.json`.

**Not ported: the reference vault's auto-commit `post-write.sh`.** The reference
vault commits after every qualifying write as a forensic trail. This substrate already has that
provenance mechanism — the Ed25519-signed, hash-chained audit log
(AGENTS.md §6) — for every real `write_note`. A second, git-level auto-commit
would duplicate that trail and take commit authorship out of human hands;
per the git-safety rules this repo operates under, commits stay
human-initiated. So the hook is deliberately not carried over.
