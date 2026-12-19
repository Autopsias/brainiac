# Autonomous Care Operations & Record Schema

This document defines the host-private operational state records, test-host reachability matrix, and local private receipt transfer workflow for Brainiac autonomous care.

Unlike `tests/fixtures/autonomous_care/journeys.json` (which freezes user-observable workflow inputs and behavioral acceptance assertions), this document remains unlocked so internal record schemas and bounded reason codes can evolve cleanly across implementation sessions.

## 1. Host-Private Record Schema (Evolving)

All autonomous-care operational records live under host-private app data (`$BRAINIAC_HOME` or `$BRAIN_APP_DATA_DIR`), never inside a mounted vault or shared workspace. Records contain operational counters and status metadata only — never vault paths, note content, user identifiers, or credentials.

### 1.1 Envelope Fields

Every host-private JSON record carries:

| Field | Type | Purpose |
|---|---|---|
| `schema_version` | integer | Monotonic format version (starts at `1`). Readers reject unknown major versions fail-closed rather than silently clearing state. |
| `updated_at` | string (UTC ISO-8601) | Wall-clock UTC timestamp of the last atomic write (`YYYY-MM-DDTHH:MM:SSZ`). |
| `checked_at` | string (UTC ISO-8601) or `null` | Wall-clock UTC timestamp of the last attempted check. |
| `last_trusted_at` | string (UTC ISO-8601) or `null` | Wall-clock UTC timestamp of the last confirmed, verified lookup or run. Never overwritten by a failed or untrusted lookup. |
| `last_trusted_result` | object or `null` | Snapshot of the last trusted outcome (e.g. `installed`, `latest`, `status`, `digest`) preserved across transient outages. |
| `outcome` | string | High-level state (`current`, `available`, `lookup_failed`, `applied`, `repairing`, `failed`, `held`, `withdrawn`). |
| `reason_code` | string | Bounded machine-readable reason code from §1.2. |
| `retry` | object | `{ "attempts": int, "attempted_on": "YYYY-MM-DD" | null, "escalated": bool, "next_eligible_at": str | null }`. Outages do not increment `attempts`. |
| `incident` | object or `null` | Active incident identity and lifecycle (§1.3). |

### 1.2 Bounded Reason Codes

Internal reason codes stay bounded and low-cardinality so monthly count-only reports never leak dynamic strings or paths:

- Lookup & feed: `ok_current`, `ok_update_available`, `lookup_timeout`, `lookup_network_error`, `lookup_http_error`, `lookup_malformed`, `feed_expired`, `feed_untrusted`, `release_withdrawn`, `replay_rejected`.
- Repair & scheduler: `job_healthy`, `job_stopped_stale`, `repair_pending`, `repair_applied`, `repair_rolled_back`, `repair_failed`, `paused_by_owner`, `uninstalled_by_owner`, `managed_by_admin`.
- Backup & budget: `backup_verified`, `backup_missing`, `backup_corrupt_fallback`, `backup_wrong_disk`, `backup_consent_required`, `budget_within_limit`, `budget_exhausted`.

### 1.3 Incident Identity & Duplicate Suppression

- **Incident identity:** Each actionable fault receives a deterministic key `incident_id` derived from `(surface, fault_class, episode_seq)` plus `opened_at` and `resolved_at` timestamps.
- **Duplicate suppression:** While an incident is `open`, repeated hourly checks update `last_seen_at` without emitting a second user alert.
- **Resolution and recurrence:** Once the fault clears, the incident transitions to `resolved` with `resolved_at`. If the same fault class occurs again later, `episode_seq` increments and opens a new incident so recurrence is never silenced.

### 1.4 Atomic Writes & Stale-Read Handling

- **Atomic writes:** Every state update writes to a sibling temporary file in the same directory, flushes and `fsync`s, and commits via `os.replace` under the host-private writer lock (`fcntl.flock` / platform lock).
- **Stale reads:** Readers never trust timestamps written inside a mounted vault or workspace to suppress host maintenance or repair. If a host-private record is corrupt or unreadable, readers treat the check as degraded/unknown (fail-closed) rather than reporting `current` or `healthy`.

## 2. Test-Host Reachability Matrix (Probed Upfront)

Availability probed from the primary macOS development host before implementation begins:

