# MCP Tool Results Contract (`RESULTS-01`)

Every MCP tool served by `brain-mcp` returns the same permitted facts in two forms:

1. **Text (`content[0].text`)** — strict JSON serialization of the validated payload so older text-only clients read the exact same facts.
2. **Structured data (`structuredContent`)** — a typed JSON object validated against the tool's declared `outputSchema` in MCP tools/list.

## Core Invariants

- **Filter once, audit before emit.** Egress filtering (`egress.apply_gate`) runs once inside the tool handler. Mandatory SEC-06 audit logging (`mediate()`) completes fail-closed before either `content` or `structuredContent` is built or returned. If the audit sink is unavailable (`ReadRecordError` or `CaptureRecordError`), neither form leaves the broker.
- **No validation or serialization reflection.** Schema validation (`jsonschema`) and JSON serialization (`allow_nan=False`) run inside the broker before returning to the MCP transport. Invalid input arguments, invalid structured outputs, and unserializable values return safe errors carrying a stable reason code and never echo input values, intermediate data, or SDK `Output validation error:` messages.
- **No absolute host paths or host identifiers.** External MCP outputs replace absolute host filesystem paths with vault-relative paths or derived vault IDs and strip host-identity keys (`hostname`, `host_id`, `os_uid`, `machine_id`, `host_user`, `username`).
- **Bounded responses and principal-bound cursors.** Responses are bounded by `BRAIN_MCP_MAX_RESPONSE_BYTES` (default 65,536 bytes) and `BRAIN_MCP_MAX_PAGE_ITEMS` (default 50 items). Truncated responses set `truncated: true`, `next_action`, and (for paginated tools) an HMAC-SHA256 signed `next_cursor` bound to the tool name, query arguments, expiry (`900s` default), and the canonical local `Principal(os_uid, role, max_tier, client_scope)` tuple from `s05`.

## Safe Error Reasons

| Reason code | When returned |
|---|---|
| `invalid_arguments` | Tool input failed argument validation (input values omitted). |
| `profile_denied` | Tool is not enabled under the host-selected `BRAIN_MCP_PROFILE`. |
| `invalid_cursor` | Cursor token is malformed, tampered, or signed by another broker instance. |
| `expired_cursor` | Cursor token passed its expiry timestamp. |
| `cursor_mismatch` | Cursor was issued for a different tool or different query parameters. |
| `foreign_cursor` | Cursor's `Principal(os_uid, role, max_tier, client_scope)` does not match the caller. |
| `output_validation_failed` | Tool output failed its declared `outputSchema` (payload values omitted). |
| `serialization_failed` | Tool output could not be serialized as strict JSON (object repr omitted). |
| `response_too_large` | Validated response with mandatory safeguards could not fit within `BRAIN_MCP_MAX_RESPONSE_BYTES`. |
| `audit_log_unavailable` | Mandatory SEC-06 read or capture trace could not be written (`ReadRecordError` / `CaptureRecordError`). |
| `tool_execution_failed` | Generic unexpected execution error without reflecting internal payloads. |

## Per-Tool Compatibility Table

Older field names are preserved wherever safe. Source of truth: `src/brain/mcp_tools/_schemas.py` (`TOOL_OUTPUT_SCHEMAS` and `RESULT_COMPATIBILITY_TABLE`).

