# MCP Client Compatibility and Baseline Contract

This document records what each Brainiac client can do on the baseline revision before any MCP change lands.
It separates local path access, MCP protocol capabilities, remote file support, and account eligibility so later changes do not confuse wire compatibility with product access.

## 1. Baseline environment and revision review

Measure the base commit, installed wheel, launcher, and protocol version separately.

| Item | Measured value | Notes |
|---|---|---|
| Base commit | `5ab365701d746e372142d3928efa91bae8c719e0` | `master` and tag `v0.25.8` |
| Release commit reviewed | `1b7831f3938e4f4858a165950058b259537e47fa` | `release: 0.25.8` |
| Delta (`1b7831f3..5ab36570`) | 2 files (`tools/cowork_workspace_install.sh`, `tests/test_update_restage.py`) | Zero MCP or synthesis launcher changes |
| Host installed wheel | `brainiac-cli==0.25.8` (`mcp==1.30.0`) | Installed in `~/.brainiac/venv` |
| Stdio MCP launcher | `brain-mcp` (`python -m brain.mcp_adapter`) | Runs on host over stdio |
| Negotiated MCP protocol | `2025-11-25` | SDK supports `2024-11-05` through `2025-11-25` |

### Weekly synthesis isolation and documentation drift

Both the release (`1b7831f3`) and `master` (`5ab36570`) copies of `scripts/brain-synthesis.sh` and `src/brain/_assets/scripts/brain-synthesis.sh` enforce zero tools (`--tools ""`), zero MCP servers (`{"mcpServers": {}}`), and `--strict-mcp-config`.
Never restore unattended tools to the weekly synthesis job.

Two documentation files still claim that weekly synthesis uses a five-tool read-only MCP subset:

- `docs/harness-wiring.md`
- `AGENTS.md`

This document records that mismatch as documentation drift only.

## 2. Four-axis capability matrix

Protocol support does not equal product eligibility or account access.
Read each column independently before designing or claiming client support.

| Client surface | Local paths | MCP capabilities | Remote file support | Account eligibility |
|---|---|---|---|---|
| **Claude Code (CLI)** | Full host shell and local vault paths | Optional; uses host `brain` CLI directly | Local files via shell only | Separate vendor plan and local CLI login |
| **Codex (CLI)** | Full host shell and local vault paths | Optional; uses host `brain` CLI directly | Local files via shell only | Separate vendor plan and local CLI login |
| **Claude Desktop — Chat tab** | No direct shell; host `brain-mcp` owns vault paths | Stdio MCP `2025-11-25` (`tools` only; resources and prompts refused) | User-selected attachments only; no remote URL fetch by broker | Requires Desktop app and org MCP policy |
| **Cowork (Desktop VM)** | Sandboxed VM mount; host `brain-mcp` owns vault paths | Stdio MCP `2025-11-25` via host broker (`tools` only) | User-selected attachments only; no automatic folder collection | Requires Desktop Cowork feature and org policy |
| **Generic stdio MCP client** | Caller-defined via explicit `BRAIN_VAULT` env | Stdio MCP `2024-11-05` or `2025-11-25` (`tools` only) | None | Wire compatibility only; implies no vendor plan |

Two frozen handshake fixtures under `tests/fixtures/mcp_clients/` pin this separation:

- `handshake_claude_desktop.json` (`2025-11-25`)
- `handshake_generic_stdio.json` (`2024-11-05`)

## 3. Baseline results and expected failures

The offline runner (`tools/mcp_acceptance.py`) runs a synthetic two-vault replay with a disposable test identity, the hash embedder, the real `brain` CLI, and the real stdio `brain-mcp` broker.

Cases that pass on baseline:

