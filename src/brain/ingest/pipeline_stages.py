"""Advance one ingest candidate through the secure admission state machine."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Callable

from . import deliverable_claims as claims
from . import handlers as H
from . import pipeline_common as common
from . import pipeline_conflicts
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
from ..notes import read_note_text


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
    for folder in claims.folders(record.inbox):
        try:
            files.sweep_stale_processing(
                folder,
                record.inbox,
                vault=record.vault,
                quarantine_dir=record.quarantine_dir,
                failures=record.failures,
                report=record.report,
            )
        except OSError as exc:  # one stuck deliverable must not stop the other files
            record.report["skipped"].append({
                "file": claims.CLAIMS_DIRNAME, "failed": True,
                "reason": f"deliverable_claim_stuck:{type(exc).__name__}: {exc}",
            })
    claims.tidy(record.inbox)
    return record


def claim_stage(record: ClaimRecord) -> ClaimRecord:
    """Acquire the atomic processing claim."""
    record.claimed = (
        files.claim_deliverable(record.path, record.drain.inbox,
                                record.requested_classification, record.project)
        if record.deliverable
        else files.claim_path(record.path, record.drain.processing_dir)
    )
    if record.claimed is None:
        # The source is gone only when another worker took it; a move that
        # failed leaves it in the inbox, and that is a failed import.
        reason = "claim_failed" if os.path.lexists(record.path) else "claimed_elsewhere"
        record.append("skipped", {"file": record.path.name, "reason": reason})
        record.terminal = True
    return record


def _oversize_receipt_id(record: ClaimRecord) -> str | None:
    """The staged receipt for an oversize claim, by the same lookup as a normal one."""
    from pathlib import Path

    from . import receipt_hooks
    from .receipt_store import find_staged_receipt_for_claim, load_all_receipts

    principal = getattr(record.drain, "principal", None)
    if principal is None or getattr(record, "parent_receipt_id", None) is not None:
        return None
    assert record.claimed is not None
    vault = Path(record.drain.vault)
    destination = receipt_hooks._record_destination(record)
    try:
        size = record.claimed.lstat().st_size
        # An oversize file is only worth reading again if a staged receipt can match it.
        if not any(
            r.get("status") == "received" and r.get("destination") == destination
            and r.get("size_bytes") == size
            for r in load_all_receipts(vault).values()
        ):
            return None
        sha = files.sha256_nofollow(record.claimed, size)
    except (files.ReadRefused, OSError):
        return None  # unreadable now: a new quarantine receipt is recorded instead
    existing = find_staged_receipt_for_claim(
        vault,
        destination=destination,
        sha256=sha,
        principal=principal,
        staged_file=record.orig_name,
    )
    return str(existing["receipt_id"]) if existing is not None else None


def nofollow_read_stage(record: ClaimRecord) -> ClaimRecord:
    """Read the claimed inode once without following a swapped name."""
    if record.terminal:
        return record
    from . import receipt_hooks

    assert record.claimed is not None
    limits = getattr(record.drain, "transfer_limits", None)
    cap = (
        min(common.MAX_INGEST_BYTES, limits.max_file_bytes)
        if limits is not None
        else common.MAX_INGEST_BYTES
    )
    try:
        # INT-04.6: the size cap is enforced on this no-follow descriptor.
        original_bytes = files.read_nofollow(record.claimed, max_bytes=cap)
    except files.ReadTooLarge as exc:
        reason = "transfer_limit_exceeded" if cap < common.MAX_INGEST_BYTES else "file_too_large"
        warnings = [f"{exc} (ingest cap {cap})"]
        # Look up the receipt while the claim still holds these bytes.
        existing_rid = getattr(record, "receipt_id", None) or _oversize_receipt_id(record)
        record.held = files.quarantine_claim(
            record.claimed,
            record.drain.quarantine_dir,
            "file_too_large",
            warnings,
        )
        if existing_rid:
            from pathlib import Path
            from .receipt_store import update_receipt
            from .receipts import recovery_instructions_for

            update_receipt(
                Path(record.drain.vault),
                existing_rid,
                {
                    "status": "quarantined",
                    "stage": "quarantined",
                    "reason": reason,
                    "warnings": warnings,
                    "recovery_instructions": (
                        receipt_hooks.held_remedy(record)
                        or recovery_instructions_for(reason, warnings)
                    ),
                },
            )
            rid = existing_rid
        else:
            rid = receipt_hooks.record_preflight_receipt(
                record.drain,
                record.claimed.name,
                "quarantined",
                reason,
                warnings=warnings,
                remedy=receipt_hooks.held_remedy(record),
                destination=receipt_hooks._record_destination(record),
                classification=receipt_hooks._record_initial_classification(record),
            )
        record.receipt_id = rid
        record.append("quarantined", {"file": record.claimed.name, "reason": "file_too_large"})
        record.terminal = True
        return record
    except files.ReadRefused as exc:
        record.held = files.quarantine_claim(
            record.claimed,
            record.drain.quarantine_dir,
            "irregular_entry",
            [str(exc)],
        )
        is_failed = isinstance(exc, files.ReadFailed)
        rid = receipt_hooks.record_preflight_receipt(
            record.drain,
            record.claimed.name,
            "failed" if is_failed else "quarantined",
            "irregular_entry",
            warnings=[str(exc)],
            remedy=receipt_hooks.held_remedy(record),
            destination=receipt_hooks._record_destination(record),
            classification=receipt_hooks._record_initial_classification(record),
        )
        record.receipt_id = rid
        entry = {"file": record.claimed.name, "reason": "irregular_entry"}
        if is_failed:
            entry["failed"] = True
        record.append("quarantined", entry)
        record.terminal = True
        return record
    record.original_bytes = original_bytes
    record.original_sha = files.sha256_bytes(original_bytes)
    receipt_hooks.bind_claim_receipt(record)
    return record


def operational_set_aside_stage(record: ClaimRecord) -> ClaimRecord:
    """Set aside a UTF-8 operational artifact before handler dispatch."""
    if record.terminal:
        return record
    from . import receipt_hooks

    assert record.claimed is not None
    assert record.original_bytes is not None
    try:
        source_text = record.original_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return record
    declared = common._operational_type(source_text)
    if declared:
        record.held = files.set_aside_operational(
            record.claimed, record.drain.inbox, declared)
        receipt_hooks.record_claim_outcome(
            record, "skipped", reason=f"operational_artifact:{declared}",
        )
        record.append("skipped", {
            "file": record.claimed.name,
            "reason": f"operational_artifact:{declared}",
        })
        record.terminal = True
    return record


def _record_deliverable_refusal_conflict(
    record: ClaimRecord, existing_id: str, index: object,
) -> None:
    req = getattr(record, "requested_classification", "") or ""
    if not req:
        return
    res = pipeline_conflicts.apply_duplicate_tier_conflicts(
        record,
        existing_id,
        floors=[(req, "deliverable_lane")],
        index=index,
    )
    if res.conflicts and hasattr(record.drain, "report"):
        record.drain.report.setdefault("tier_conflicts", []).extend(res.conflicts)


def _manifest_gate(record: ClaimRecord) -> tuple[ClaimRecord | None, str | None]:
    """(result, None) if known; (None, prior_id) retries a failed extraction (caller files a duplicate if it fails again)."""
    from .. import classification as cls
    from . import tier_conflicts

    existing_id = record.drain.manifest.get(record.original_sha)
    if existing_id is None:
        return None, None
    if getattr(record, "parent", None):
        tier_conflicts.record_parent_child_link(
            record.drain.vault, str(record.parent), existing_id,
        )
    index = getattr(getattr(record.drain, "core", None), "index", None)
    refused = record.drain.lane.refuse_low_twin(record, existing_id) if record.deliverable else None
    if refused is not None:
        _record_deliverable_refusal_conflict(record, existing_id, index)
        return refused, None

    floors = pipeline_conflicts.applicable_incoming_floors(record)
    counted = dict(record.budget)
    res = pipeline_conflicts.apply_duplicate_tier_conflicts(
        record, existing_id, floors=floors, index=index)
    if res.propagation_error is not None:
        if res.primary_conflict is not None:
            res.primary_conflict["nested_propagation_error"] = res.propagation_error
        if res.conflicts and hasattr(record.drain, "report"):
            record.drain.report.setdefault("tier_conflicts", []).extend(res.conflicts)
        return _quarantine_handler_failure(
            record, f"conflict_nested_propagation_failed:{res.propagation_error}", [],
        ), None

    if not prior_extraction_failed(record.drain.vault, existing_id):
        extras = [c for c in res.conflicts if c is not res.primary_conflict]
        if extras and hasattr(record.drain, "report"):
            record.drain.report.setdefault("tier_conflicts", []).extend(extras)
        _finish_container(record, existing_id, [level for level, _ in floors], counted)
        return record_duplicate(record, existing_id, conflict=res.primary_conflict), None
    # SEC-07: the new note is never signed below the level of the one it tries again.
    record.tier_floor = max(
        getattr(record, "tier_floor", "") or "Public",
        _stored_level(record.drain.vault, existing_id), key=cls.rank)
    return None, existing_id


def _finish_container(
    record: ClaimRecord, existing_id: str, floors: list[str], counted: dict[str, int],
) -> None:
    """Import the members of a known email or archive that has no record of a complete import.

    Each member goes through the normal import, so it gets at least the level of its own container.
    ``counted`` is the budget before the level check looked inside: the import counts the members."""
    from .. import classification as cls
    from . import tier_conflicts

    assert record.claimed is not None and record.original_bytes is not None
    handler, vault = H.handler_for(record.claimed), record.drain.vault
    if handler not in pipeline_conflicts.CONTAINER_HANDLERS or tier_conflicts.is_container_lineage_complete(
            vault, existing_id, record.original_sha):
        return
    result = files.extract_verified_buffer(handler, record.original_bytes, record.claimed.suffix, vault)
    if not result.ok:
        return
    record.handler, record.result, record.slug = handler, result, existing_id
    record.provenance = _member_provenance(record)
    record.classification = max([_stored_level(vault, existing_id), *floors], key=cls.rank)
    record.budget.update(counted)
    _expand_nested(record)


def _member_provenance(record: ClaimRecord) -> dict[str, Any] | None:
    metadata = record.result.metadata
    parsed = metadata.get("provenance") if isinstance(metadata, dict) else None
    return {**parsed, "verified": True} if isinstance(parsed, dict) and parsed else record.provenance


def _stored_level(vault: Path, note_id: str) -> str:
    from .. import classification as cls
    from . import tier_conflicts

    return tier_conflicts.effective_tier_for(
        vault, note_id=note_id, rel_path=f"raw/{note_id}.md", zone="raw",
        base_tier=cls.normalize(files.existing_note_classification(vault, note_id)))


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
        from . import receipt_hooks

        record.held = files.set_aside_operational(
            record.claimed, record.drain.inbox, declared)
        receipt_hooks.record_claim_outcome(
            record, "skipped", reason=f"operational_artifact:{declared}",
        )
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
    from .import_record import waiting_floor

    assert record.claimed is not None
    assert record.result is not None
    assert record.original_bytes is not None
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
    provenance = record.provenance = _member_provenance(record)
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
    from ..classification import TIERS as _TIERS, rank as _tier_rank

    # The file's own declared label is a floor too, applied AFTER the lane's
    # tier so neither the Internal default nor a sidecar can store it lower.
    for floor in (record.tier_floor, common.declared_classification(record.result.markdown)):
        if floor and _tier_rank(floor) > _tier_rank(str(record.meta["classification"])):
            record.meta["classification"] = floor
    # DATA-01: so is the level of a file that can be a known one without its entry.
    if _tier_rank(str(record.meta["classification"])) < _tier_rank(_TIERS[-1]):
        why: list[str] = []
        audit_log = getattr(getattr(record.drain.core, "audit", None), "log_path", None)
        known_floor = waiting_floor(
            record.drain.vault, record.original_bytes, own=record.archive_path, slug=record.slug,
            note_id=record.drain.manifest.get(record.original_sha, ""), why=why,
            audit_log=audit_log)
        if known_floor and _tier_rank(known_floor) > _tier_rank(str(record.meta["classification"])):
            if why:
                record.raised_why = (
                    f"; raised {record.meta['classification']} -> {known_floor}: {why[0]}")
                record.result.warnings.append(f"level raised to {known_floor}: {why[0]}")
            record.meta["classification"] = known_floor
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
        from . import receipt_hooks

        reason = "archive_collision"
        warnings = [
            "archived-original target already holds different content: "
            f"{record.archive_path}",
        ]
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
        record.terminal = True
    return record


def signed_note_write_stage(record: ClaimRecord) -> ClaimRecord:
    """Commit the signed raw note and publish its in-run tierguard admission."""
    if record.terminal:
        return record
    from .. import frontmatter as fm
    from .import_record import archived_at

    assert record.claimed is not None
    assert record.archive_path is not None
    assert record.result is not None
    assert record.verdict is not None
    note_rel = f"raw/{record.slug}.md"
    note_path = record.drain.vault / note_rel
    if note_path.exists():
        # Raises when the note cannot be read: unknown content is not a collision.
        existing_meta, _ = fm.parse_text(read_note_text(note_path, record.drain.vault))
        if str(existing_meta.get("sha256", "")) != str(record.meta["sha256"]):
            retarget = pipeline_duplicates.take_rendition(
                record, note_path, existing_meta)
            if retarget is None:
                from . import receipt_hooks

                reason = "note_id_collision"
                warnings = [f"raw/{record.slug}.md already exists with different content"]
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
                record.terminal = True
                return record
            note_rel, note_path = f"raw/{record.slug}.md", retarget
        else:  # same id, same text: the document is already in the vault, its members perhaps not
            _finish_container(record, record.slug, [record.classification], dict(record.budget))
            return pipeline_duplicates.record_existing_note(record, existing_meta)
    content = common._build_frontmatter(record.meta, record.linked_markdown)
    record.drain.core.write_note(
        note_rel,
        content,
        reason=(
            f"ingest {record.orig_name}{record.raised_why} -> raw/{record.slug}.md "
            + archived_at(record.archive_path.relative_to(record.drain.vault), record.original_sha)
        ),
        subtree="raw",
    )
    record_attachment_receipt(record)
    record.drain.manifest[record.original_sha] = record.slug
    files.save_manifest(record.drain.vault, record.drain.manifest)
    if getattr(record, "parent", None):
        from . import tier_conflicts

        tier_conflicts.record_parent_child_link(
            record.drain.vault, str(record.parent), record.slug,
        )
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
    from . import receipt_hooks

    receipt_hooks.record_claim_outcome(
        record,
        "written_pending_index",
        note_id=record.slug,
        archived_origin=str(record.archive_path.relative_to(record.drain.vault)),
        classification=record.classification,
        warnings=record.result.warnings,
        signed=True,
    )
    record.append("processed", entry)
    _expand_nested(record)
    record.claimed.unlink(missing_ok=True)  # last: after an error the file is still there to try again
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
    is_container = record.handler in pipeline_conflicts.CONTAINER_HANDLERS
    if nested:
        assert record.claimed is not None
        record.drain.open_containers.append(record.claimed)
        try:
            complete = pipeline_nested.process_nested(
                nested,
                parent_slug=record.slug,
                depth=record.depth,
                budget=record.budget,
                drain=record.drain,
                provenance=record.provenance,
                parent_tier=record.classification,
                parent_tier_authority=record.tier_floor_authority,
                parent_receipt_id=record.receipt_id,
                origin=claims.origin_of(record.claimed),
                admit=process_verified_claim,
            )
        finally:
            record.drain.open_containers.pop()
        if complete and is_container and record.original_sha:
            from . import tier_conflicts

            tier_conflicts.record_container_lineage(
                record.drain.vault,
                complete_containers=[(record.slug, record.original_sha)],
            )
        elif not complete:
            record.lineage_complete = False
    elif is_container and record.original_sha:
        from . import tier_conflicts

        tier_conflicts.record_container_lineage(
            record.drain.vault,
            complete_containers=[(record.slug, record.original_sha)],
        )
