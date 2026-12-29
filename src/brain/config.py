"""Path + location policy for the brain engine.

The derived SQLite index lives under a per-user **application-data** directory,
NOT under Documents/Desktop (Windows Controlled-Folder-Access protected paths) —
CORE-01 hardening. The index is derived and disposable; delete-and-rebuild from
`vault/` is always safe, so its exact location is policy, not truth.

Resolution order for the index directory:
  1. ``$BRAIN_INDEX_DIR``                  (explicit override; tests use this)
  2. Windows  : ``%LOCALAPPDATA%\\profile-a-brain``
  3. macOS    : ``~/Library/Application Support/profile-a-brain``
  4. Linux/*  : ``$XDG_DATA_HOME/profile-a-brain`` or ``~/.local/share/...``

Per-vault isolation (0.3.0): under the app-data base, each vault gets its own
subdirectory ``vaults/<name>-<hash8>/`` derived from the resolved vault path —
N vaults on one machine get N independent indexes + audit chains with no env
var to remember. ``$BRAIN_INDEX_DIR`` still overrides completely (no nesting).
``$BRAIN_APP_DATA_DIR`` is the other half of that pair: it moves the BASE and
keeps the nesting, so N vaults stay independent under a relocated parent.
"""
from __future__ import annotations

import os
from pathlib import Path

from ._support.vault_paths import (  # noqa: F401  (facade re-export)
    APP_NAME as APP_NAME,
    INDEX_FILENAME as INDEX_FILENAME,
    ROLE_HOST as ROLE_HOST,
    ROLE_VM as ROLE_VM,
    SECURE_FILE_MODE as SECURE_FILE_MODE,
    VaultNotFoundError as VaultNotFoundError,
    _app_data_base as _app_data_base,
    _legacy_index_slug as _legacy_index_slug,
    _vault_id_path as _vault_id_path,
    app_data_base as app_data_base,
    brain_runtime_dir as brain_runtime_dir,
    default_audit_log as default_audit_log,
    default_index_dir as default_index_dir,
    ensure_index_dir as ensure_index_dir,
    index_dir as index_dir,
    index_path as index_path,
    key_folder as key_folder,
    migrate_index_location as migrate_index_location,
    role as role,
    secure_file_permissions as secure_file_permissions,
    vault_id as vault_id,
    vault_root as vault_root,
    vault_slug8 as vault_slug8,
)

#: Filename of the published read-only snapshot DB (``brain.snapshot`` re-uses it).
SNAPSHOT_DB = "index.snapshot.sqlite"
SNAPSHOT_MANIFEST = "snapshot.manifest.json"
#: A real manifest is under 2 KB. The Cowork VM can put a huge file in its place.
SNAPSHOT_MANIFEST_MAX_CHARS = 1 << 20

MANAGED_ENV = "BRAIN_MANAGED"


