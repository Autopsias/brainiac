"""Expose the stable ingest orchestration surface."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import handlers as H
from . import pipeline_files as files
from . import tierguard as TG
from .pipeline_common import (
    INBOX_DIRNAME as INBOX_DIRNAME,
    PROCESSING_DIRNAME as PROCESSING_DIRNAME,
    QUARANTINE_DIRNAME as QUARANTINE_DIRNAME,
    DUPLICATE_DIRNAME as DUPLICATE_DIRNAME,
    OPERATIONAL_DIRNAME as OPERATIONAL_DIRNAME,
    MANIFEST_RELPATH as MANIFEST_RELPATH,
    FAILURES_RELPATH as FAILURES_RELPATH,
    MAX_INGEST_FAILURES as MAX_INGEST_FAILURES,
    STALE_PROCESSING_SECONDS as STALE_PROCESSING_SECONDS,
    MAX_INGEST_BYTES as MAX_INGEST_BYTES,
    MAX_NESTED_DEPTH as MAX_NESTED_DEPTH,
    MAX_TOTAL_NESTED_BYTES as MAX_TOTAL_NESTED_BYTES,
    MAX_TOTAL_NESTED_ITEMS as MAX_TOTAL_NESTED_ITEMS,
    _SYSTEMIC_OSERRNOS as _SYSTEMIC_OSERRNOS,
    _is_systemic_error as _is_systemic_error,
    inbox_dir as inbox_dir,
    _yaml_dq_escape as _yaml_dq_escape,
    _build_frontmatter as _build_frontmatter,
    _DOC_DATE_RES as _DOC_DATE_RES,
    _derive_document_date as _derive_document_date,
    _meta as _meta,
    _operational_type as _operational_type,
)

# Compatibility aliases: callers and tests import these hardened helpers from
# ``brain.ingest.pipeline``. Their implementations live with the filesystem
# transitions, while the public/private import surface stays stable.
_load_manifest = files.load_manifest
_save_manifest = files.save_manifest
_load_failures = files.load_failures
_save_failures = files.save_failures
_sha256_bytes = files.sha256_bytes
read_nofollow = files.read_nofollow
ReadRefused = files.ReadRefused
ReadTooLarge = files.ReadTooLarge
_slugify_stem = files.slugify_stem
_sanitize_archive_name = files.sanitize_archive_name
_move = files.move_path
_claim = files.claim_path
_unique_dest = files.unique_destination
_sweep_stale_processing = files.sweep_stale_processing
_create_exclusive_or_collision = files.create_exclusive_or_collision
_scratch_dir = files.scratch_directory
_extract_verified = files.extract_verified_buffer
_existing_note_classification = files.existing_note_classification
_set_aside_operational = files.set_aside_operational
_quarantine = files.quarantine_claim


def capability_report() -> dict[str, dict]:
    return H.capability_report()


def run_ingest(
    core: Any,
    *,
    dry_run: bool = False,
    lane: Any,
    principal: Any = None,
    operation: str = "ingest_dropzone",
    provider_limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Drain the inbox through the ordered host-side admission stages.

    ``lane``: the deliverables drop lane module, passed from above
    (see ``pipeline_run.run_ingest``)."""
    from .pipeline_run import run_ingest as run

    return run(
        core,
        dry_run=dry_run,
        lane=lane,
        principal=principal,
        operation=operation,
        provider_limits=provider_limits,
    )


def _process_claimed(
    claimed: Path,
    orig_name: str,
    *,
    original_bytes: bytes,
    original_sha: str,
    core: Any,
    manifest: dict[str, str],
    guard: TG.CrossTierGuard,
    vault: Path,
    today: str,
    quarantine_dir: Path,
    duplicate_dir: Path,
    processing_dir: Path,
    report: dict[str, Any],
    depth: int = 0,
    budget: dict[str, int] | None = None,
    parent: str | None = None,
    prov: dict[str, Any] | None = None,
) -> None:
    """Preserve the historical one-claim promotion entry point."""
    from .pipeline_stages import ClaimRecord, DrainRecord, process_verified_claim

    drain = DrainRecord(
        core=core,
        vault=vault,
        inbox=quarantine_dir.parent,
        processing_dir=processing_dir,
        quarantine_dir=quarantine_dir,
        duplicate_dir=duplicate_dir,
        manifest=manifest,
        failures={},
        guard=guard,
        today=today,
        report=report,
    )
    record = ClaimRecord(
        drain=drain,
        path=claimed,
        orig_name=orig_name,
        claimed=claimed,
        original_bytes=original_bytes,
        original_sha=original_sha,
        provenance=prov,
        depth=depth,
        budget=budget if budget is not None else {"bytes": 0, "items": 0},
        parent=parent,
    )
    process_verified_claim(record)


def _process_nested(
    nested: list[dict[str, Any]],
    *,
    parent_slug: str,
    depth: int,
    budget: dict[str, int],
    core: Any,
    manifest: dict[str, str],
    guard: TG.CrossTierGuard,
    vault: Path,
    today: str,
    quarantine_dir: Path,
    duplicate_dir: Path,
    processing_dir: Path,
    report: dict[str, Any],
    prov: dict[str, Any] | None = None,
) -> None:
    """Preserve the historical nested-member admission entry point."""
    from .pipeline_nested import process_nested
    from .pipeline_stages import DrainRecord, process_verified_claim

    drain = DrainRecord(
        core=core,
        vault=vault,
        inbox=quarantine_dir.parent,
        processing_dir=processing_dir,
        quarantine_dir=quarantine_dir,
        duplicate_dir=duplicate_dir,
        manifest=manifest,
        failures={},
        guard=guard,
        today=today,
        report=report,
    )
    process_nested(
        nested,
        parent_slug=parent_slug,
        depth=depth,
        budget=budget,
        drain=drain,
        provenance=prov,
        admit=process_verified_claim,
    )
