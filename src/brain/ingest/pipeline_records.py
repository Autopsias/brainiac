"""The drain and claim records, and the one terminal step two stage modules share."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import pipeline_files as files
from . import tierguard as TG


@dataclass
class DrainRecord:
    """Run-scoped state shared by every claim in one inbox drain."""

    core: Any
    vault: Path
    inbox: Path
    processing_dir: Path
    quarantine_dir: Path
    duplicate_dir: Path
    manifest: dict[str, str]
    failures: dict[str, int]
    guard: TG.CrossTierGuard
    today: str
    report: dict[str, Any]
    released_shas: set[str] = field(default_factory=set)
    anchor_pubkey: Any = None
    #: DLV-09 — the drop lane (``brain.deliverables.drop_lane``) the caller passed
    #: to ``run_ingest``; ``None`` means the ``_deliverables/`` subfolder is not
    #: scanned, so no claim is ever ``deliverable`` and no stage reaches for it.
    lane: Any = None
    #: RECEIPT-01 — canonical local principal, operation name, and effective transfer limits.
    principal: dict[str, Any] | None = None
    operation: str = "ingest_dropzone"
    transfer_limits: Any = None
    #: The emails and archives whose members this run imports now, the outermost first.
    open_containers: list[Path] = field(default_factory=list)


@dataclass
class ClaimRecord:
    """Mutable state for one candidate as it crosses each admission stage."""

    drain: DrainRecord
    path: Path
    orig_name: str
    claimed: Path | None = None
    original_bytes: bytes | None = None
    original_sha: str = ""
    anchor: dict[str, Any] | None = None
    provenance: dict[str, Any] | None = None
    handler: Any = None
    result: Any = None
    slug: str = ""
    archive_path: Path | None = None
    linked_markdown: str = ""
    autolink_added: Any = None
    meta: dict[str, Any] = field(default_factory=dict)
    verdict: TG.Verdict | None = None
    #: SEC-05 concealed-instruction scan result for the extracted text
    injection: dict[str, Any] | None = None
    classification: str = ""
    #: DATA-01 — why the compare with the archive raised the level, for the signed reason.
    raised_why: str = ""
    terminal: bool = False
    stop_drain: bool = False
    depth: int = 0
    budget: dict[str, int] = field(default_factory=lambda: {"bytes": 0, "items": 0})
    parent: str | None = None
    # DLV-09 — set only for a drop under `inbox/_deliverables/`. The declared
    # tier governs ADMISSION and is applied before the guard runs; see
    # `brain.deliverables.drop_lane`.
    deliverable: bool = False
    project: str | None = None
    requested_classification: str = ""
    #: F13 — a nested member is admitted at no less than its parent's tier.
    tier_floor: str = ""
    #: Authority that supplied ``tier_floor`` (never silently promote untrusted claims).
    tier_floor_authority: str = "trusted_parent"
    #: False if this claim or any nested container beneath it failed expansion.
    lineage_complete: bool = True
    #: RECEIPT-01 — private opaque host receipt id, optional parent id, and bound principal.
    receipt_id: str | None = None
    parent_receipt_id: str | None = None
    receipt_principal: dict[str, Any] | None = None
    #: SEC-07 — where a deliverable that cannot be imported is kept now.
    held: Path | None = None

    def append(self, bucket: str, entry: dict[str, Any]) -> None:
        from .. import classification as cls
        from . import deliverable_claims, receipt_hooks

        if self.parent is not None:
            entry["parent"] = self.parent
        entry.update(deliverable_claims.claim_fields(self.path))
        if self.claimed is not None:
            entry.update(deliverable_claims.held_fields(self.claimed, self.held))
        known_tiers = [
            t.strip()
            for t in (self.classification, self.requested_classification, self.tier_floor)
            if isinstance(t, str) and t.strip() in cls.RANK
        ]
        min_tier = max(known_tiers, key=cls.rank) if known_tiers else None
        cand_rid = (
            entry.get("receipt_id")
            if "receipt_id" in entry
            else (None if bucket == "renditions" else self.receipt_id)
        )
        if cand_rid is not None:
            vis = receipt_hooks.visible_receipt_id(
                self.drain, str(cand_rid), min_classification=min_tier,
            )
            if vis is not None:
                entry["receipt_id"] = vis
            else:
                entry.pop("receipt_id", None)
        self.drain.report[bucket].append(entry)


def _quarantine_handler_failure(
    record: ClaimRecord,
    reason: str,
    warnings: list[str],
) -> ClaimRecord:
    from . import receipt_hooks

    assert record.claimed is not None
    record.held = files.quarantine_claim(
        record.claimed, record.drain.quarantine_dir, reason, warnings)
    receipt_hooks.record_claim_outcome(
        record,
        "quarantined",
        reason=reason,
        warnings=warnings,
        classification=record.classification or None,
    )
    record.append("quarantined", {"file": record.claimed.name, "reason": reason})
    record.lineage_complete = False
    record.terminal = True
    return record