def is_managed() -> bool:
    """Corporate lockdown mode (``$BRAIN_MANAGED=1``, set by MDM/endpoint policy).

    When on, the endpoint cannot self-modify or accept ad-hoc key custody:
    ``brain update`` self-update is refused, and the env/shell key-custody
    sources (``BRAIN_AUDIT_KEY_PEM/CMD``, ``BRAIN_ENCRYPTION_KEY/CMD``) are
    ignored. Both keys then come from their key files (ADR-0017), each imported
    once from the OS keystore when no file exists. Addresses the cross-family review's supply-chain + shell-custody
    conditions. A no-op (default off) on an unmanaged personal machine."""
    return os.environ.get(MANAGED_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def apply_role_embedder_policy(resolved_role: str) -> None:
    """The VM leg fails CLOSED on a dead embedder by default (DV-03, 2026-07-09).

    A Cowork VM that silently answered semantic queries with random HASH vectors
    (onnxruntime missing in the zero-install shim's python) is the exact failure
    this guards: ``role=vm`` defaults ``$BRAIN_REQUIRE_REAL_EMBEDDER=1`` so the
    implicit hash fallback RAISES instead of degrading. It is a no-op whenever a
    real embedder is present (the flag only bites on a dead one), and lexical
    verbs (``grep``/``bases-query``) never embed, so they keep working — only the
    semantic path (``search``/``hybrid-search``) fails loud. Skipped when the
    operator explicitly chose hash (``$BRAIN_EMBEDDER=hash``) or already pinned
    the flag either way. Host leg is unchanged (warns, never fails closed)."""
    if resolved_role != ROLE_VM:
        return
    if os.environ.get("BRAIN_EMBEDDER", "").strip().lower() == "hash":
        return
    os.environ.setdefault("BRAIN_REQUIRE_REAL_EMBEDDER", "1")



def vault_relative_path(abs_path: str | os.PathLike[str] | None) -> str:
    """``path`` relative to the vault root (SF-02); falls back to ``abs_path`` unchanged when unresolvable — never raises."""
    if not abs_path:
        return ""
    try:
        return Path(abs_path).resolve().relative_to(vault_root()).as_posix()
    except (VaultNotFoundError, ValueError):
        return str(abs_path)


def nightly_label(vault: str | os.PathLike[str] | None = None) -> str:
    """launchd label (macOS) for this vault's nightly maintenance task, made
    PER-VAULT. Keep an existing label across moves so two jobs cannot
    serve the same vault. The legacy single label
    ``com.profile-a-brain.daily-brief`` is migrated away from on next install."""
    from ._support.launch_jobs import matching_jobs
    matches = matching_jobs(vault)
    if len(matches) == 1:
        return matches[0].stem
    return f"com.brainiac.nightly.{vault_slug8(vault)}"


def nightly_plist_path(vault: str | os.PathLike[str] | None = None, *,
                       launch_agents_dir: str | os.PathLike[str] | None = None) -> Path:
    """Where this vault's nightly launchd plist is INSTALLED (macOS).

    THE one resolver. ``scripts/install-brief-mac.sh`` writes the file and
    reads the same ``$BRAIN_LAUNCH_AGENTS_DIR`` override, so a test (or a
    sandboxed install) that redirects one redirects both --- without it a test
    that merges a sweep dir would read, back up and rewrite the developer's
    REAL LaunchAgents plist. ``launch_agents_dir=`` is the injected form for
    callers that already hold the directory (``brain provision-local``).
    """
    base = launch_agents_dir or os.environ.get("BRAIN_LAUNCH_AGENTS_DIR")
    root = (Path(base).expanduser() if base
            else Path.home() / "Library" / "LaunchAgents")
    from ._support.launch_jobs import matching_jobs
    matches = matching_jobs(vault, root)
    return matches[0] if len(matches) == 1 else root / f"com.brainiac.nightly.{vault_slug8(vault)}.plist"


def snapshot_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """Dir holding the read-only published snapshot (DB + manifest)."""
    override = os.environ.get("BRAIN_SNAPSHOT_DIR")
    if override:
        return Path(override).expanduser()
    return brain_runtime_dir(vault) / "snapshot"


def snapshot_db_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Absolute path to the read-only snapshot DB the VM ``brain`` reads."""
    return snapshot_dir(vault) / SNAPSHOT_DB


def capture_inbox_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """Writable dir the VM drops capture drafts into (host drains it on invoke).

    Lives under ``.brain/`` so it is host-visible on the shared mount AND
    excluded from ``scan_vault`` — a draft is never auto-indexed; only the host
    promotes it (sign + index) via drain-on-invoke.
    """
    override = os.environ.get("BRAIN_CAPTURE_INBOX")
    if override:
        return Path(override).expanduser()
    return brain_runtime_dir(vault) / "capture-inbox"


def memory_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """Session-memory dir (ADR-0003 Ruling 4, MEM-01/02) — handoff.md, hot.md,
    lessons.md, archive/. Host-only, never indexed (under ``.brain/``)."""
    return brain_runtime_dir(vault) / "memory"


def brief_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """Generated HTML brief/digest dir (AUT-01/AUT-03, ADR-0003 Ruling c) —
    gitignored, local, snapshot-adjacent (under ``.brain/``). HOST-ONLY: never
    committed, never published into the VM snapshot."""
    return brain_runtime_dir(vault) / "brief"


def recommendations_open_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Open-recommendations JSONL (MEM-03) — one JSON object per line, lifecycle
    ``open -> surfaced -> (resolved, removed here + logged)``."""
    return memory_dir(vault) / "recommendations-open.jsonl"


def maintain_state_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Per-branch ``brain maintain`` state (ADR-0003 Ruling 5/d) — ONE file
    serving both the catch-up last-run markers and the heartbeat (last
    attempt/status/consecutive-failures per branch). Read by
    ``.claude/hooks/session-start.sh`` for the stale-nightly warning."""
    override = os.environ.get("BRAIN_MAINTAIN_STATE")
    if override:
        return Path(override).expanduser()
    return brain_runtime_dir(vault) / "maintain-state.json"


def maintain_lock_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Single-runner lock for ``brain maintain`` (HARDENED:codex) — a second
    concurrent run skips with a logged notice instead of racing the first."""
    return brain_runtime_dir(vault) / "maintain.lock"


SPEND_LIMIT_DIR_ENV = "BRAIN_SPEND_LIMIT_DIR"


def spend_limit_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """Host-private shared directory for the optional monthly spending limit
    config, atomic ledger, and cross-process lock (CONTROL-07).

    Shared across ALL vaults on this host (not per-vault), proven outside
    every VM-visible mount so an untrusted VM session cannot raise the cap or
    erase settled/reserved charges. Fails closed with ``HostPathUnsafe`` if
    the resolved directory is unsafe — never silently switches to a different
    directory, which would hide an existing policy or ledger. Resolution only —
    creation is the writer's job."""
    override = os.environ.get(SPEND_LIMIT_DIR_ENV, "").strip()
    target = Path(override).expanduser() if override else host_private_base() / "spend-limit"
    return proven_off_all_mounts(target, vault, what="spend limit store")


def spend_limit_state_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Host-private shared atomic monthly spending policy and ledger file."""
    return spend_limit_dir(vault) / "state.json"


def spend_limit_lock_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Host-private cross-process lock serializing spending state mutations."""
    return spend_limit_dir(vault) / "ledger.lock"

# Host-private / per-surface path resolution lives in config_hostpaths.py
# since the 2026-08-16 size ratchet; re-exported so every `brain.config.<name>`
# caller is unchanged.
from .config_hostpaths import (  # noqa: E402,F401  (facade re-export)
    _LOCK_FALLBACK_REPORTED as _LOCK_FALLBACK_REPORTED,
    _REGISTRY_HOME_ENV as _REGISTRY_HOME_ENV,
    _declared_workspace_roots as _declared_workspace_roots,
    _ensure as _ensure,
    _health_history_root as _health_history_root,
    HostPathUnsafe as HostPathUnsafe,
    WORKSPACE_ROOT_ENV as WORKSPACE_ROOT_ENV,
    all_registered_vm_visible_roots as all_registered_vm_visible_roots,
    anchor_dir as anchor_dir,
    audit_drift_dispositions_dir as audit_drift_dispositions_dir,
    audit_drift_dispositions_path as audit_drift_dispositions_path,
    collect_private_state_warnings as collect_private_state_warnings,
    cos_ops_dir as cos_ops_dir,
    cos_run_records_dir as cos_run_records_dir,
    egress_ring_pin_path as egress_ring_pin_path,
    golden_probes_pin_path as golden_probes_pin_path,
    graph_build_failed_marker_path as graph_build_failed_marker_path,
    graph_dir as graph_dir,
    graph_json_path as graph_json_path,
    graph_manifest_path as graph_manifest_path,
    health_archive_dir as health_archive_dir,
    health_history_lock_path as health_history_lock_path,
    health_history_path as health_history_path,
    health_sparse_path as health_sparse_path,
    host_lock_dir as host_lock_dir,
    host_private_base as host_private_base,
    maintain_state_private_path as maintain_state_private_path,
    proven_off_all_mounts as proven_off_all_mounts,
    proven_off_mount as proven_off_mount,
    supersede_journal_path as supersede_journal_path,
    vm_visible_roots as vm_visible_roots,
    warn_if_lock_dir_fallback as warn_if_lock_dir_fallback,
    writer_lock_path as writer_lock_path,
)