- **Same Word bytes inside and outside an email:** `brain ingest` preserves both original files (`forwarded-policy.eml` and nested `policy-brief.docx`) under `raw/originals/` and deduplicates standalone `policy-brief.docx` against the attachment by SHA-256 without archiving a second copy.
- **Damaged PDF:** `brain ingest` quarantines `damaged-report.pdf` as `pdf_extraction_error` without crashing, and the runner confirms the original PDF bytes and `.reason.txt` sidecar survive intact under `inbox/_quarantine/pdf_extraction_error/`.
- **Older decision versus later contradictory proposal:** both CLI `brain dossier` and MCP `dossier` return `decision-custody-2026-01` in `decisions` and do not promote `proposal-custody-2026-06`.
- **Three query phrases:** CLI and MCP both run all three phrases without truncation.
- **Two-vault isolation:** Vault Alpha and Vault Beta stdio brokers never leak notes across vaults.
- **Denied request distinction:** requesting an `MNPI` email note at `max_tier=Internal` returns `result: null`, separating access denial from wrong answers.
- **Weekly synthesis isolation:** all four inspected launcher copies pin zero tools and zero MCP servers.
- **Citation and tool discipline:** removing a required citation fails the check even when the answer text is correct.

Cases expected to fail on baseline (`expected_fail` in `baseline` mode; required to pass in `candidate` mode):

1. **`tools_list_titles_and_output_schemas`:** all 18 tools in MCP tools/list lack `title` and `outputSchema`.
2. **`query_variants_seven_phrase_disclosure`:** CLI `brain search --explain` reports 3 dropped phrases past `MULTI_MAX_VARIANTS=4`, but MCP `search` reports all 7 under `variants.issued` without disclosing the drop.
3. **`duplicate_filename_distinct_bytes`:** a second `quarterly-notes.txt` with different bytes collides on the archive path and quarantines as `archive_collision`.

## 4. Reusable offline runner modes

Run the acceptance suite from the repository root:

```bash
python3 tools/mcp_acceptance.py --mode baseline
python3 tools/mcp_acceptance.py --mode candidate
python3 tools/mcp_acceptance.py --mode field --field-input tests/fixtures/mcp_clients/field_checklist.example.json
```

Mode rules:

- **`baseline`:** records expected baseline failures as `expected_fail` and returns exit `0` (`baseline_recorded`) unless an unexpected failure or safeguard error occurs.
- **`candidate`:** requires every case, including baseline-failing cases, to pass (exit `0` for `pass`, exit `1` for `fail`).
- **`field`:** reads a local, opt-in checklist JSON of anonymous counts per client with zero background telemetry.

## 5. Field checklist contract (15 February 2027 comparison)

Field mode accepts only local anonymous integer counts per required client (`claude-desktop`, `claude-code`, `codex`, `cowork`):

- `attempts`
- `completions`
- `stalled_receipts`
- `denials`
- `disclosure_faults`
- `wrong_answers`

Field mode enforces three strict guards:

1. **Strict closed contract (no prompts or file metadata):** only the six anonymous integer count keys per client, closed envelope constants (`schema_version`, `collection_mode`, ISO date-range `period`), and known client identifiers (`claude-desktop`, `claude-code`, `codex`, `cowork`, `generic-stdio`) are allowed; any extra key, free-form envelope value, or unknown client name fails the run immediately and reports closed-vocabulary violation codes only, never echoing rejected keys or values into the verdict. Field mode also emits a minimal zero-file-metadata environment block and never inspects local repository files, git diffs, or launcher paths.
2. **No silent coverage gaps:** the four mandatory clients cannot be narrowed by the checklist; if any required client is missing or has `attempts == 0` or `completions == 0`, the runner returns `insufficient_coverage` (exit `2`) and never marks the client as passed.
3. **Observed defect and count-conservation enforcement:** any client reporting `disclosure_faults > 0`, `wrong_answers > 0`, `stalled_receipts > 0`, `completions > attempts`, `denials > attempts`, `stalled_receipts > attempts`, `completions + denials > attempts`, nonzero outcome counts with `attempts == 0`, or conserved-count mismatch (`completions + denials != attempts`) fails the field verdict (exit `1`), even if coverage is complete or another client lacks coverage. Healthy access denials (`denials > 0` with `completions >= 1`, `completions + denials == attempts`, and zero faults, wrong answers, or stalls) remain passing.