| Tool | Canonical | Kind | Required fields | Notable optional fields | Paginated | Path / host-id replacements |
|---|---|---|---|---|---|---|
| `dossier` | `dossier` | read | `decisions`, `sources`, `egress` | `query`, `unconfirmed_decisions`, `outcome` *(optional: omitted when `BRAIN_DECISION_SUPPORT_DISABLED=1`)*, `own_outputs`, `retired_excluded`, `freshness`, `variants`, `comparison`, `decision_summary`, `care_warning`, `truncated`, `next_cursor`, `next_action` | yes | `row.path` -> vault-relative path |
| `search` | `search` | read | `results`, `egress` | `freshness`, `variants`, `deadline`, `care_warning`, `embedder_notice`, `truncated`, `next_cursor`, `next_action` | yes | `row.path` -> vault-relative path |
| `hybrid_search` | `search` | read | `results`, `egress` | `freshness`, `variants`, `deadline`, `care_warning`, `embedder_notice`, `truncated`, `next_cursor`, `next_action` | yes | `row.path` -> vault-relative path |
| `get` | `get` | read | `result`, `egress` | `clarification`, `truncated`, `next_action` | no | `result.path` -> vault-relative path |
| `read` | `get` | read | `result`, `egress` | `clarification`, `truncated`, `next_action` | no | `result.path` -> vault-relative path |
| `recent` | `recent` | read | `results`, `egress` | `truncated`, `next_cursor`, `next_action` | yes | `row.path` -> vault-relative path |
| `bases_query` | `bases_query` | read | `results`, `egress` | `truncated`, `next_cursor`, `next_action` | yes | `row.path` -> vault-relative path |
| `vault_languages` | `vault_languages` | read | `languages`, `egress` | `truncated`, `next_action` | no | none (aggregate census only) |
| `grep` | `grep` | read | `pattern`, `results`, `egress` | `truncated`, `next_cursor`, `next_action` | yes | `row.path` -> vault-relative path |
| `graph_expand` | `graph_expand` | read | `results`, `egress`, `authoritative` | `seeds`, `resolved_seeds`, `unresolved_seeds`, `depth`, `method`, `note`, `provenance`, `truncated`, `next_cursor`, `next_action` | yes | `row.path` -> vault-relative path (if present) |
| `diagnose` | `diagnose` | read | `verdict`, `egress` | `query`, `target`, `trace` *(omitted when `verdict == "withheld"`)*, `truncated`, `next_action` | no | nested `path` -> vault-relative path (if present) |
| `alerts` | `alerts` | read | `role`, `vaults`, `alerts`, `ok`, `unreachable` | `truncated`, `next_action` | no | `vaults[*]`, `alerts[*].scope`, `unreachable[*].scope` -> vault `id` (`vault_slug8`) |
| `exceptions` | `exceptions` | read | `role`, `vaults` | `unreachable`, `total`, `ok`, `truncated`, `next_action` | no | `vaults[*].vault` -> `id`; `vaults[*].page` removed |
| `inbox` | `exceptions` | read | `role`, `vaults` | `unreachable`, `total`, `ok`, `truncated`, `next_action` | no | `vaults[*].vault` -> `id`; `vaults[*].page` removed |
| `skill_guide` | `skill_guide` | read | `name`, `text`, `disk_version`, `running_version` | `message`, `truncated`, `next_action` | no | none (packaged engine text only) |
| `capture` | `capture` | write | `id`, `signed`, `indexed`, `role` | `draft`, `path`, `sync`, `supersede`, `truncated`, `next_action` | no | `draft` -> vault-relative draft filename (resolve via `config.capture_inbox_dir(vault)`); `path` -> vault-relative path |
| `supersede` | `supersede` | write | `applied`, `proposed` | `refused`, `reason`, `old`, `new`, `proposal`, `command`, `truncated`, `next_action` | no | `old`/`new.path` -> vault-relative path (if present) |
| `unsupersede` | `unsupersede` | write | `applied`, `proposed` | `refused`, `reason`, `old`, `new`, `command`, `truncated`, `next_action` | no | `old`/`new.path` -> vault-relative path (if present) |

## Preserved Dossier & Hit Semantics

Every content-bearing row preserves `concealment`, `evidence`, `create_safety`, `is_latest_version`, `own_output`, `produced_by`, `authoring_provenance`, `approval_evidence`, and email provenance (`sender`, `sent`, `subject`). `dossier` additionally preserves `decisions`, `unconfirmed_decisions`, `tensions`, `sources`, `own_outputs`, `retired_excluded`, `freshness`, `egress`, and optional `outcome` (present when decision support grading is enabled, omitted when `BRAIN_DECISION_SUPPORT_DISABLED=1`).

## Compact Decision Summary & Version Comparison (`DECISION-01`)

Calling `dossier` with `compact=True` (CLI: `brain dossier "<question>" --compact`) reuses the same egress gate and decision-support grading while adding a bounded `decision_summary` block:

- **Declared 32,768-byte UTF-8 JSON limit:** Measured on the reply as it is sent (`min(BRAIN_MCP_MAX_RESPONSE_BYTES, 32768)` on MCP, `32768` on CLI): one line of compact JSON, so `--compact --json` is not indented. Both surfaces reserve one byte for the closing newline and the bytes by which the other surface's wording is longer, so equal calls keep the same rows. Body excerpts and secondary rows are trimmed first; `freshness` is computed from the complete visible rows; it and `care_warning` are added before the one trim and count against the limit; if only mandatory content fits, `freshness` is dropped and the reply is marked `truncated`; mandatory `safety_warnings` (concealment, `own_output`, later tensions, sandbox provenance, withheld counts, coverage limits) are never truncated. If mandatory safeguards cannot fit, the broker fails closed with `response_too_large`.
- **Separated layers:** `effective_approvals`, `dated_sources`, `later_tensions`, `retired_decisions`, `drafts`, and `assistant_proposals`, each linked by visible note ID through `read_via: {"tool": "get", "id": ...}` (`graph_expand` hints remain discovery-only and require confirmation with `get`).
- **Owner ruling A-07 preserved:** Sandbox-authored `type: decision` notes (`provenance.trust: untrusted`) remain in `decisions` and `effective_approvals`, annotated with `authoring_provenance: "sandbox_untrusted"` and an explicit safety warning instead of being silently demoted.
- **Query variant coverage limits:** Passing `variants=[...]` (CLI: `--variant`) runs RET-05 fan-out and surfaces `coverage_limit` plus a mandatory warning whenever phrases are dropped for `over_cap`, `kill_switch`, or `deadline`.
- **Bounded version comparison:** Passing `compare=[old_id, new_id]` (CLI: `--compare OLD_ID NEW_ID`) rechecks both versions through the egress gate while preserving default retired exclusions on `decisions` and `sources`. Related visible versions return bounded line differences with dated citations; unrelated pairs return `status: "unrelated"`; missing or above-ceiling versions return a uniform `status: "unavailable"` without disclosing hidden material.
- **Bounded composition for programmatic clients:** Clients that support programmatic tool calling may compose `dossier(compact=True, compare=...)` with targeted `get(id=...)` reads on cited visible IDs without executing client code on the host. The host broker never executes caller-supplied code.

