"""BrainCore public facade with stable ``brain.core`` imports.

``BrainCore`` is composed from typed services (see
``brain._support.core_protocols``). Every method below delegates to one
collaborator; collaborators reach each other only back through this facade,
so patching a method on an instance (or the class) changes it for every
internal caller.
"""
from __future__ import annotations

import datetime as dt
import os as os
from functools import cached_property
from pathlib import Path
from typing import Callable

from ._shared import (
    DraftDrainService,
    DailyFoldsService,
    DeliverablesFoldsService,
    GoldenOpsService,
    GraphOpsService,
    GraphFoldsService,
    GoldenFoldsService,
    IntakeFoldsService,
    InvariantFoldsService,
    MaintenanceOrchestratorService,
    OrganizationFoldsService,
    PreflightFoldsService,
    PublishFoldsService,
    RemediationFoldsService,
    ReportingFoldsService,
    RetentionFoldsService,
    RetrievalOpsService,
    StatusOpsService,
    UpdateOpsService,
    WatchdogFoldsService,
    WeeklyFoldsService,
    MaintenanceRun,
    Any as Any, AuditChain, BrainIndex, Hit as Hit,
    KeyUnavailable as KeyUnavailable,
    MULTI_GUARD_STRONG_RANK, MULTI_MAX_VARIANTS, MULTI_RRF_K,
    RoleError,
    SupersedeJournalUnreadable, SupersedePreconditionFailed,
    WriterLockBusy,
    classification as classification, config,
    frontmatter as frontmatter,
    safe_slug as safe_slug,
    sha256_text as sha256_text,
    vault_writer_lock,
    _audit_status_summary as _audit_status_summary, _contained_in, _stamp_draft_frontmatter,
)
from ..supersession.durability import (
    SupersedeNotDurable, _fsync_dir_strict, _mkdir_durable,
    _require_durable_replace, _write_atomic_durable, _write_note_durable,
)

from ._supersede_batch import SupersedeBatch
from ._retrieval import CoreRetrievalService
from ._capture import CoreCaptureService
from ._supersession_journal import SupersessionJournalService
from ._supersession import SupersessionTransactionService
from ._audit import CoreAuditService
from ._briefing import CoreBriefingService
from ._health import CoreHealthService
from ._maintenance_state import MaintenanceStateService
from ..remediation import folds as rf
from ..retrieval.rerank import RERANK_TOP_DEFAULT
from .._support.core_protocols import (
    CoreRetrievalProtocol,
    CoreCaptureProtocol,
    SupersessionJournalProtocol,
    SupersessionTransactionProtocol,
    CoreAuditProtocol,
    CoreBriefingProtocol,
    CoreHealthProtocol,
    MaintenanceStateProtocol,
    DraftDrainProtocol,
    DailyFoldsProtocol,
    DeliverablesFoldsProtocol,
    GoldenOpsProtocol,
    GraphOpsProtocol,
    GraphFoldsProtocol,
    GoldenFoldsProtocol,
    IntakeFoldsProtocol,
    InvariantFoldsProtocol,
    MaintenanceOrchestratorProtocol,
    OrganizationFoldsProtocol,
    PreflightFoldsProtocol,
    PublishFoldsProtocol,
    RemediationFoldsProtocol,
    ReportingFoldsProtocol,
    RetentionFoldsProtocol,
    RetrievalOpsProtocol,
    StatusOpsProtocol,
    UpdateOpsProtocol,
    WatchdogFoldsProtocol,
    WeeklyFoldsProtocol,
)
from .. import host_hooks

# HostHookProvider extensions are NEVER imported at module import time so an
# explicit `BrainCore(role="vm")` or `--role vm` never loads external plugins;
# callers inspect `load_core_hook_mixins(role=..., vault=...)` after role
# resolution.


_HOOKED_CORE_CLASSES: dict[tuple[type, tuple[type, ...]], type] = {}


def load_core_hook_mixins(
    *, role: str | None = None, vault: Path | None = None,
) -> tuple[type, ...]:
    """Return optional mixin classes declared by approved host hooks."""
    mixins: list[type] = []
    for provider in host_hooks.load_host_hooks(role=role, vault=vault):
        extra = host_hooks.call_hook_method(provider, "core_mixins", default=()) or ()
        mixins.extend(m for m in extra if isinstance(m, type))
    return tuple(mixins)


def _core_class_with_mixins(base_cls: type, mixins: tuple[type, ...]) -> Any:
    key = (base_cls, mixins)
    cls = _HOOKED_CORE_CLASSES.get(key)
    if cls is None:
        cls = type(f"{base_cls.__name__}WithHooks", (base_cls, *mixins), {})
        _HOOKED_CORE_CLASSES[key] = cls
    return cls