Frozen examples and schemas live in `tests/fixtures/mcp_clients/`:

- `verdict.schema.json`
- `receipt.example.json`
- `result.example.json`
- `field_checklist.example.json`
- `handshake_july_discovery.json`

## 6. Protocol compatibility matrix and MCP 2.x migration inventory (COMPAT-01)

Before lifting the `mcp>=1.30.0,<2` pin in `pyproject.toml`, `tools/mcp_compatibility.py` tests the current server (`mcp==1.30.0`), a pinned candidate (`mcp==2.4.0`) in a disposable environment, the `.mcpb` bundle smoke gate (`packaging/mcpb/smoke_handshake.py`), and the pinned independent client (`@modelcontextprotocol/inspector@2.20.0 --cli`).

### Dependency, runtime, and provenance snapshot

| Component | Version / Constraint | Notes |
|---|---|---|
| Production pin (`pyproject.toml`) | `mcp>=1.30.0,<2`, `PyJWT>=2.15.0` | Unchanged in S12; `<2` cap protects `FastMCP` import |
| Installed legacy SDK | `mcp==1.30.0` (PyPI) | Supports `2024-11-05`..`2025-11-25`; `Task`/`CreateTaskResult` present in `mcp.types` |
| Pinned candidate SDK | `mcp==2.4.0` (PyPI, `requires-python>=3.11`) | `LATEST_PROTOCOL_VERSION=2026-07-28`; SEP-1686 `Task`/`CreateTaskResult` present |
| Independent client | `@modelcontextprotocol/inspector@2.20.0` (npm) | CLI `--protocol-era legacy|modern|auto` verified |
| Runtime tested | Python `3.13.12`, Node `v22.23.4`, npm `10.9.9` | Disposable candidate venv kept outside repo worktree |

### FastMCP, sealed registration, and updater inventory

- **Sealed registration doors (`src/brain/mcp_adapter.py`):** `BrokerServer` subclasses `FastMCP` and seals `add_tool`, `add_resource`, `resource`, `add_prompt`, `completion`, `custom_route`, plus the `tools=` constructor kwarg. `call_tool` mediates every tool call through `_mediated_call_tool` and SEC-06 fail-closed read logging.
- **Public surface delta (`FastMCP` 1.30.0 vs `MCPServer` 2.4.0):** `mcp.server.fastmcp` is removed in `mcp==2.4.0` (renamed to `mcp.server.mcpserver.MCPServer`). `MCPServer` adds `description`, `extensions`, `middleware`, `remove_prompt`, `title`, and `version`, and removes `get_context`. `mcp.shared.version` is also removed.
- **Updater client (`src/brain/update/desk.py`):** Uses `mcp.ClientSession`, `mcp.StdioServerParameters`, and `mcp.client.stdio.stdio_client` to forward stale host connections to the installed wheel. Must be verified against `mcp==2.4.0` client APIs during the upgrade session.

### Running the compatibility matrix

```bash
python3 tools/mcp_compatibility.py --mode baseline --python-candidate <candidate-venv-python>
python3 tools/mcp_compatibility.py --mode strict-candidate --python-candidate <candidate-venv-python>
```

- **`baseline`:** Requires the legacy server (`mcp<2`) to pass its supported contract, proves negative controls reject a planted unregistered resource, a dropped audit record, and a missing handshake, verifies Inspector `legacy`, `modern` (rejected on legacy-only control), and `auto` (fallback distinguished), and records candidate failures as migration requirements (`MIG-01`..`MIG-03`).
- **`strict-candidate`:** Fails closed unless every candidate contract check (including July discovery `server/discover` and `MCPServer` migration) passes. Mandatory in the upgrade session (`s13`).

## 7. SDK 2.x upgrade and rollback contract (SDK-01)

