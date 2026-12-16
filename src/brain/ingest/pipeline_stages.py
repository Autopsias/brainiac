"""Advance one ingest candidate through the secure admission state machine."""
from __future__ import annotations

import hashlib
import os
from typing import Callable

from . import handlers as H
from . import pipeline_common as common
from . import pipeline_duplicates
from . import pipeline_files as files
from . import pipeline_nested
from . import tierguard as TG
from .handlers.base import NO_TEXT_MARKER
from .pipeline_anchor import acceptance_anchor_stage  # noqa: F401  (re-export)
from .pipeline_anchor import record_attachment_receipt
from .pipeline_duplicates import prior_extraction_failed, record_duplicate
from .pipeline_injection import apply_injection_assessment, injection_scan_stage
from .pipeline_records import ClaimRecord as ClaimRecord
from .pipeline_records import DrainRecord as DrainRecord
from .pipeline_records import _quarantine_handler_failure as _quarantine_handler_failure


def sweep_stage(record: DrainRecord) -> DrainRecord:
    """Apply the crash-recovery sweep before the candidate scan."""
    files.sweep_stale_processing(
        record.processing_dir,
        record.inbox,
        vault=record.vault,
        quarantine_dir=record.quarantine_dir,
        failures=record.failures,
        report=record.report,
    )
    return record


def claim_stage(record: ClaimRecord) -> ClaimRecord:
    """Acquire the atomic processing claim."""
    record.claimed = files.claim_path(record.path, record.drain.processing_dir)
    if record.claimed is None:
        # The source is gone only when another worker took it; a move that
        # failed leaves it in the inbox, and that is a failed import.
        reason = "claim_failed" if os.path.lexists(record.path) else "claimed_elsewhere"
        record.append("skipped", {"file": record.path.name, "reason": reason})
        record.terminal = True
    return record


def nofollow_read_stage(record: ClaimRecord) -> ClaimRecord:
    """Read the claimed inode once without following a swapped name."""
    if record.terminal:
        return record

    assert record.claimed is not None
    try:
        # INT-04.6: the size cap is enforced on this no-follow descriptor.
        original_bytes = files.read_nofollow(record.claimed, max_bytes=common.MAX_INGEST_BYTES)
    except files.ReadTooLarge as exc:
        files.quarantine_claim(
            record.claimed,
            record.drain.quarantine_dir,
            "file_too_large",
            [f"{exc} (ingest cap {common.MAX_INGEST_BYTES})"],
        )
        record.append("quarantined", {"file": record.claimed.name, "reason": "file_too_large"})
        record.terminal = True
        return record
    except files.ReadRefused as exc:
        files.quarantine_claim(
            record.claimed,
            record.drain.quarantine_dir,
            "irregular_entry",
            [str(exc)],
        )
        entry = {"file": record.claimed.name, "reason": "irregular_entry"}
        if isinstance(exc, files.ReadFailed):
            entry["failed"] = True
        record.append("quarantined", entry)
        record.terminal = True
        return record
    record.original_bytes = original_bytes
    record.original_sha = files.sha256_bytes(original_bytes)
    return record


def operational_set_aside_stage(record: ClaimRecord) -> ClaimRecord:
    """Set aside a UTF-8 operational artifact before handler dispatch."""
    if record.terminal:
        return record

    assert record.claimed is not None
    assert record.original_bytes is not None
    try:
        source_text = record.original_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return record
    declared = common._operational_type(source_text)
    if declared:
        files.set_aside_operational(record.claimed, record.drain.inbox, declared)
        record.append("skipped", {
            "file": record.claimed.name,
            "reason": f"operational_artifact:{declared}",
        })
        record.terminal = True
    return record


def _manifest_gate(record: ClaimRecord) -> tuple[ClaimRecord | None, str | None]:
    """(result, None) if known; (None, prior_id) retries a failed extraction (caller files a duplicate if it fails again)."""
    existing_id = record.drain.manifest.get(record.original_sha)
    if existing_id is None:
        return None, None
    refused = record.drain.lane.refuse_low_twin(record, existing_id) if record.deliverable else None
    if refused is not None:
        return refused, None
    if not prior_extraction_failed(record.drain.vault, existing_id):
        return record_duplicate(record, existing_id), None
    return None, existing_id


