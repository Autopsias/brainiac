"""Host-private and per-surface path resolution (mount-boundary rules)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from ._support import vault_paths as _vp
from ._support.mount_rules import (  # noqa: F401  (re-export: ADR-0015 surface)
    WORKSPACE_ROOT_ENV as WORKSPACE_ROOT_ENV,
    _REGISTRY_HOME_ENV as _REGISTRY_HOME_ENV,
    _declared_workspace_roots as _declared_workspace_roots,
    all_registered_vm_visible_roots as all_registered_vm_visible_roots,
    proven_off_all_mounts as proven_off_all_mounts,
    proven_off_mount as proven_off_mount,
    vm_visible_roots as vm_visible_roots,
)
from ._support.vault_paths import (  # noqa: F401  (re-export: ADR-0015 surface)
    HostPathUnsafe as HostPathUnsafe,
    app_data_base as app_data_base,
    brain_runtime_dir as brain_runtime_dir,
    index_dir as index_dir,
    index_path as index_path,
    secure_file_permissions as secure_file_permissions,
    vault_root as vault_root,
    vault_slug8 as vault_slug8,
)

def host_private_base() -> Path:
    """The host-controlled root for state a Cowork VM must not reach at all.

    An explicit ``$BRAIN_INDEX_DIR`` (host CONFIGURATION, not vault content)
    else the per-user app-data base. Deliberately NOT ``index_dir``, which is
    keyed on the mount-resident ``.brain/vault-id`` — a file the VM can
    rewrite. ONE definition, shared by the COS approved queue, the per-ledger
    append locks and the single-writer lock below.

    ``$BRAIN_INDEX_DIR`` is host-wide configuration and MUST be set identically
    in every context that writes a given vault (see ``docs/cos-ops.md`` INT-05).
    That is not a second identity for the lock: the lock protects the sqlite
    index, ``$BRAIN_INDEX_DIR`` IS where that index lives, so lock and index can
    never disagree about which index is being protected — two contexts with
    different values are writing different indexes."""
    override = os.environ.get("BRAIN_INDEX_DIR")
    return Path(override).expanduser() if override else _vp._app_data_base()


def host_lock_dir(vault: str | os.PathLike[str] | None = None, *,
                  create: bool = False) -> Path:
    """The off-mount directory every host lockfile lives in (0700).

    Resolution ONLY by default. A name-resolution function that mkdirs and
    chmods as a side effect materialises host state from any caller that merely
    wanted the path — including the read-side ``update-probe`` liveness check —
    so creation is the acquisition path's job (``brain.lock.writer_lock``).

    The resolved directory is PROVEN off every VM-visible root: an override (or
    a symlink) landing inside the mounted workspace would put the lockfile back
    under VM control, where the locked inode can be unlinked and replaced and
    ``flock`` stops excluding anything.

    When ``$BRAIN_INDEX_DIR`` is misconfigured onto the mount the lock does NOT
    follow it there and does not take the whole write path down with it: it
    falls back to the per-user app-data base, which is host-controlled by
    construction. Refusing outright would be fail-closed for the lock and
    fail-BROKEN for everything else — the approved queue already refuses that
    misconfiguration on its own (``cos.approved_queue_root``), and a lock that
    is unconditionally off the mount is the property INT-05 needs. If even the
    app-data base resolves onto the mount, that is unrecoverable and raises.

    The fallback is DIAGNOSED, not silent — but by ``warn_if_lock_dir_fallback``
    below, called from the ACQUISITION path, for the same reason creation lives
    there: a plain name resolution must leave no trace."""
    try:
        return _ensure(proven_off_mount(host_private_base() / "locks", vault,
                                        what="host lock dir"), create)
    except HostPathUnsafe:
        return _ensure(proven_off_mount(_vp._app_data_base() / "locks", vault,
                                        what="host lock dir (app-data fallback)"),
                       create)


#: (vault, reason) pairs already reported in THIS process. Marked BEFORE the
#: defect is written: ``cos.log_defect`` appends under an append lock, which
#: resolves through ``host_lock_dir`` again.
_LOCK_FALLBACK_REPORTED: set[tuple[str, str]] = set()


def collect_private_state_warnings(
    vault: str | os.PathLike[str] | None = None,
    *,
    hooks: tuple[object, ...] | None = None,
) -> list[str]:
    """Collect host-private state warnings from approved host hooks."""
    from . import host_hooks as _host_hooks

    vroot = vault_root(vault)
    loaded = _host_hooks.load_host_hooks(vault=vroot) if hooks is None else hooks
    warnings: list[str] = []
    for provider in _host_hooks.providers_with(loaded, "private_state_warnings"):
        try:
            got = _host_hooks.call_hook_method(
                provider, "private_state_warnings", vroot, default=[],
            ) or []
            warnings.extend(str(item) for item in got if item)
        except Exception as exc:  # noqa: BLE001 — non-silent diagnostic
            warnings.append(
                f"host hook {getattr(provider, 'name', 'unknown')} "
                f"private_state_warnings failed: {type(exc).__name__}: {exc}"
            )
    return warnings


def warn_if_lock_dir_fallback(vault: str | os.PathLike[str] | None = None) -> None:
    """Diagnose an index directory that pushed the writer lock to app-data.

    Round 3: the fallback keeps the LOCK off the mount, but ``index_path()``
    still points at the mounted sqlite — so the write path continues against a
    VM-writable index under a host lock. That was visible only as an
    approved-queue refusal on some other code path. Now the lock's own
    acquisition says it, once per (process, reason). Never raises: a diagnosis
    that can break the write path is worse than the thing it diagnoses."""
    try:
        proven_off_mount(host_private_base() / "locks", vault,
                         what="host lock dir")
        return
    except HostPathUnsafe as exc:
        reason = str(exc)
    except Exception:  # noqa: BLE001
        return
    key = (str(vault or os.environ.get("BRAIN_VAULT", "")), reason)
    if key in _LOCK_FALLBACK_REPORTED:
        return
    _LOCK_FALLBACK_REPORTED.add(key)
    message = (
        f"$BRAIN_INDEX_DIR is on the mount, so the writer lock fell back to "
        f"the app-data base: {reason} The INDEX itself did NOT move — it is "
        f"still the VM-writable path — so repoint $BRAIN_INDEX_DIR at a "
        f"host-only directory.")
    try:
        from . import host_hooks as _host_hooks

        loaded = _host_hooks.load_host_hooks(vault=Path(vault) if vault else None)
        extra = collect_private_state_warnings(vault, hooks=loaded)
        full_message = message if not extra else f"{message} ({'; '.join(extra)})"
        hooks = _host_hooks.providers_with(loaded, "log_ingest_defect")
        if hooks:
            for provider in hooks:
                _host_hooks.call_hook_method(
                    provider, "log_ingest_defect",
                    vault_root(vault), "host-lock-dir-fallback", full_message,
                )
        else:
            sys.stderr.write(f"brain: host-lock-dir-fallback: {full_message}\n")
    except Exception:  # noqa: BLE001 — diagnosis must never break the lock path
        pass


def _ensure(d: Path, create: bool) -> Path:
    if create:
        d.mkdir(parents=True, exist_ok=True)
        secure_file_permissions(d, 0o700)
    return d


def writer_lock_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Single-writer advisory lock (CC-02) between the hourly scheduled job
    and a hand-run CLI write — covers sync/rebuild/maintain/snapshot/restore,
    ALL of which mutate the same index file. Distinct from
    ``maintain_lock_path`` (that one is a single-*maintain*-runner lock, a
    narrower concept); this one gates the index file itself. NEVER created on
    a read path or the VM leg.

    OFF THE MOUNT (INT-05). It used to be ``<vault>/.brain/writer.lock``,
    beside the vault a Cowork VM session can write: unlink the inode while one
    holder has it, drop a replacement at the same name, and a second holder
    locks the NEW inode and runs concurrently — two writers on one sqlite
    index, which is the exact exposure that moved the per-ledger append lock
    off the mount first. Open-time checking cannot fix that; being unreachable
    can. Keyed by vault identity so two vaults never share one lock."""
    return host_lock_dir(vault) / f"writer-{vault_slug8(vault)}.lock"