The broker (`src/brain/mcp_adapter.py`, `src/brain/mcp_tools/`) is ported from `mcp.server.fastmcp.FastMCP` (`mcp==1.30.0`) to `mcp.server.mcpserver.MCPServer` (`mcp==2.3.0`, constrained as `mcp>=2.3.0,<2.4` in `pyproject.toml`, `uv.lock`, and `requirements.lock`).

### Why `mcp==2.3.0` (`>=2.3.0,<2.4`)

- Preserves `requires-python = ">=3.10"` and `[tool.uv] exclude-newer = "7 days"` (`mcp==2.4.0` raised `requires-python` to `>=3.11`).
- Supports both legacy `initialize` (`2024-11-05` and `2025-11-25`) and `2026-07-28` `server/discover` with request-scoped `_meta` capabilities (`io.modelcontextprotocol/clientCapabilities`) and SEP-1686 task types.

### Key SDK 2.x safeguards preserved

- **Registration doors:** `BrokerServer` seals `add_tool`, `add_resource`, `resource`, `add_prompt`, `completion`, `custom_route`, `middleware` (new in 2.x), and the `tools=`, `resources=`, `extensions=`, and `middleware=` constructor kwargs.
- **SQLite thread affinity and SEC-06 audit:** `BrokerServer.add_tool` wraps sync tool handlers to run on the event-loop thread so `BrainCore`'s SQLite connection never crosses worker-thread boundaries, while `egress.begin_tally()` pre-allocates a per-call mutable tally container so SEC-06 audit counts survive worker-thread offloading if an offloaded handler runs.
- **Model worker isolation:** `mcp_adapter.serve()` continues to call `model_worker.enable()`, keeping ONNX embeddings out of the broker process.
- **Version reporting:** `build_server()` passes `version=__version__` so `serverInfo.version` reports the Brainiac engine version rather than an empty string.

### Rollback procedure

If an installed Desktop or Cowork client regresses after upgrading to `mcp==2.3.0`:

1. Reinstall the previous `brainiac-cli` wheel pinned to `mcp==1.30.0` (e.g. `uv tool install "brainiac-cli[mcp]==0.25.8"` or `pip install "brainiac-cli[mcp]==0.25.8"`) — `packaging/mcpb/server/index.js` is a zero-dependency stdio passthrough and requires no changes.
2. No vault files, index schema, or audit chain records change format between `mcp==1.30.0` and `mcp==2.3.0`; existing notes, drafts, and `read-log` records remain intact and readable over `2025-11-25` immediately after rollback.

## 8. Catalog and skill refresh contract after one installation (REFRESH-01)

One verified engine catalog supplies each client after a single installation.
Do not promise instant refresh: changes become visible only through a supported refresh path.

### Deterministic catalog binding and immediate revocation

Every catalog snapshot and cache entry in `src/brain/update/desk.py` (`CatalogBindingKey`, `CatalogSnapshot`) is bound to five axes:

1. **Release:** installed wheel version (`installed_version`).
2. **Principal:** local `(os_uid, role, max_tier, client_scope)`.
3. **Profile:** host-selected profile (`interactive` or `read_only`; env may narrow, never widen).
4. **Vault:** canonical vault path (one active server worker per vault).
5. **Protocol:** negotiated MCP protocol version (`2025-11-25` or `2026-07-28`).

Permissions and revocation (`BRAIN_MCP_REVOKED=1` or `server.revoke_access()`) are checked on every `list_tools`, `list_resources`, `read_resource`, `call_tool`, and `dispatch` call.
Revocation immediately clears cached catalogs, closes any forwarded worker, and returns `[revoked_access]`.

### Supported refresh mechanisms and contract guards