def extraction_handler_stage(record: ClaimRecord) -> ClaimRecord:
    """Extract verified bytes with the selected format handler."""
    if record.terminal:
        return record

    assert record.claimed is not None
    assert record.original_bytes is not None
    early, retry_of = _manifest_gate(record)
    if early is not None:
        return early
    handler = H.handler_for(record.claimed)
    if handler is None:
        return _quarantine_handler_failure(record, "no_handler_for_extension", [])
    if not handler.available():
        return _quarantine_handler_failure(
            record,
            f"missing_dependency:{handler.dependency_name}",
            [],
        )
    record.handler = handler
    result = files.extract_verified_buffer(
        handler,
        record.original_bytes,
        record.claimed.suffix,
        record.drain.vault,
    )
    if not result.ok:
        return _quarantine_handler_failure(
            record,
            result.quarantine_reason,
            result.warnings,
        )
    if retry_of is not None and NO_TEXT_MARKER in (result.markdown or ""):
        # Re-read produced nothing either. Nothing has improved, so this is the
        # duplicate the manifest said it was — filed as one, not written as a
        # second identical stub.
        return record_duplicate(record, retry_of)
    record.result = result
    # Defense for handler-produced Markdown that was not directly decodable.
    declared = common._operational_type(result.markdown or "")
    if declared:
        files.set_aside_operational(record.claimed, record.drain.inbox, declared)
        record.append("skipped", {
            "file": record.claimed.name,
            "reason": f"operational_artifact:{declared}",
        })
        record.terminal = True
    return record


def tierguard_stage(record: ClaimRecord) -> ClaimRecord:
    """Apply autolinks, provenance, and the ENF-04 admission verdict."""
    if record.terminal:
        return record
    from ..graph import autolink
    from ..notes import safe_slug

    assert record.claimed is not None
    assert record.result is not None
    stem = files.slugify_stem(record.claimed.stem)
    record.slug = safe_slug(f"{record.drain.today}-{stem}")
    archive_subdir = (
        record.drain.vault / "raw" / "originals" / f"{record.drain.today}-{stem}"
    )
    record.archive_path = archive_subdir / files.sanitize_archive_name(record.claimed.name)
    record.linked_markdown, record.autolink_added = autolink.apply_autolinks(
        record.result.markdown,
        title=record.orig_name,
        vault=record.drain.vault,
    )
    parsed = (
        record.result.metadata.get("provenance")
        if isinstance(record.result.metadata, dict)
        else None
    )
    provenance = record.provenance
    if isinstance(parsed, dict) and parsed:
        provenance = {**parsed, "verified": True}
    record.provenance = provenance
    record.meta = common._meta(
        record.slug,
        record.drain.today,
        record.archive_path,
        record.drain.vault,
        hashlib.sha256(record.linked_markdown.encode("utf-8")).hexdigest(),
        provenance,
    )
    if record.deliverable:
        record.drain.lane.declare_tier(record)
    from ..classification import rank as _tier_rank

    # The file's own declared label is a floor too, applied AFTER the lane's
    # tier so neither the Internal default nor a sidecar can store it lower.
    for floor in (record.tier_floor, common.declared_classification(record.result.markdown)):
        if floor and _tier_rank(floor) > _tier_rank(str(record.meta["classification"])):
            record.meta["classification"] = floor
    record.verdict = record.drain.guard.verdict(
        record.linked_markdown,
        str(record.meta["classification"]),
    )
    record.meta["classification"] = record.verdict.tier
    record.meta.update(record.verdict.frontmatter())
    # `record.meta` was REPLACED four lines up, so the concealment assessment
    # is stamped here rather than in the stage that computed it (M-3).
    apply_injection_assessment(record)
    record.classification = str(record.meta["classification"])
    if record.deliverable:
        record.drain.lane.open_journal(record)
    return record