| Target Platform | Scheduler / Client Surface | Reachability from This Host | Receipt Mode |
|---|---|---|---|
| `macos` | Native `launchd` (`launchctl`) + installed `brain` CLI in disposable `HOME` / `BRAIN_APP_DATA_DIR` / `BRAINIAC_HOME` | **REACHABLE (local)** — macOS 26.5.2 (Build 25F84), `/bin/launchctl` present, `brain` 0.25.4 installed | Local (`external: false`) |
| `linux` | Native `systemd --user` timers | **NOT REACHABLE natively** — local Docker/Colima is available for container smoke checks only, which cannot substitute for a native `systemd --user` host | External (`external: true`, exit code `3` while open) |
| `windows` | Native Windows Task Scheduler | **NOT REACHABLE** — no local Windows VM or SSH target configured on this host | External (`external: true`, exit code `3` while open) |
| `claude-desktop-cowork` | Authorized live Claude Desktop & Cowork interactive pilot | **INTERACTIVE / EXTERNAL** — `/Applications/Claude.app` is installed locally, but live interactive pilot validation requires an authorized operator session | External (`external: true`, exit code `3` while open) |
| `people-field-30d` | 30-day post-enrollment field observation (`brain health-report --days 30 --json`) | **DEFERRED / EXTERNAL** — measured on consenting host(s) after authorized pilot enrollment | External (`external: true`, validated by `--check-acceptance`) |

## 3. External-Receipt Contract & Exit Codes

`tools/check_autonomous_care.py` adopts the same exit-code contract as `tools/check_product_outcomes.py`:

- **Exit `0`:** All required local and external receipts passed, digests match the exact candidate and `tests/fixtures/autonomous_care/journeys.json`, structured `autonomous-care-evidence/1` transcripts and HMAC-SHA256 attestations verify, and zero external receipts remain open.
- **Exit `1`:** Any check failed, any local receipt is missing or `NEVER CHECKED`, any receipt is unattested, malformed, synthetic (outside `--test-mode`), empty (`cases == 0`), has `errors > 0` or `skipped > 0`, carries a mismatched/arbitrary or non-string/unhashable host declaration, misses frozen assertion coverage, or carries an empty, old, or mismatched candidate or fixture SHA-256.
- **Exit `3`:** Every locally executable check passed with zero failures, and one or more external-platform or interactive-pilot receipts remain explicitly open (`MISSING` or `NEVER CHECKED`). Missing external receipts never pass by simulation.

## 4. Local Private Artifact, Attestation & Receipt Transfer Procedure

This repository has no pushable remote (`disabled-public-DO-NOT-PUSH`). Candidate transfer to external test hosts and receipt return never require a remote `git push`:

1. **Provision a host-private receipt attestation key** (at least 32 random bytes) outside the repository and outside any receipts directory (default `$BRAINIAC_HOME/autonomous-care-receipt.key`, or `--attestation-key <path>` / `$BRAINIAC_RECEIPT_KEY_FILE`). Never commit the key and never store it inside `receipts_dir`.
2. **Package the local transfer bundle** on the build host (into a disposable folder outside the repo, never committed):
   - The candidate wheel (`brainiac_cli-<version>-py3-none-any.whl`).
   - `candidate-manifest.json` recording the wheel SHA-256, `src/brain` tree SHA-256, and `tests/fixtures/autonomous_care/journeys.json` SHA-256. All validator digests (`source_sha256`, `fixture_sha256`, `evidence_sha256`) hash raw bytes with no CRLF normalization (matching `sha256sum` and `.gitattributes`). `source_sha256` fails closed on a missing, empty, symlinked, or `__init__.py`-less `src/brain` tree, and `EMPTY_SHA256` is never accepted as a candidate digest.
   - `tools/rehearse_autonomous_care.py` and `tests/fixtures/autonomous_care/journeys.json`.
