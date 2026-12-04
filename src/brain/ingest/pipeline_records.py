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

    def append(self, bucket: str, entry: dict[str, Any]) -> None:
        if self.parent is not None:
            entry["parent"] = self.parent
        self.drain.report[bucket].append(entry)


def _quarantine_handler_failure(
    record: ClaimRecord,
    reason: str,
    warnings: list[str],
) -> ClaimRecord:
    assert record.claimed is not None
    files.quarantine_claim(record.claimed, record.drain.quarantine_dir, reason, warnings)
    record.append("quarantined", {"file": record.claimed.name, "reason": reason})
    record.terminal = True
    return record