def archive_original_stage(record: ClaimRecord) -> ClaimRecord:
    """Create the immutable archived original without replacement."""
    if record.terminal:
        return record

    assert record.claimed is not None
    assert record.original_bytes is not None
    assert record.archive_path is not None
    status = files.create_exclusive_or_collision(
        record.archive_path,
        record.original_bytes,
        known_sha=record.original_sha,
    )
    if status == "collision":
        reason = "archive_collision"
        files.quarantine_claim(record.claimed, record.drain.quarantine_dir, reason, [
            "archived-original target already holds different content: "
            f"{record.archive_path}",
        ])
        record.append("quarantined", {"file": record.claimed.name, "reason": reason})
        record.terminal = True
    return record


def signed_note_write_stage(record: ClaimRecord) -> ClaimRecord:
    """Commit the signed raw note and publish its in-run tierguard admission."""
    if record.terminal:
        return record
    from .. import frontmatter as fm

    assert record.claimed is not None
    assert record.archive_path is not None
    assert record.result is not None
    assert record.verdict is not None
    note_rel = f"raw/{record.slug}.md"
    note_path = record.drain.vault / note_rel
    if note_path.exists():
        existing_meta, _ = fm.parse_text(note_path.read_text(encoding="utf-8"))
        if str(existing_meta.get("sha256", "")) != str(record.meta["sha256"]):
            retarget = pipeline_duplicates.take_rendition(
                record, note_path, existing_meta)
            if retarget is None:
                reason = "note_id_collision"
                files.quarantine_claim(record.claimed, record.drain.quarantine_dir, reason, [
                    f"raw/{record.slug}.md already exists with different content",
                ])
                record.append("quarantined", {"file": record.claimed.name, "reason": reason})
                record.terminal = True
                return record
            note_rel, note_path = f"raw/{record.slug}.md", retarget
        else:  # same id, same bytes: the document is already in the vault
            return pipeline_duplicates.record_existing_note(record, existing_meta)
    content = common._build_frontmatter(record.meta, record.linked_markdown)
    record.drain.core.write_note(
        note_rel,
        content,
        reason=(
            f"ingest {record.orig_name} -> raw/{record.slug}.md "
            f"(original archived at {record.archive_path.relative_to(record.drain.vault)})"
        ),
        subtree="raw",
    )
    record_attachment_receipt(record)
    record.drain.manifest[record.original_sha] = record.slug
    files.save_manifest(record.drain.vault, record.drain.manifest)
    record.claimed.unlink(missing_ok=True)
    record.drain.guard.admit(
        record.slug,
        record.linked_markdown,
        record.classification,
    )
    entry = {
        "file": record.orig_name,
        "id": record.slug,
        "note": note_rel,
        "archived": str(record.archive_path.relative_to(record.drain.vault)),
        "classification": record.classification,
        "warnings": record.result.warnings,
        "autolink_added": record.autolink_added,
        "guard": record.verdict.status,
    }
    if record.verdict.status != TG.CLEAR:
        entry["guard_reason"] = record.verdict.reason
    if record.deliverable:
        record.drain.lane.anchor_for(record, entry)
    record.append("processed", entry)
    _expand_nested(record)
    record.terminal = True
    return record


_VERIFIED_STAGES: tuple[Callable[[ClaimRecord], ClaimRecord], ...] = (
    operational_set_aside_stage,
    extraction_handler_stage,
    injection_scan_stage,
    tierguard_stage,
    archive_original_stage,
    signed_note_write_stage,
)


def process_verified_claim(record: ClaimRecord) -> ClaimRecord:
    """Advance a claim whose bytes already crossed the no-follow boundary."""
    for stage in _VERIFIED_STAGES:
        record = stage(record)
        if record.terminal:
            break
    return record


def _expand_nested(record: ClaimRecord) -> None:
    nested = (
        record.result.metadata.get("nested")
        if isinstance(record.result.metadata, dict)
        else None
    )
    if nested:
        pipeline_nested.process_nested(
            nested,
            parent_slug=record.slug,
            depth=record.depth,
            budget=record.budget,
            drain=record.drain,
            provenance=record.provenance,
            parent_tier=record.classification,
            admit=process_verified_claim,
        )