3. **Transfer privately** to the disposable Linux or Windows test host over a local channel (AirDrop, local LAN `scp`, or removable media). Verify `sha256sum` of the wheel and `journeys.json` on arrival.
4. **Run the native rehearsal** in a disposable user profile on the external host. The rehearsal writes one JSON receipt per `(scenario, platform)` pair plus a unique structured JSON execution transcript under `evidence/<scenario>-<platform>.json` (`schema: "autonomous-care-evidence/1"`):
   - **Receipt fields:** scenario id, `platform`, `criterion`, `result` (`PASSED` | `FAILED` | `NEVER CHECKED`), `reason`, `command` (parsed against a closed argv allowlist with no shell metacharacters, unknown flags, duplicates, positional arguments, or `--`: for non-field scenarios, optional `env` / `VAR=VAL` prefix, optional Python interpreter with zero-arg flags `-B`, `-u`, `-I`, `-E`, `-s`, `-S` only, relative script path `rehearse_autonomous_care.py` or `tools/rehearse_autonomous_care.py` with optional `./`, required scenario and `--platform <platform>` flags, and optional `--case <name>` on case entries plus `--out`, `--output`, `--receipts`, `--receipts-dir`, `--vault`, `--work-dir`, `--json`, `--quiet`/`-q`; for `field-30d-observation`, optional `env` prefix, `brain`/`brain.exe` or `python -m brain`, optional global `--vault` and `--role host`, `health-report`, required `--days <N>` with `N >= 30` and `--json`, plus optional `--out`, `--output`, `--quiet`/`-q`), `counts` (`cases`, `errors`, `skipped`, plus `FIELD_COUNT_KEYS` for `field-30d-observation`), `candidate_sha256`, `fixture_sha256`, and for `PASSED` receipts: `executed_at` (timezone-aware UTC ISO-8601, bounded to `<= --today` or UTC today when `--today` is omitted), `exit_code` (`0`), strict platform-pinned `host` (`os`, `scheduler`, `arch`, `os_version`, `host_id_sha256`, plus `python_version` or `client_version`), `evidence_file` (unique relative `.json` path inside `receipts_dir`), `evidence_sha256`, and `attestation_hmac_sha256` (HMAC-SHA256 over canonical receipt + evidence digest using the external attestation key).
   - **Evidence JSON fields (`autonomous-care-evidence/1`):** exact copies of receipt binding fields plus `cases` (one entry per executed case with unique `name`, scenario/platform-bound `command` with optional matching `--case <name>`, `started_at <= finished_at`, `exit_code: 0`, `passed: true`, `stdout_bytes > 0`, non-empty `stdout_sha256`, and `assertions` whose union equals 100% of that scenario's frozen assertions in `journeys.json`). For `field-30d-observation`, also embed `health_report` (`window_start`, `window_end` with `30 <= days_observed <= (window_end - window_start).days + 1 <= requested --days`, ending on the UTC date of `executed_at`, and integer counts matching the receipt).
   - Zero private paths (`/Users/`, `/home/`, `C:\Users\`), usernames, vault names, or note content.
5. **Return receipts** over the same local channel into the plan's `_evidence/autonomous-care/receipts/` folder and verify with:
   ```bash
   python3 tools/check_autonomous_care.py \
     --receipts <path-to-receipts> \
     --candidate-sha256 <wheel-or-source-sha256> \
     --attestation-key <path-to-external-key>
   ```
6. **Acceptance review verification (`--check-acceptance`):** `_evidence/acceptance-review.md` must declare single, line-anchored fields for `authorized_pilot_enrollment_date`, `C1`..`C6`, `CLOSEOUT`, and (when any criterion is `ACHIEVED` or `CLOSEOUT: DONE`) `receipts_dir` (a relative path staying inside the review folder with no symlink escape, or CLI `--receipts`) plus optional `candidate_sha256` (verified against CLI `--candidate-sha256`, or checkout `src/brain` SHA-256 when omitted; the review can never override the target build). Receipt filtering uses structured fault categories (`integrity`, `failed`, `missing`, `never_checked`) rather than formatted message prefixes, and receipt files escaping `receipts_dir` via symlink fail as integrity errors. Every `ACHIEVED` criterion is verified against attested `PASSED` receipts (including the `field-30d-observation` receipt and observation window for `C6: ACHIEVED`). Early `CLOSEOUT: DONE` before `max(2027-01-31, authorized_pilot_enrollment_date + 30 days)` requires an open C6 follow-up entry in the follow-up ledger whose tokenized command invokes `brain health-report --days >=30 --json`.

## 5. TUF 1.0 Release Policy, Private Pilot Isolation, and Withdrawal (RELEASE-11)

### 5.1 TUF 1.0 Metadata Verification (`src/brain/update/_tuf_core.py`, `src/brain/update/release_policy.py`)

Capable clients verify signed release eligibility using TUF 1.0 role metadata (`root -> timestamp -> snapshot -> targets`) over strict canonical JSON and `cryptography` Ed25519 primitives:

- **Explicit bootstrap root:** Trust always starts from an explicit out-of-band bootstrap root (`EMBEDDED_BOOTSTRAP_ROOT` or local pilot enrollment `bootstrap_root`). Clients never bootstrap from an implicit cached `root.json`.
- **Incremental `N -> N+1` threshold root rotation:** Each rotation step verifies threshold distinct `keyid` signatures under both `root_N` and `root_{N+1}` (deduplicating repeated signatures from the same key). When `timestamp` or `snapshot` keys or thresholds change, cached `timestamp.json`, `snapshot.json`, and `targets.json` are cleared immediately before refreshing. Each network refresh caps remote root fetches at `MAX_ROOT_ROTATIONS` (32), while the local cache reader walks the entire persisted `root-chain/` from the explicit bootstrap root without stopping at 32.
- **Freshness, anti-replay, and clock protection:** Clients reject expired metadata (`feed_expired`), monotonic version rollbacks on `timestamp`, `snapshot`, or `targets` (`replay_rejected`), and backward host clock jumps behind the last verified UTC watermark (`clock_error`).
- **Host-lock cache serialization:** All reads and updates to host-private `$BRAINIAC_HOME/tuf-cache/` serialize under `release-policy.lock` (`writer_lock`) plus an in-process thread lock so concurrent vaults on one host never race.
- **Artifact SHA-256 binding:** Wheel and workspace archive downloads verify exact byte length and SHA-256 against signed `targets.json` before atomic placement.

### 5.2 Private Pilot Enrollment, Registry Lookup, and Workspace Archives

- **Local-only opt-in:** `enroll_pilot` writes `$BRAINIAC_HOME/pilot-enrollment.json` (`0o600`, `opt_in_local_only: true`, `uploads_identity: false`) without uploading any host or user identity. Forbidden identity keys fail closed.
- **Authenticated private feed:** Optional Bearer authentication reads from a host-private token file (`auth_token_file`) or `BRAIN_PILOT_FEED_TOKEN`, uses single-origin enforcement that refuses cross-origin redirects, and never passes tokens on installer command lines.
- **Empty-cache bootstrap:** `brain.doctor.staging.fetch_release_candidate_detailed` routes locally enrolled hosts to the private pilot TUF feed, and `brain._support.workspace_release.acquire` resolves private workspace archives through `release_policy.resolve_workspace_archive` (requiring exact digest/size parity with the signed wheel manifest). Enrolled hosts authenticate and install from an empty cache with zero public PyPI or GitHub Release calls.

### 5.3 Attestation vs Eligibility Separation and A-03 Caller Split

- **Publisher attestation (`brain.security.attestation`):** Proves *where* bytes came from (`verify_publisher` for public PyPI PEP 740 Trusted Publisher provenance; `verify_pilot_artifact_origin` for private pilot TUF targets).
- **Release eligibility (`brain.update.release_policy`):** Proves whether a version is currently eligible for this host (unexpired, non-replayed, pilot-gated, and not withdrawn), and rechecks fresh signed eligibility under `update.lock` immediately before switching.
- **A-03 caller split preserved:** Unattended scheduled maintenance (`UpdateOpsService._maybe_auto_update` -> `_auto_update_after_recovery`) enforces both `_hold_ineligible` and `_hold_unattested`. Attended `brain update` calls `run_update` directly and never routes through the unattended gate.
- **Offline repair preservation:** A stale, missing, replayed, clock-skewed, invalid, or withdrawn policy preserves the installed working version, consumes no install retry attempt, and still allows verified offline component/workspace repairs from local cache.

### 5.4 Independent Publication Approval, Post-Activation Rollback, and Residual Risk

- **Pilot gate and independent approval:** Failure of any independent pilot scenario (`clean_install`, `previous_version_upgrade`, `recovery`) automatically blocks promotion (`pilot_check_failed`). Public promotion requires separate explicit human approval bound to canonical artifact digests, and withdrawal uses a cryptographically distinct authority key.
- **Post-activation compatible rollback (`src/brain/update/transaction.py`, `src/brain/update/rollback.py`):** Program snapshots record verification state, tree SHA-256 digest, and migration barrier metadata (`data_schema_version`, `migration_barrier_seq`). `confirm_post_activation` binds confirmation to the exact activated version, channel, and artifact SHA-256 digest, funnels every rejection or callback exception into rollback or an explicit safe hold (`held=True`), retains the verified compatible snapshot until post-activation checks pass, restores only a verified intact compatible snapshot on failure or late withdrawal, never reverses user writes in vaults, and holds safely (`incompatible_rollback_held`) instead of automatically crossing an irreversible data migration recorded in `$BRAINIAC_HOME/migration-barrier.json`.
- **Residual risk for older clients (`<= 0.25.4`):** Clients at `0.25.4` or earlier follow public PyPI `info.version` directly and do not verify TUF release policy metadata. Pilot candidates must therefore never be published to public PyPI, npm, or GitHub Releases. If a public stable release must be stopped for older clients, operators must combine signed TUF withdrawal (for capable clients) with PyPI yank, npm deprecation, and a superseding patch release.
- **Operational gap (live metadata hosting):** Live production TUF metadata hosting is not yet provisioned (`LIVE_METADATA_HOSTING_PROVISIONED = False`). Live rollout remains closed until production metadata hosting and offline root keys are deployed and verified; all capable-client replay, rotation, and withdrawal checks in S11 are proven against the private local synthetic TUF feed.
- **Optional future `python-tuf` adoption:** Replacing the minimal stdlib+`cryptography` TUF 1.0 verifier with `python-tuf` (`tuf>=7.0.0`, after checking its Python 3.10 support against `requires-python = ">=3.10"`) is deferred as a separate, pre-approved dependency change outside this locked session (`pyproject.toml`, `requirements.lock`, and `uv.lock` remain frozen).