def supersede_journal_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """The crash journal for an unfinished ``supersede``/``unsupersede``.

    OFF THE MOUNT (ENF-01, adversarial review round 3, 2026-08-10). It used to
    be ``<vault>/.brain/supersede-pending.json``, and it does not hold a hash
    or a marker — it holds BOTH NOTES' COMPLETE PRE-IMAGES, because rolling a
    half-written version chain back means writing those bytes again. On the
    VirtioFS mount that is unrestricted note text — Confidential, Restricted
    or MNPI — sitting outside the classification egress gate, readable by the
    untrusted Cowork VM leg. It was a narrow window while a failed journal was
    deleted on sight; making an unparseable journal PERSIST (the round-2 fix)
    turned the window into "until a human notices".

    Same treatment and same helper as the COS approved queue (INT-01), the
    attachment acceptance anchors (INT-04), the single-writer lock (INT-05)
    and the drift dispositions above: being unreachable is the control.
    Falls back to the app-data base exactly as ``host_lock_dir`` does when
    ``$BRAIN_INDEX_DIR`` is misconfigured onto the mount — the fallback is
    host-controlled by construction, so the confidentiality property holds,
    and refusing outright would take every supersession down with it.
    Keyed by vault identity so two vaults never share one journal."""
    try:
        d = proven_off_mount(host_private_base() / "supersede", vault,
                             what="supersede crash journal store")
    except HostPathUnsafe:
        d = proven_off_mount(_vp._app_data_base() / "supersede", vault,
                             what="supersede crash journal store (app-data fallback)")
    return d / f"supersede-pending-{vault_slug8(vault)}.json"