| Mechanism | When changes become visible | Behavior on stale client |
|---|---|---|
| **Explicit catalog refresh (MCP tools/list method)** | Next MCP tools/list call activates the verified release and updates the client's observed schema digests | Old client ignoring notifications is refused (`[schema_drift]`, `[changed_mutation]`, `[stale_target]`) until it calls tools/list |
| **Cache expiry (`BRAIN_MCP_CATALOG_TTL_SECONDS`)** | First request after TTL elapses re-validates release and catalog | Same fail-closed refusal if observed tool schema or mutation contract changed |
| **Explicit reconnect** | New client session starts directly on the verified installed release | Fresh handshake binds to the active release immediately |

### Atomic activation, rollback, and uncertain writes

- **Atomic activation condition:** a replacement worker activates only after it starts cleanly, passes `initialize`, confirms disk release identity did not change mid-handoff (`[mixed_version]`), passes `list_tools` within the allowed profile, and builds a complete `CatalogSnapshot`.
- **Failure recovery:** if staging fails after the new worker starts and before activation commits, the candidate worker is closed and the previous verified worker and catalog stay active (or `None` until recovery if none was active).
- **Zero repeated uncertain writes:** if a mutation (`capture`, `supersede`, `unsupersede`) fails after dispatch to the worker, the broker closes the worker and raises `[uncertain_write]` without replaying the call.

### Engine-only refresh versus local plugin updates

| Change type | Refreshes from engine alone? | Notes |
|---|---|---|
| Skill guide body text (`SKILL.md` body) | **Yes** (pointer calls `skill_guide`) | Visible on next `skill_guide` call after handoff or reconnect |
| New, renamed, or removed engine skills (via `skill_guide`) | **Yes** (via engine `_assets/skills/`) | Removed skills fail closed (`stale_skill_target`); renamed/new skills require engine catalog discovery |
| Skill supporting files (`_assets/skills/<name>/...`) | **Yes** (`tools/package_clients.py` mirrors full skill tree) | Verified by SHA-256 digest; mismatched supporting files fail closed (`mismatched_supporting_file`) |
| MCP tool descriptions, input/output schemas, resources | **Yes** (on MCP tools/list refresh, cache expiry, or reconnect) | Stale-schema callers are refused until refreshed |
| Local plugin trigger `name` or `description` in Claude Code / Cowork plugin store | **Requires local plugin update** | The v1 pointer file caches frontmatter `name` and `description` locally; `brainiac-manager` remains installed for recovery and plugin updates |
| Host lifecycle skills (`brainiac-manager`) | **Requires local plugin update** | Kept available on the host for recovery and explicit updates |

## 9. Optional remote access boundary (ACCESS-01)

Remote Streamable HTTP access is optional, disabled by default, and kept out of the distributed package (`tests/fixtures/mcp_remote/`, excluded by `tools/export_cleanroom.py`).
Local `brain` CLI and stdio `brain-mcp` workflows have zero cloud dependency and continue to run offline.
See `docs/security/mcp-remote.md` for the route classes (anonymous static-only server card vs. authenticated fail-closed protected routes), the separation of network access and admin approval from note classification, and the requirements and kill switch for any future external trial.

## 10. Packaged product verification summary (PACKAGE-01)

The candidate build (`mcp==2.3.0`, 20-tool catalog, `interactive` / `read_only` / `guide_only` profiles) is verified across isolated wheel builds, clean-room exports, the Desktop `.mcpb` Node stdio shim, and offline CLI/MCP workflows.

- **Remote sandbox exclusion:** `tests/test_mcp_packaged_journeys.py` verifies zero `mcp_remote` test sandbox files leak into the clean-room export, built wheel, or `.mcpb` bundle.
- **Weekly synthesis isolation:** `scripts/brain-synthesis.sh`, `src/brain/_assets/scripts/brain-synthesis.sh`, and `scripts/brain_synthesis_codex.py` remain pinned to zero tools and empty `mcpServers`.
- **Client status:** Claude Code (`2.1.353`) and Codex CLI (`0.179.0`, `workspace-write`) verified live on synthetic vaults; Plain CLI/MCP verified offline; Claude Desktop GUI / Cowork live operator trials and Gemini CLI (not installed on host) remain `NEVER CHECKED` until operator-attended execution or client installation.