class BrainCore:
    """Host/VM engine facade composed from typed services (``core_protocols``)."""

    _SUPERSEDE_JOURNAL_V = 1
    SUPERSESSION_KEYS_OLD: tuple[str, ...] = ("superseded_by", "superseded_date", "is_latest_version")
    SUPERSESSION_KEYS_NEW: tuple[str, ...] = ("previous_version",)
    vault: Path
    index: BrainIndex
    role: str
    audit: AuditChain | None
    # Set lazily by the audit service; annotation only, so a
    # getattr(self, name, None) still finds it absent until first use.
    _drift_facts_cache: Any

    def __init__(
        self,
        vault: str | Path | None = None,
        index: BrainIndex | None = None,
        audit_log: str | Path | None = None,
        *,
        role: str | None = None,
    ) -> None:
        self.role = config.role(role)
        self.vault = config.vault_root(vault)
        if index is not None:
            self.index = index
        elif self.role == config.ROLE_VM:
            # VM leg reads ONLY the published read-only snapshot — never the
            # authoritative writable index, never WAL.
            self.index = BrainIndex(db_path=config.snapshot_db_path(self.vault),
                                    read_only=True)
        else:
            # Field bug 3: before opening the index/audit dir, migrate a legacy
            # absolute-path-keyed dir onto the move-stable vault-id key so a
            # vault move never re-embeds or forks the audit chain. Best-effort.
            config.migrate_index_location(self.vault)
            self.index = BrainIndex(db_path=config.index_path(self.vault))
        if self.role == config.ROLE_VM:
            # No signing surface AT ALL on the VM: the audit chain (and thus
            # resolve_signing_key) is simply not constructed here.
            self.audit = None
        else:
            log = Path(audit_log) if audit_log else config.default_audit_log(self.vault)
            # Only the vault's OWN log goes into the workspace registry.
            self.audit = AuditChain(log, vault=None if audit_log else self.vault)
        from .. import egress as _egress

        _egress.register_drift_source(self)
        if self.role == config.ROLE_HOST:
            hook_mixins = load_core_hook_mixins(role=self.role, vault=self.vault)
            if hook_mixins:
                missing = tuple(m for m in hook_mixins if not isinstance(self, m))
                if missing:
                    self.__class__ = _core_class_with_mixins(type(self), missing)

    def require_host(self, operation: str) -> None:
        """Raise ``RoleError`` unless this core runs in the host role (ADR-0015 §1.3)."""
        self._require_host(operation)

    def _require_host(self, op: str) -> None:
        if self.role != config.ROLE_HOST:
            raise RoleError(
                f"role={self.role!r} may not {op}; this is a host-broker privilege "
                "(the VM leg is read + draft only). Run on the host."
            )

    def _write_note_durable(self, target: Path, content: str) -> None:
        """Call the public durability seam for supersession note writes."""
        _write_note_durable(target, content)

    def _require_durable_replace(self, what: str) -> None:
        """Call the public durability seam before a supersession transaction."""
        _require_durable_replace(what)

    def _mkdir_durable(self, directory: Path) -> None:
        """Create a durable journal directory through the facade seam."""
        _mkdir_durable(directory, fsync_dir=_fsync_dir_strict)

    # Each collaborator is built on first use, so a core made with
    # ``BrainCore.__new__`` (no __init__) still reaches every method.

    @cached_property
    def _core_retrieval_svc(self) -> CoreRetrievalProtocol:
        return CoreRetrievalService(self)

    @cached_property
    def _core_capture_svc(self) -> CoreCaptureProtocol:
        return CoreCaptureService(self)

    @cached_property
    def _supersession_journal_svc(self) -> SupersessionJournalProtocol:
        return SupersessionJournalService(self)

    @cached_property
    def _supersession_transaction_svc(self) -> SupersessionTransactionProtocol:
        return SupersessionTransactionService(self)

    @cached_property
    def _core_audit_svc(self) -> CoreAuditProtocol:
        return CoreAuditService(self)

    @cached_property
    def _core_briefing_svc(self) -> CoreBriefingProtocol:
        return CoreBriefingService(self)

    @cached_property
    def _core_health_svc(self) -> CoreHealthProtocol:
        return CoreHealthService(self)

    @cached_property
    def _maintenance_state_svc(self) -> MaintenanceStateProtocol:
        return MaintenanceStateService(self)

    @cached_property
    def _draft_drain_svc(self) -> DraftDrainProtocol:
        return DraftDrainService(self)

    @cached_property
    def _daily_folds_svc(self) -> DailyFoldsProtocol:
        return DailyFoldsService(self)

    @cached_property
    def _deliverables_folds_svc(self) -> DeliverablesFoldsProtocol:
        return DeliverablesFoldsService(self)

    @cached_property
    def _golden_ops_svc(self) -> GoldenOpsProtocol:
        return GoldenOpsService(self)

    @cached_property
    def _graph_ops_svc(self) -> GraphOpsProtocol:
        return GraphOpsService(self)

    @cached_property
    def _graph_folds_svc(self) -> GraphFoldsProtocol:
        return GraphFoldsService(self)

    @cached_property
    def _golden_folds_svc(self) -> GoldenFoldsProtocol:
        return GoldenFoldsService(self)

    @cached_property
    def _intake_folds_svc(self) -> IntakeFoldsProtocol:
        return IntakeFoldsService(self)

    @cached_property
    def _invariant_folds_svc(self) -> InvariantFoldsProtocol:
        return InvariantFoldsService(self)

    @cached_property
    def _maintenance_orchestrator_svc(self) -> MaintenanceOrchestratorProtocol:
        return MaintenanceOrchestratorService(self)

    @cached_property
    def _organization_folds_svc(self) -> OrganizationFoldsProtocol:
        return OrganizationFoldsService(self)

    @cached_property
    def _preflight_folds_svc(self) -> PreflightFoldsProtocol:
        return PreflightFoldsService(self)

    @cached_property
    def _publish_folds_svc(self) -> PublishFoldsProtocol:
        return PublishFoldsService(self)

    @cached_property
    def _remediation_folds_svc(self) -> RemediationFoldsProtocol:
        return RemediationFoldsService(self)

    @cached_property
    def _reporting_folds_svc(self) -> ReportingFoldsProtocol:
        return ReportingFoldsService(self)

    @cached_property
    def _retention_folds_svc(self) -> RetentionFoldsProtocol:
        return RetentionFoldsService(self)

    @cached_property
    def _retrieval_ops_svc(self) -> RetrievalOpsProtocol:
        return RetrievalOpsService(self)

    @cached_property
    def _status_ops_svc(self) -> StatusOpsProtocol:
        return StatusOpsService(self)

    @cached_property
    def _update_ops_svc(self) -> UpdateOpsProtocol:
        return UpdateOpsService(self)

    @cached_property
    def _watchdog_folds_svc(self) -> WatchdogFoldsProtocol:
        return WatchdogFoldsService(self)

    @cached_property
    def _weekly_folds_svc(self) -> WeeklyFoldsProtocol:
        return WeeklyFoldsService(self)

    # --- CoreRetrievalService (core._retrieval) ---

    def search(self, query: str, k: int=10) -> list[Hit]:
        return self._core_retrieval_svc.search(query, k)

    def source_freshness(self, newest_hit_date: str, max_tier: str) -> dict[str, Any]:
        return self._core_retrieval_svc.source_freshness(newest_hit_date, max_tier)

    def hybrid_search(self, query: str, k: int=10, *, rerank: bool=False, rerank_top: int=RERANK_TOP_DEFAULT, rrf_k: int=60, rerank_gate: bool | None=None, include_retired: bool=False) -> list[Hit]:
        return self._core_retrieval_svc.hybrid_search(query, k, rerank=rerank, rerank_top=rerank_top, rrf_k=rrf_k, rerank_gate=rerank_gate, include_retired=include_retired)

    def hybrid_search_with_trace(self, query: str, k: int=10, *, rerank: bool=False, rerank_top: int=RERANK_TOP_DEFAULT, rrf_k: int=60, rerank_gate: bool | None=None, include_retired: bool=False):
        return self._core_retrieval_svc.hybrid_search_with_trace(query, k, rerank=rerank, rerank_top=rerank_top, rrf_k=rrf_k, rerank_gate=rerank_gate, include_retired=include_retired)

    def diagnose_target(self, query: str, target_id: str, *, max_tier: str, trace: Any, final_rank: int | None) -> dict[str, Any]:
        return self._core_retrieval_svc.diagnose_target(query, target_id, max_tier=max_tier, trace=trace, final_rank=final_rank)

    def annotate_create_safety(self, query: str, surfaced: list[dict[str, Any]], max_tier: str) -> set[str]:
        return self._core_retrieval_svc.annotate_create_safety(query, surfaced, max_tier)

    def hybrid_search_graph(self, query: str, k: int=10, *, rerank: bool=False, rerank_top: int=RERANK_TOP_DEFAULT, rrf_k: int=60, depth: int=2, graph_weight: float=0.5, seed_flat_top: int=3, flat_pool: int=30, return_trace: bool=False):
        return self._core_retrieval_svc.hybrid_search_graph(query, k, rerank=rerank, rerank_top=rerank_top, rrf_k=rrf_k, depth=depth, graph_weight=graph_weight, seed_flat_top=seed_flat_top, flat_pool=flat_pool, return_trace=return_trace)

    def grep(self, pattern: str, *, k: int=20, regex: bool=False, max_tier: str | None=None, include_retired: bool=False) -> list[dict[str, Any]]:
        return self._core_retrieval_svc.grep(pattern, k=k, regex=regex, max_tier=max_tier, include_retired=include_retired)

    def bases_query(self, filters: dict[str, str] | None=None, *, k: int=50, latest_only: bool=False, as_of: str | None=None) -> list[dict[str, Any]]:
        return self._core_retrieval_svc.bases_query(filters, k=k, latest_only=latest_only, as_of=as_of)

    def dossier(
        self,
        query: str,
        k: int = 12,
        *,
        grade_support: bool = True,
        variants: list[str] | None = None,
        compare_ids: list[str] | tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        return self._core_retrieval_svc.dossier(
            query, k, grade_support=grade_support, variants=variants, compare_ids=compare_ids,
        )

    def graph_expand(self, seeds: list[str], *, depth: int=2, k: int=10, use_ppr: bool=True, use_inferred: bool=False, max_tier: str | None=None) -> dict[str, Any]:
        return self._core_retrieval_svc.graph_expand(seeds, depth=depth, k=k, use_ppr=use_ppr, use_inferred=use_inferred, max_tier=max_tier)

    def get(self, note_id: str) -> dict[str, Any] | None:
        return self._core_retrieval_svc.get(note_id)

    def recent(self, limit: int=10, *, include_retired: bool=False) -> list[dict[str, Any]]:
        return self._core_retrieval_svc.recent(limit, include_retired=include_retired)

    # --- CoreCaptureService (core._capture) ---

    def capture_inbox_dir(self) -> Path:
        return self._core_capture_svc.capture_inbox_dir()

    def draft_capture(self, content: str, *, ident: str | None=None, is_source: bool=False) -> dict[str, Any]:
        return self._core_capture_svc.draft_capture(content, ident=ident, is_source=is_source)

    def rebuild(self, *, json_mode: bool=False) -> dict[str, Any]:
        return self._core_capture_svc.rebuild(json_mode=json_mode)

    def embedder_pending(self) -> bool:
        return self._core_capture_svc.embedder_pending()

    def warmup(self, *, json_mode: bool=False) -> dict[str, Any]:
        return self._core_capture_svc.warmup(json_mode=json_mode)

    def drafts_dir(self) -> Path:
        return self._core_capture_svc.drafts_dir()

    def _draft_sources(self) -> list[Path]:
        return self._core_capture_svc._draft_sources()

    def _drain_sources(self) -> tuple[list[tuple[Path, bool, Any]], list[dict[str, str]]]:
        return self._core_capture_svc._drain_sources()

    def ingest_dropzone(self, *, dry_run: bool=False) -> dict[str, Any]:
        return self._core_capture_svc.ingest_dropzone(dry_run=dry_run)

    def ingest_transcript(self, path: str | Path, *, origin: str, language: str | None=None, document_date: str | None=None, classification: str | None=None) -> dict[str, Any]:
        return self._core_capture_svc.ingest_transcript(path, origin=origin, language=language, document_date=document_date, classification=classification)

    def sync(self, *, drain: bool=True, publish: bool=False, json_mode: bool=False, skip_unchanged: bool=False) -> dict[str, Any]:
        return self._core_capture_svc.sync(drain=drain, publish=publish, json_mode=json_mode, skip_unchanged=skip_unchanged)

    def publish_snapshot(self, dest: str | Path | None=None, *, skip_unchanged: bool=False) -> dict[str, Any]:
        return self._core_capture_svc.publish_snapshot(dest, skip_unchanged=skip_unchanged)

    def restore_index_from_snapshot(self, *, force: bool=False, dry_run: bool=False) -> dict[str, Any]:
        return self._core_capture_svc.restore_index_from_snapshot(force=force, dry_run=dry_run)

    def _restore_index_from_snapshot_locked(self, *, force: bool, dry_run: bool) -> dict[str, Any]:
        return self._core_capture_svc._restore_index_from_snapshot_locked(force=force, dry_run=dry_run)

    def _count_pending_drafts(self) -> int:
        return self._core_capture_svc._count_pending_drafts()

    def write_note(self, rel_path: str, content: str, reason: str='', *, subtree: str | None=None) -> dict[str, Any]:
        return self._core_capture_svc.write_note(rel_path, content, reason, subtree=subtree)

    # --- SupersessionJournalService (core._supersession_journal) ---

    def _supersede_journal_path(self) -> Path:
        return self._supersession_journal_svc._supersede_journal_path()

    _supersede_journal_checksum = staticmethod(SupersessionJournalService._supersede_journal_checksum)

    def _write_supersede_journal(self, journal: dict[str, Any]) -> None:
        return self._supersession_journal_svc._write_supersede_journal(journal)

    def _clear_supersede_journal(self) -> None:
        return self._supersession_journal_svc._clear_supersede_journal()

    def _recover_pending_supersede(self) -> dict[str, Any] | None:
        return self._supersession_journal_svc._recover_pending_supersede()

    def _validate_supersede_journal(self, journal: dict[str, Any], *, unreadable: Any) -> None:
        return self._supersession_journal_svc._validate_supersede_journal(journal, unreadable=unreadable)

    def _validate_supersede_side(self, journal: dict[str, Any], side: str, unreadable: Any) -> None:
        return self._supersession_journal_svc._validate_supersede_side(journal, side, unreadable)

    def recover_pending_supersede(self, *, dry_run: bool=False) -> dict[str, Any] | None:
        return self._supersession_journal_svc.recover_pending_supersede(dry_run=dry_run)

    # --- SupersessionTransactionService (core._supersession) ---

    def supersede(self, old_id: str, new_id: str, *, reason: str='', expect: dict[str, Any] | None=None, reindex: bool=True) -> dict[str, Any]:
        return self._supersession_transaction_svc.supersede(old_id, new_id, reason=reason, expect=expect, reindex=reindex)

    def _require_caller_held_lock(self, verb: str) -> None:
        return self._supersession_transaction_svc._require_caller_held_lock(verb)

    _check_supersede_expect = staticmethod(SupersessionTransactionService._check_supersede_expect)

    def _supersede_locked(self, old_id: str, new_id: str, *, reason: str='', expect: dict[str, Any] | None=None, reindex: bool=True) -> dict[str, Any]:
        return self._supersession_transaction_svc._supersede_locked(old_id, new_id, reason=reason, expect=expect, reindex=reindex)

    def unsupersede(self, old_id: str, new_id: str, *, reason: str='', reindex: bool=True) -> dict[str, Any]:
        return self._supersession_transaction_svc.unsupersede(old_id, new_id, reason=reason, reindex=reindex)

    def _unsupersede_locked(self, old_id: str, new_id: str, *, reason: str='', reindex: bool=True) -> dict[str, Any]:
        return self._supersession_transaction_svc._unsupersede_locked(old_id, new_id, reason=reason, reindex=reindex)

    def open_host(self, *, vault: Path, audit_log: Path | None = None) -> BrainCore:
        """Open a fresh host-role BrainCore for another vault (e.g. backup restore)."""
        return BrainCore(vault=vault, audit_log=audit_log, role="host")

    # --- CoreAuditService (core._audit) ---

    def verify_audit(self, *, check_content: bool=False, public_key_pem: bytes | None=None) -> dict[str, Any]:
        return self._core_audit_svc.verify_audit(check_content=check_content, public_key_pem=public_key_pem)

    def audit_pubkey(self) -> dict[str, Any]:
        return self._core_audit_svc.audit_pubkey()

    def _sync_guard_facts(self) -> dict[str, Any]:
        return self._core_audit_svc._sync_guard_facts()

    def drift_marker(self, path: str, facts: dict[str, Any] | None = None) -> str | None:
        return self._core_audit_svc.drift_marker(path, facts)

    def _drift_marker_facts(self) -> dict[str, Any]:
        return self._core_audit_svc._drift_marker_facts()

    def set_vm_egress_tier(self, tier: str | None) -> dict[str, Any]:
        return self._core_audit_svc.set_vm_egress_tier(tier)

    def anchor_chain(self, anchor_dir: str | Path) -> dict[str, Any]:
        return self._core_audit_svc.anchor_chain(anchor_dir)

    def verify_anchor(self, anchor_dir: str | Path) -> dict[str, Any]:
        return self._core_audit_svc.verify_anchor(anchor_dir)

    def backup(self, dest_dir: str | Path, *, encrypt: bool=True) -> dict[str, Any]:
        return self._core_audit_svc.backup(dest_dir, encrypt=encrypt)

    def restore(self, archive: str | Path, dest_dir: str | Path, *,
                audit_log: str | Path | None=None) -> dict[str, Any]:
        return self._core_audit_svc.restore(archive, dest_dir, audit_log=audit_log)

    # --- CoreBriefingService (core._briefing) ---

    def capture(self, content: str, *, note_id: str | None=None, note_type: str | None=None, classification: str | None=None, reason: str='') -> dict[str, Any]:
        return self._core_briefing_svc.capture(content, note_id=note_id, note_type=note_type, classification=classification, reason=reason)

    def brief(self, *, max_recent: int=5, drain: bool=True, max_tier: str=classification.DEFAULT_MAX_TIER) -> dict[str, Any]:
        return self._core_briefing_svc.brief(max_recent=max_recent, drain=drain, max_tier=max_tier)

    def digest(self, *, days: int=7, max_tier: str=classification.DEFAULT_MAX_TIER) -> dict[str, Any]:
        return self._core_briefing_svc.digest(days=days, max_tier=max_tier)

    def _autoresearch_status(self, today: Any) -> dict[str, Any]:
        return self._core_briefing_svc._autoresearch_status(today)

    def brief_html(self, *, max_recent: int=5, drain: bool=True, max_tier: str=classification.VM_DEFAULT_MAX_TIER, today: Any=None) -> dict[str, Any]:
        return self._core_briefing_svc.brief_html(max_recent=max_recent, drain=drain, max_tier=max_tier, today=today)

    def digest_html(self, *, days: int=7, max_tier: str=classification.VM_DEFAULT_MAX_TIER, today: Any=None) -> dict[str, Any]:
        return self._core_briefing_svc.digest_html(days=days, max_tier=max_tier, today=today)

    def health_report(self, *, today: Any=None, days: int | None = None, include_path: bool = True) -> dict[str, Any]:
        return self._core_briefing_svc.health_report(today=today, days=days, include_path=include_path)

    def graph_report(self, *, today: Any=None) -> dict[str, Any]:
        return self._core_briefing_svc.graph_report(today=today)

    # --- CoreHealthService (core._health) ---

    def check(self, *, dry_run: bool=False) -> dict[str, Any]:
        return self._core_health_svc.check(dry_run=dry_run)

    def health(self) -> dict[str, Any]:
        return self._core_health_svc.health()

    def _framework_sync_finding(self) -> dict[str, Any] | None:
        return self._core_health_svc._framework_sync_finding()

    def curate(self, *, dry_run: bool=False, k: int=50, today: Any=None) -> dict[str, Any]:
        return self._core_health_svc.curate(dry_run=dry_run, k=k, today=today)

    def integrity(self, *, min_score: float=0.95, k: int=5, scan_injection: bool=True) -> dict[str, Any]:
        return self._core_health_svc.integrity(min_score=min_score, k=k, scan_injection=scan_injection)

    def _injection_and_reads(self, scan_injection: bool, blocked: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int] | None]:
        return self._core_health_svc._injection_and_reads(scan_injection, blocked)

    def promote_scan(self, *, k: int=50) -> dict[str, Any]:
        return self._core_health_svc.promote_scan(k=k)

    # --- MaintenanceStateService (core._maintenance_state) ---

    def _acquire_maintain_lock(self, lock_path: Path, *, stale_after_seconds: float=2 * 3600) -> dict[str, Any] | None:
        return self._maintenance_state_svc._acquire_maintain_lock(lock_path, stale_after_seconds=stale_after_seconds)

    _maintain_lock_holder_is_dead = staticmethod(MaintenanceStateService._maintain_lock_holder_is_dead)

    def _read_maintain_lock(self, lock_path: Path) -> dict[str, Any]:
        return self._maintenance_state_svc._read_maintain_lock(lock_path)

    def _release_maintain_lock(self, lock_path: Path) -> None:
        return self._maintenance_state_svc._release_maintain_lock(lock_path)

    def _mark_writer_busy(self, state: dict[str, Any], branch: str, d: Any, exc: 'WriterLockBusy') -> None:
        return self._maintenance_state_svc._mark_writer_busy(state, branch, d, exc)

    def _load_maintain_state(self, defects: list[str] | None=None) -> dict[str, Any]:
        return self._maintenance_state_svc._load_maintain_state(defects)

    def _save_maintain_state(self, state: dict[str, Any]) -> None:
        return self._maintenance_state_svc._save_maintain_state(state)

    def _note_graphify_build_outcome(self, *, status: str, attempted_at: str, detail: str='') -> None:
        return self._maintenance_state_svc._note_graphify_build_outcome(status=status, attempted_at=attempted_at, detail=detail)

    def _maintain_heartbeat_summary(self, today: Any=None) -> dict[str, Any]:
        return self._maintenance_state_svc._maintain_heartbeat_summary(today)

    def _hot_md_path(self) -> Path:
        return self._maintenance_state_svc._hot_md_path()

    def append_hot_entry(self: Any, dedup_key: str, entry_md: str) -> bool:
        return self._maintenance_state_svc.append_hot_entry(dedup_key, entry_md)

    def _append_hot_once(self, key: str, entry_md: str) -> bool:
        return self._maintenance_state_svc._append_hot_once(key, entry_md)

    def _rotate_hot_md(self, today: Any) -> bool:
        return self._maintenance_state_svc._rotate_hot_md(today)

    def _inbox_path(self) -> Path:
        return self._maintenance_state_svc._inbox_path()

    def read_inbox(self: Any) -> list[dict[str, Any]]:
        return self._maintenance_state_svc.read_inbox()

    def write_inbox(self: Any, entries: list[dict[str, Any]]) -> None:
        return self._maintenance_state_svc.write_inbox(entries)

    def _read_inbox(self) -> list[dict[str, Any]]:
        return self._maintenance_state_svc._read_inbox()

    def _write_inbox(self, entries: list[dict[str, Any]]) -> None:
        return self._maintenance_state_svc._write_inbox(entries)

    def enqueue_question(self, question: dict[str, Any], *, source: str='', today: Any=None) -> bool:
        return self._maintenance_state_svc.enqueue_question(question, source=source, today=today)

    def answer_question(self, key: str, answer: str, *, today: Any=None, answered_at: str | None=None) -> bool:
        return self._maintenance_state_svc.answer_question(key, answer, today=today, answered_at=answered_at)

    def open_questions(self) -> list[dict[str, Any]]:
        return self._maintenance_state_svc.open_questions()

    def _engine_feedback_dir(self) -> Path:
        return self._maintenance_state_svc._engine_feedback_dir()

    def retro(self, *, today: Any=None) -> dict[str, Any]:
        return self._maintenance_state_svc.retro(today=today)

    def pending_engine_feedback(self) -> list[str]:
        return self._maintenance_state_svc.pending_engine_feedback()

    # --- MaintenanceOrchestratorService.maintain (folds.orchestrator) ---

    def maintain(self, *, dry_run: bool=False, today: Any=None, min_score: float=0.95, near_dup_k: int=5, graphify_runner: Any=None, golden_runner: Any=None) -> dict[str, Any]:
        return self._maintenance_orchestrator_svc.maintain(dry_run=dry_run, today=today, min_score=min_score, near_dup_k=near_dup_k, graphify_runner=graphify_runner, golden_runner=golden_runner)

    # --- DraftDrainService (drafts.drain) ---

    def drain_drafts(self) -> dict[str, Any]:
        return self._draft_drain_svc.drain_drafts()

    # --- DailyFoldsService (folds.daily) ---

    def daily_fold(self, run: MaintenanceRun) -> dict[str, Any] | None:
        return self._daily_folds_svc.daily_fold(run)

    # --- DeliverablesFoldsService (folds.deliverables) ---

    def deliverables_shelf_fold(self, run: MaintenanceRun) -> None:
        return self._deliverables_folds_svc.deliverables_shelf_fold(run)

    def _record_shelf_refusal(self, run: MaintenanceRun, result: dict[str, Any]) -> None:
        return self._deliverables_folds_svc._record_shelf_refusal(run, result)

    def _record_shelf_work(self, run: MaintenanceRun, result: dict[str, Any]) -> None:
        return self._deliverables_folds_svc._record_shelf_work(run, result)

    def _record_shelf_guards(self, run: MaintenanceRun, result: dict[str, Any]) -> None:
        return self._deliverables_folds_svc._record_shelf_guards(run, result)

    # --- GoldenOpsService (golden.ops) ---

    def _run_golden_probe(self, *, probes_path: Path, timeout_seconds: int | None=None, codex_call: Any=None, self_call: Any=None) -> dict[str, Any]:
        return self._golden_ops_svc._run_golden_probe(probes_path=probes_path, timeout_seconds=timeout_seconds, codex_call=codex_call, self_call=self_call)

    # --- GraphOpsService (graph.ops) ---

    def graphify(self, *, force: bool=False, dry_run: bool=False, today: Any=None, max_tier: str=classification.VM_DEFAULT_MAX_TIER, candidate_limit: int=20, json_mode: bool=False) -> dict[str, Any]:
        return self._graph_ops_svc.graphify(force=force, dry_run=dry_run, today=today, max_tier=max_tier, candidate_limit=candidate_limit, json_mode=json_mode)

    def _graph_status(self) -> dict[str, Any]:
        return self._graph_ops_svc._graph_status()

    def _run_bounded_graphify(self, *, force: bool, dry_run: bool, today: Any, state: dict[str, Any], reason: str, builder: Any=None) -> dict[str, Any]:
        return self._graph_ops_svc._run_bounded_graphify(force=force, dry_run=dry_run, today=today, state=state, reason=reason, builder=builder)

    # --- GraphFoldsService (folds.graph) ---

    def graphify_drift_fold(self, run: MaintenanceRun) -> bool:
        return self._graph_folds_svc.graphify_drift_fold(run)

    def graphify_fold(self, run: MaintenanceRun, drift_triggered: bool) -> None:
        return self._graph_folds_svc.graphify_fold(run, drift_triggered)

    def _surface_graphify_candidates(self, run: MaintenanceRun, result: dict[str, Any]) -> None:
        return self._graph_folds_svc._surface_graphify_candidates(run, result)

    def _record_graphify_outcome(self, run: MaintenanceRun, result: dict[str, Any], reason: str, monthly_due: bool) -> None:
        return self._graph_folds_svc._record_graphify_outcome(run, result, reason, monthly_due)

    def _record_graphify_failure(self, run: MaintenanceRun, result: dict[str, Any], reason: str, duration_suffix: str) -> None:
        return self._graph_folds_svc._record_graphify_failure(run, result, reason, duration_suffix)

    def _record_slow_graphify(self, run: MaintenanceRun, build: dict[str, Any], reason: str, duration: object) -> None:
        return self._graph_folds_svc._record_slow_graphify(run, build, reason, duration)

    # --- GoldenFoldsService (folds.golden) ---

    def golden_fold(self, run: MaintenanceRun) -> None:
        return self._golden_folds_svc.golden_fold(run)

    def _record_missing_golden_probes(self, run: MaintenanceRun, probes_path: Path) -> None:
        return self._golden_folds_svc._record_missing_golden_probes(run, probes_path)

    def _execute_golden_probe(self, run: MaintenanceRun, probes_path: Path, marker: dict[str, Any] | None, now: dt.datetime) -> None:
        return self._golden_folds_svc._execute_golden_probe(run, probes_path, marker, now)

    def _frozen_golden_probes(self, run: MaintenanceRun, probes_path: Path) -> Path | None:
        return self._golden_folds_svc._frozen_golden_probes(run, probes_path)

    def _provisional_golden_marker(self, marker: dict[str, Any] | None, now: dt.datetime) -> tuple[int, dict[str, Any]]:
        return self._golden_folds_svc._provisional_golden_marker(marker, now)

    def _record_transient_golden(self, run: MaintenanceRun, result: dict[str, Any]) -> None:
        return self._golden_folds_svc._record_transient_golden(run, result)

    def _record_deterministic_golden(self, run: MaintenanceRun, probes_path: Path, result: dict[str, Any], exit_code: object) -> None:
        return self._golden_folds_svc._record_deterministic_golden(run, probes_path, result, exit_code)

    def _persist_golden_exception_backoff(self, run: MaintenanceRun) -> None:
        return self._golden_folds_svc._persist_golden_exception_backoff(run)

    _parse_golden_retry_at = staticmethod(GoldenFoldsService._parse_golden_retry_at)

    # --- IntakeFoldsService (folds.intake) ---

    def future_artifact_fold(self, run: MaintenanceRun) -> None:
        return self._intake_folds_svc.future_artifact_fold(run)

    def workspace_sweep_fold(self, run: MaintenanceRun) -> None:
        return self._intake_folds_svc.workspace_sweep_fold(run)

    def provision_drain_fold(self, run: MaintenanceRun) -> None:
        return self._intake_folds_svc.provision_drain_fold(run)

    # --- InvariantFoldsService (folds.invariants) ---

    def knowledge_orphan_fold(self, run: MaintenanceRun) -> None:
        return self._invariant_folds_svc.knowledge_orphan_fold(run)

    def corpus_invariants_fold(self, run: MaintenanceRun) -> None:
        return self._invariant_folds_svc.corpus_invariants_fold(run)

    def _lane_health_check(self, run: MaintenanceRun, previous: dict, metrics: dict) -> dict:
        return self._invariant_folds_svc._lane_health_check(run, previous, metrics)

    # --- MaintenanceOrchestratorService (folds.orchestrator) ---

    # --- OrganizationFoldsService (folds.organization) ---

    def sync_reconcile_fold(self, run: MaintenanceRun) -> None:
        return self._organization_folds_svc.sync_reconcile_fold(run)

    def version_chain_fold(self, run: MaintenanceRun) -> None:
        return self._organization_folds_svc.version_chain_fold(run)

    def auto_dedup_fold(self, run: MaintenanceRun) -> None:
        return self._organization_folds_svc.auto_dedup_fold(run)

    def _record_auto_dedup_outcomes(self, run: MaintenanceRun, result: dict) -> None:
        return self._organization_folds_svc._record_auto_dedup_outcomes(run, result)

    def _record_auto_dedup_hot_entry(self, run: MaintenanceRun, result: dict) -> None:
        return self._organization_folds_svc._record_auto_dedup_hot_entry(run, result)

    def _auto_para_plan(self, run: MaintenanceRun) -> dict:
        return self._organization_folds_svc._auto_para_plan(run)

    def auto_para_fold(self, run: MaintenanceRun, plan: dict) -> None:
        return self._organization_folds_svc.auto_para_fold(run, plan)

    def egress_ring_fold(self, run: MaintenanceRun) -> None:
        return self._organization_folds_svc.egress_ring_fold(run)

    def navigation_fold(self, run: MaintenanceRun) -> None:
        return self._organization_folds_svc.navigation_fold(run)

    # --- PreflightFoldsService (folds.preflight) ---

    def journal_preflight_fold(self, run: MaintenanceRun) -> None:
        return self._preflight_folds_svc.journal_preflight_fold(run)

    # --- PublishFoldsService (folds.publish) ---

    def _daily_note_fold(self, today: Any, brief_result: Any=None) -> dict[str, Any]:
        return self._publish_folds_svc._daily_note_fold(today, brief_result)

    def _recommendations_aging_fold(self, today: Any) -> dict[str, Any]:
        return self._publish_folds_svc._recommendations_aging_fold(today)

    def publish_daily_fold(self, run: MaintenanceRun) -> None:
        return self._publish_folds_svc.publish_daily_fold(run)

    def _brief_fold(self, run: MaintenanceRun) -> None:
        return self._publish_folds_svc._brief_fold(run)

    def _optional_daily_note_fold(self, run: MaintenanceRun) -> None:
        return self._publish_folds_svc._optional_daily_note_fold(run)

    # --- RemediationFoldsService (folds.remediation) ---

    def remediation_fold(self, run: MaintenanceRun) -> None:
        return self._remediation_folds_svc.remediation_fold(run)

    def _remediation_disabled(self, run: MaintenanceRun) -> None:
        return self._remediation_folds_svc._remediation_disabled(run)

    def _remediation_writer_busy(self, run: MaintenanceRun, exc: WriterLockBusy) -> None:
        return self._remediation_folds_svc._remediation_writer_busy(run, exc)

    def _remediation_locked(self, run: MaintenanceRun) -> None:
        return self._remediation_folds_svc._remediation_locked(run)

    def _run_remediation_branch(self, run: MaintenanceRun, name: str, key: str, planner: Callable[[Any, int], Any], row: dict[str, Any]) -> tuple[rf.BranchOutcome, list[str]]:
        return self._remediation_folds_svc._run_remediation_branch(run, name, key, planner, row)

    def _run_extract_retry(self, run: MaintenanceRun, branches: dict[str, Any], results: dict[str, Any], exceptions: dict[str, list[str]]) -> None:
        return self._remediation_folds_svc._run_extract_retry(run, branches, results, exceptions)

    def _report_extract_exhaustions(self, run: MaintenanceRun, exhausted: dict[str, list[str]]) -> None:
        return self._remediation_folds_svc._report_extract_exhaustions(run, exhausted)

    def _report_remediation(self, run: MaintenanceRun, results: dict[str, Any], tamper: list[str]) -> None:
        return self._remediation_folds_svc._report_remediation(run, results, tamper)

    # --- ReportingFoldsService (folds.reporting) ---

    def _publish_exceptions_to_workspaces(self) -> None:
        return self._reporting_folds_svc._publish_exceptions_to_workspaces()

    def health_history_fold(self, run: MaintenanceRun) -> None:
        return self._reporting_folds_svc.health_history_fold(run)

    def _read_health_trend(self, run: MaintenanceRun, *, current_record: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return self._reporting_folds_svc._read_health_trend(run, current_record=current_record)

    def _fire_health_notifications(self, run: MaintenanceRun, trend_findings: list[dict[str, Any]], *, eval_out: dict[str, Any] | None = None) -> list[str]:
        return self._reporting_folds_svc._fire_health_notifications(run, trend_findings, eval_out=eval_out)

    def finalize_maintenance_fold(self, run: MaintenanceRun) -> dict[str, Any]:
        return self._reporting_folds_svc.finalize_maintenance_fold(run)

    def auto_update_fold(self, run: MaintenanceRun) -> None:
        return self._reporting_folds_svc.auto_update_fold(run)

    # --- RetentionFoldsService (folds.retention) ---

    def retention_schedule_fold(self, run: MaintenanceRun) -> None:
        return self._retention_folds_svc.retention_schedule_fold(run)

    def duplicate_retention_fold(self, run: MaintenanceRun) -> None:
        return self._retention_folds_svc.duplicate_retention_fold(run)

    def _record_retention_skips(self, run: MaintenanceRun, skipped: list[dict]) -> None:
        return self._retention_folds_svc._record_retention_skips(run, skipped)

    def query_capture_retention_fold(self, run: MaintenanceRun) -> None:
        return self._retention_folds_svc.query_capture_retention_fold(run)

    def deliverables_previous_retention_fold(self, run: MaintenanceRun) -> None:
        return self._retention_folds_svc.deliverables_previous_retention_fold(run)

    # --- RetrievalOpsService (core._retrieval_ops) ---

    def search_multi(self, queries: list[str], k: int=10, *, rerank: bool=False, rerank_top: int=RERANK_TOP_DEFAULT, rrf_k: int=60, per_query_k: int | None=None, rerank_fused: bool | None=None, fused_pool: int=20, rerank_gate: bool | None=None, fanout_k: int | None=None, max_variants: int | None=None, guard: bool | None=None, return_trace: bool=False, include_retired: bool=False) -> list[Hit] | tuple[list[Hit], dict[str, Any]]:
        return self._retrieval_ops_svc.search_multi(queries, k, rerank=rerank, rerank_top=rerank_top, rrf_k=rrf_k, per_query_k=per_query_k, rerank_fused=rerank_fused, fused_pool=fused_pool, rerank_gate=rerank_gate, fanout_k=fanout_k, max_variants=max_variants, guard=guard, return_trace=return_trace, include_retired=include_retired)

    # --- StatusOpsService (core._status_ops) ---

    def status(self, snapshot_dest: str | Path | None=None, today: Any=None) -> dict[str, Any]:
        return self._status_ops_svc.status(snapshot_dest, today)

    # --- UpdateOpsService (update_ops) ---

    def _maybe_auto_update(self, today: Any) -> dict[str, Any]:
        return self._update_ops_svc._maybe_auto_update(today)

    # --- WatchdogFoldsService (folds.watchdogs) ---

    def quarantine_summary_fold(self, run: MaintenanceRun) -> None:
        return self._watchdog_folds_svc.quarantine_summary_fold(run)

    def decision_capture_fold(self, run: MaintenanceRun) -> None:
        return self._watchdog_folds_svc.decision_capture_fold(run)

    def synthesis_watchdog_fold(self, run: MaintenanceRun) -> None:
        return self._watchdog_folds_svc.synthesis_watchdog_fold(run)

    # --- WeeklyFoldsService (folds.weekly) ---

    def health_fold(self, run: MaintenanceRun) -> None:
        return self._weekly_folds_svc.health_fold(run)

    def integrity_fold(self, run: MaintenanceRun) -> None:
        return self._weekly_folds_svc.integrity_fold(run)

    def graph_hygiene_fold(self, run: MaintenanceRun) -> None:
        return self._weekly_folds_svc.graph_hygiene_fold(run)

    def _surface_graph_hygiene_growth(self, run: MaintenanceRun, metrics: dict[str, object], growth: int) -> None:
        return self._weekly_folds_svc._surface_graph_hygiene_growth(run, metrics, growth)

    def digest_fold(self, run: MaintenanceRun) -> None:
        return self._weekly_folds_svc.digest_fold(run)

    def _publish_digest_artifacts(self, run: MaintenanceRun, curate_result: dict[str, Any], promote_result: dict[str, Any]) -> None:
        return self._weekly_folds_svc._publish_digest_artifacts(run, curate_result, promote_result)

    def _record_weekly_failure(self, run: MaintenanceRun, branch: str, exc: Exception, description: str | None=None) -> None:
        return self._weekly_folds_svc._record_weekly_failure(run, branch, exc, description)

__all__ = [
    "BrainCore", "RoleError", "SupersedeBatch", "SupersedeJournalUnreadable",
    "SupersedeNotDurable", "SupersedePreconditionFailed", "WriterLockBusy",
    "MULTI_GUARD_STRONG_RANK", "MULTI_MAX_VARIANTS", "MULTI_RRF_K",
    "_contained_in", "_fsync_dir_strict", "_mkdir_durable",
    "_require_durable_replace", "_stamp_draft_frontmatter",
    "_write_atomic_durable", "_write_note_durable", "vault_writer_lock",
]