def golden_probes_pin_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """The host-private frozen copy of ``<vault>/eval/golden-probes.json`` (F127).

    OFF THE MOUNT. The live probes file sits in the vault, which a Cowork VM
    can write, so the golden fold scores THIS copy and refuses a live file that
    no longer matches it (``folds/golden.py``). Same treatment, helper and
    app-data fallback as the supersede crash journal above; keyed by vault
    identity so two vaults never share one pin."""
    try:
        d = proven_off_mount(host_private_base() / "golden-pin", vault,
                             what="golden probes pin store")
    except HostPathUnsafe:
        d = proven_off_mount(_vp._app_data_base() / "golden-pin", vault,
                             what="golden probes pin store (app-data fallback)")
    return d / f"golden-probes-{vault_slug8(vault)}.json"


def egress_ring_pin_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """The host-private pin of this vault's outbound-guard decoder ring (F17).

    OFF THE MOUNT. ``overlay/keywords*/`` sits in the vault, which a Cowork VM
    can write, so ``overlay_keywords.resolve_egress_keyword_tiers`` keeps every
    term this pin has seen at the highest tier it has seen it at. Same
    treatment, helper and app-data fallback as the golden probes pin above;
    keyed by vault identity so two vaults never share one pin."""
    try:
        d = proven_off_mount(host_private_base() / "egress-ring-pin", vault,
                             what="egress ring pin store")
    except HostPathUnsafe:
        d = proven_off_mount(_vp._app_data_base() / "egress-ring-pin", vault,
                             what="egress ring pin store (app-data fallback)")
    return d / f"egress-ring-{vault_slug8(vault)}.json"


def cos_run_records_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """The COS run manifest / validity / plan-binding store.

    OFF THE MOUNT (gap-05, 2026-08-16). It used to be
    ``<vault>/.brain/cos/host/runs`` — described in three separate docstrings as
    "host-private" and "never VM-writable", which was true of the VM's RULES
    (AGENTS.md §9: no VM_ALLOWED verb writes under ``.brain/``) and false of the
    FILESYSTEM: that path is inside the VirtioFS workspace, and
    ``docs/cos-ops.md`` §2c had already ruled the same directory out for the
    approved queue in as many words — "``.brain/cos/host/`` would NOT do: it is
    visible on that mount, and ``0700`` is only a boundary if the VM runs as a
    different uid AND VirtioFS honours mode bits (neither is established)".

    Five files live here and each is an authority a run is judged BY, not an
    artifact a run writes:

    * ``<run>.json`` — the manifest, which freezes which bundle, which commit
      and which capability digest the run was allowed to be;
    * ``<run>.validity.json`` — the recorded verdict, and ``CLAIMABLE_VERDICTS``
      reads it to decide whether that night's candidates may be bound;
    * ``_cos_plan_binding_<run>.json`` — the record of WHICH frozen plan the
      apply dispatched, the one control standing between a rebuilt plan and a
      clean K1 verdict, and (s10) the remaining forgery path against the
      mutation counters;
    * ``_cos_judged_ledger_<run>.json`` — the digests of the ledger rows and
      pending drafts the host judge wrote, which `build_plan` checks the
      VM-writable ``cos-ops`` copies against (F9);
    * ``_cos_driver_ledger_<run>.json`` — the digests of the ledger rows the
      read pass wrote, which the judge checks its input against (F9).

    Same treatment, same helper and same fallback as the writer lock (INT-05),
    the supersede journal (ENF-01) and the drift dispositions: being
    unreachable is the control, not a mode bit on a mount that may only
    partially honour POSIX bits. Keyed by vault identity so two vaults never
    share one store."""
    try:
        d = proven_off_mount(host_private_base() / "cos-runs", vault,
                             what="COS run record store")
    except HostPathUnsafe:
        d = proven_off_mount(_vp._app_data_base() / "cos-runs", vault,
                             what="COS run record store (app-data fallback)")
    return d / vault_slug8(vault)