## Version Clarification & Optional Form Elicitation (`CLARIFY-01`)

Calling `get` or `read` with `clarify=True` resolves ambiguity between two already-visible versions of the same subject (linked via `superseded_by`, `previous_version`, or `replaces`) without extending access or mutating the vault:

- **Visible versions only:** Both versions must pass `egress.apply_gate` under the caller's `max_tier`. If fewer than two versions are visible (including when the other version sits above `max_tier`), no clarification is offered and the hidden alternative is never disclosed.
- **Audit before form:** Phase 1 runs the egress gate and flushes the fail-closed SEC-06 read log *before* any `elicitation/create` request is sent. If the read log cannot be written, the broker refuses with `audit_log_unavailable` before sending any form.
- **Explicit form-mode capability & opt-in:** Form elicitation (`mode: "form"`) runs only when the negotiated protocol is `2025-11-25` or `2026-07-28`, the client explicitly declares `elicitation.form` (URL-only `elicitation.url` and empty `elicitation: {}` fall back to text), and form clarification is explicitly opted in (`BRAIN_MCP_ELICITATION_OPT_IN=1` or `set_elicitation_opt_in(server, True)`). Capable-but-unconsented, URL-only, older, and plain clients receive a text question with safe labels and dates and can complete with a follow-up `get`/`read`.
- **No secrets, no authorization, no mutations:** The form schema accepts only a bounded two-option `choice` enum (`"1"` or `"2"`). It never requests secrets or external sign-ins, never raises tiers, never authorizes sensitive reads or writes, and leaves the vault unchanged on cancellation, decline, timeout, or invalid input.
- **Single-use bound selection & live recheck:** Each clarification challenge is HMAC-signed and bound to caller `Principal(os_uid, role, max_tier, client_scope)`, operation (`get`/`read`), vault, version fingerprints, and expiry (`BRAIN_MCP_CLARIFY_TTL_SECONDS`, default `300s`). Each answer is consumed once; replayed, expired, foreign, or mismatched tokens are rejected, and live identity, classification, and freshness are rechecked inside SEC-06 mediation before returning the selected note.

## Opt-In Negotiated Tasks for Bounded Long Reads (`JOBS-01`)

When a client supports the MCP `2026-07-28` negotiated tasks extension (`io.modelcontextprotocol/tasks`) and the host explicitly opts in (`BRAIN_MCP_TASKS_OPT_IN=1` or `set_tasks_opt_in(server, True)`), bounded `dossier` evidence reviews can run asynchronously and be collected later via `tasks/get`, `tasks/result`, and `tasks/cancel`:

- **Off by default & synchronous fallback:** Without explicit host opt-in, `server/discover` does not advertise `io.modelcontextprotocol/tasks`, `tasks/*` endpoints refuse with `tasks_disabled`, and capable-but-unconsented, unsupported, or legacy (`2024-11-05`..`2025-11-25`) clients receive the ordinary synchronous `CallToolResult`.
- **Bounded read-only allow-list:** Only `dossier` may run as a task. Import status continues to use `receipt_status` with no second ingestion queue; writes (`capture`, `supersede`, `unsupersede`), housekeeping, scheduled jobs, backups, and reindex operations are refused (`task_not_supported`).
- **Identical bounded output & content-free progress:** Synchronous `dossier` and `tasks/result` emit the exact same sanitized, schema-validated, byte-bounded `content` and `structuredContent`. Progress records (`tasks/get`, `tasks/cancel`) carry only safe status metadata and never include query text, note titles, bodies, or host paths.
- **Requester/vault binding & fail-closed SEC-06 audit:** Opaque handles (`tsk_...`) are persisted in host-private app-data (`index_dir/mcp-tasks`, `0o700`/`0o600`) and bound to canonical `Principal(os_uid, role, max_tier, client_scope)` and `vault_id`. `tasks/get`, `tasks/result`, and `tasks/cancel` all route through fail-closed SEC-06 `mediate()` (raising `audit_log_unavailable` on `ReadRecordError`), re-verify live note visibility on retrieval, and return one uniform `task_unavailable` refusal for missing, malformed, cross-vault, foreign, expired, or revoked handles. Unauthorized cancellation fails without stopping the task.
- **Limits, restart, and disconnect:** Concurrency (`BRAIN_MCP_TASKS_MAX_CONCURRENT`, default `2`), work time (`BRAIN_MCP_TASKS_TIMEOUT_SECONDS`, default `30s`), retention (`BRAIN_MCP_TASKS_MAX_TTL_SECONDS`, default `300s`), and byte limits are enforced on the host. Restart transitions orphaned in-flight tasks to an explicit interrupted state (`interrupted_by_restart`) while preserving non-expired completed results. Client disconnect cancels active tasks cleanly and preserves `model_worker.py` child isolation. Expired records are pruned on access and by `retention_fold`.