# The crash journal lived at ``brain_runtime_dir(vault)/supersede-pending.json``
# until 2026-08-10, and there is deliberately NO resolver for it any more
# (adversarial review round 4). That path is on the VirtioFS mount the
# untrusted Cowork leg can write, the journal's pre-images are replayed through
# the audited ``write_note``, and the unattended hourly ``maintain`` calls the
# recovery path — so a reader for it is an unsigned host write command, not a
# migration. A probe proved it: a planted journal downgraded two MNPI notes to
# Public and signed them into the audit chain. Nothing was pending anywhere on
# the reference host when the reader was removed, so nothing was stranded.


def audit_drift_dispositions_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """Directory holding the INT-02 drift-triage files. Resolution only — the
    writing path creates it, same convention as ``host_lock_dir``."""
    return proven_off_mount(host_private_base() / "audit-drift", vault,
                            what="audit drift disposition store")


def audit_drift_dispositions_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """The file that decides whether post-signing content drift is EXPLAINED.

    OFF THE MOUNT (2026-08-07, Codex cloud security review). It used to be
    ``<vault>/.brain/audit-drift-dispositions.json``, on the VirtioFS mount a
    Cowork VM session can write. That made it a tamper-suppression authority
    sitting in reach of the untrusted leg: a disposition matches on path, issue
    and OBSERVED hash — every one of which is known to whoever just edited the
    note — so adding one record drives ``drift_summary()['unexplained']`` to 0,
    and ``verify_audit`` keeps reporting ``ok`` while a signed note's bytes have
    changed. The signature check cannot catch it; the whole point of the content
    pass was to catch what signatures cannot.

    Same treatment, same reason, and now the same helper as the COS approved
    queue (INT-01), the attachment acceptance anchors (INT-04) and the
    single-writer lock (INT-05): being unreachable is the control, not a
    permission bit on a mount that "may only partially honour POSIX bits".

    Raises :class:`HostPathUnsafe` when the resolved location is VM-visible.
    Callers must treat that as "nothing is explained" — never as a clean bill.
    Keyed by vault identity so two vaults never share one triage file."""
    return audit_drift_dispositions_dir(vault) / f"dispositions-{vault_slug8(vault)}.json"


def maintain_state_private_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """The AUTHORITATIVE ``maintain-state`` copy (F104), OFF THE MOUNT.

    ``<vault>/.brain/maintain-state.json`` sits on the mount a Cowork VM can
    write, yet it decides which date-gated maintain branches run and feeds
    every liveness/regression alarm for them: a VM that writes
    ``last_run: today`` there silences both. The engine now reads this copy
    (``brain.maintenance.state_store``) and treats the mount file as a display
    projection, the rule ``remediation_state`` already follows.

    Keyed by the path-derived vault identity, never by ``index_dir`` (which
    follows the mount-resident ``.brain/vault-id``). Same helper and same
    app-data fallback as the supersede journal. Raises
    :class:`HostPathUnsafe` only when even the fallback is VM-visible."""
    try:
        d = proven_off_mount(host_private_base() / "maintain-state", vault,
                             what="maintain state store")
    except HostPathUnsafe:
        d = proven_off_mount(_vp._app_data_base() / "maintain-state", vault,
                             what="maintain state store (app-data fallback)")
    return d / f"maintain-state-{vault_slug8(vault)}.json"


def graph_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """GRF-01 discovery-graph runtime artifacts (ADR-0003 Ruling 6/(a)) —
    gitignored, host-only, never published into the VM snapshot. Holds the
    published ``graph.json`` + its corpus-drift ``manifest.json``, and (only on
    a failed/partial build) a ``BUILD_FAILED.json`` marker written to a path
    SEPARATE from the consumable ``graph.json`` (HARDENED:codex)."""
    return brain_runtime_dir(vault) / "graph"


def graph_manifest_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Per-note content-hash manifest the drift gate compares against."""
    return graph_dir(vault) / "manifest.json"


def graph_json_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """The published, non-authoritative discovery graph."""
    return graph_dir(vault) / "graph.json"


def graph_build_failed_marker_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """A failed/partial build's marker — NEVER the consumable ``graph.json``
    path, so a partial build can never be mistaken for a valid publish."""
    return graph_dir(vault) / "BUILD_FAILED.json"


def _health_history_root(vault: str | os.PathLike[str] | None = None) -> Path:
    """Directory holding ``health-history.jsonl`` + its lock + archive
    segments. Honors ``$BRAIN_HEALTH_HISTORY`` (the override's PARENT dir
    becomes this root) so the lock and archive dir never drift from the
    actual history file location — fix for review finding [5]: they used to
    always resolve under ``brain_runtime_dir`` even when the history file
    itself was overridden elsewhere (e.g. in tests), so a test pointing
    ``$BRAIN_HEALTH_HISTORY`` at a tmp path still rotated/locked against the
    real vault's ``.brain/`` dir."""
    override = os.environ.get("BRAIN_HEALTH_HISTORY")
    if override:
        return Path(override).expanduser().parent
    return brain_runtime_dir(vault)


def health_history_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """OBS-01 per-run health-metrics JSONL — one record per ``maintain`` run.
    Rotated at ~1MB into ``health_archive_dir``."""
    override = os.environ.get("BRAIN_HEALTH_HISTORY")
    if override:
        return Path(override).expanduser()
    return brain_runtime_dir(vault) / "health-history.jsonl"


def health_history_lock_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Dedicated short-lived exclusive lock serializing append+rotation
    (OBS-01 correction 3) — separate from ``maintain_lock_path`` because a
    stale/broken maintain lock must never also jam health-history writes."""
    return _health_history_root(vault) / "health-history.lock"


def health_archive_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """Rotated health-history segments — ``.brain/archive/health-history-*.jsonl``
    (or alongside an overridden ``$BRAIN_HEALTH_HISTORY`` file's own dir)."""
    return _health_history_root(vault) / "archive"


def health_sparse_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Never-rotated sidecar holding ONLY the sparse health metrics
    (``golden_score``, ``synthesis_cost_usd``) whenever they are non-null —
    review finding [7]. The main ``health-history.jsonl`` read is bounded to a
    ~14-day window (fix [6]) which would silently truncate a sparse metric's
    prior observation older than that (golden scores land on a >quarterly
    cadence), disabling its regression check. This sidecar grows ~one line per
    week and is trivially small forever, so it is never windowed or rotated —
    ``health_trend`` reads it in full for the sparse comparisons."""
    return _health_history_root(vault) / "health-sparse.jsonl"


def cos_ops_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """CUT-01E: THE canonical COS operations dir — ``$BRAIN_COS_OPS_DIR`` or
    ``<vault>/.brain/cos``. Host-only by contract (under the gitignored,
    never-indexed, never-exported ``.brain/``), split by PERMISSION into three
    sub-paths (see ``brain.cos``): ``host/`` (host-private), ``shared/``
    (VM-readable projection, host writes), ``drop/`` (VM-writable input, host
    claims). Surfaced by ``brain status --json``."""
    override = os.environ.get("BRAIN_COS_OPS_DIR")
    if override:
        return Path(override).expanduser()
    return brain_runtime_dir(vault) / "cos"


def anchor_dir() -> Path | None:
    """Off-host audit-chain anchor dir (SEC-03), if configured.

    No path lives under the vault by default (anchoring INTO the vault buys
    nothing — see brain.security.anchor). ``None`` means no anchor is configured; the
    scheduled `integrity`/`maintain` check then has no truncation guarantee
    to fold in and says so explicitly (M-2)."""
    override = os.environ.get("BRAIN_ANCHOR_DIR")
    return Path(override).expanduser() if override else None
