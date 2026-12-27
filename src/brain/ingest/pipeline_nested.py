"""Expand bounded nested ingest candidates."""
from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Callable

from .. import classification as cls
from . import deliverable_claims as claims
from . import handlers as H
from . import pipeline_common as common
from . import pipeline_files as files
from .pipeline_records import ClaimRecord


def _record_nested_preflight(
    drain: Any,
    bucket: str,
    *,
    name: str,
    status: str,
    reason: str,
    parent_slug: str,
    parent_receipt_id: str | None,
    parent_tier: str,
    size_bytes: int = 0,
) -> None:
    from . import receipt_hooks

    rid = receipt_hooks.record_preflight_receipt(
        drain,
        name,
        status,
        reason,
        size_bytes=size_bytes,
        parent_receipt_id=parent_receipt_id,
        classification=parent_tier or "Internal",
    )
    entry = {"file": name, "reason": reason, "parent": parent_slug}
    vis = receipt_hooks.visible_receipt_id(
        drain, rid, min_classification=parent_tier or None,
    )
    if vis:
        entry["receipt_id"] = vis
    drain.report[bucket].append(entry)


def _admit_nested_item(
    idx: int,
    item: dict[str, Any],
    *,
    parent_slug: str,
    depth: int,
    budget: dict[str, int],
    max_nested_bytes: int,
    custom_decomp_cap: bool,
    drain: Any,
    admit: Callable[[ClaimRecord], Any],
    provenance: dict[str, Any] | None,
    parent_tier: str,
    parent_tier_authority: str,
    parent_receipt_id: str | None,
    origin: claims.Origin | None,
) -> bool:
    from . import receipt_hooks

    name = H.strip_control_chars(item.get("name") or f"member-{idx}")
    data = item.get("data", b"")
    if (
        budget["items"] >= common.MAX_TOTAL_NESTED_ITEMS
        or budget["bytes"] + len(data) > max_nested_bytes
    ):
        reason = "decompressed_limit_exceeded" if custom_decomp_cap else "nested_budget_exceeded"
        _record_nested_preflight(
            drain,
            "quarantined",
            name=name,
            status="quarantined",
            reason=reason,
            parent_slug=parent_slug,
            parent_receipt_id=parent_receipt_id,
            parent_tier=parent_tier,
            size_bytes=len(data),
        )
        return False
    budget["items"] += 1
    budget["bytes"] += len(data)
    extension = Path(name).suffix.lower()
    safe_stem = files.slugify_stem(Path(name).stem)
    synthetic_name = f"{parent_slug}-nested-{idx}-{safe_stem}{extension}"
    try:
        if origin is None:
            temp_path = files.unique_destination(drain.processing_dir, synthetic_name)
            files.write_new_nofollow(temp_path, data, 2)
        else:  # a member of a deliverable archive is claimed as one, never below the archive
            part = files.new_claim_part(drain.inbox, claims.MEMBER_PREFIX)
            files.write_new_nofollow(part, data, 4)
            level = max(origin.level, parent_tier, key=cls.rank)
            temp_path = files.publish_claim(part, level, origin.project, synthetic_name)
    except OSError as exc:
        _record_nested_preflight(
            drain,
            "skipped",
            name=name,
            status="skipped",
            reason=f"nested_write_error:{type(exc).__name__}",
            parent_slug=parent_slug,
            parent_receipt_id=parent_receipt_id,
            parent_tier=parent_tier,
            size_bytes=len(data),
        )
        return False
    member = claims.origin_of(temp_path)
    record = ClaimRecord(
        drain=drain,
        path=temp_path,
        orig_name=name,
        claimed=temp_path,
        original_bytes=data,
        original_sha=files.sha256_bytes(data),
        provenance=provenance,
        depth=depth + 1,
        budget=budget,
        parent=parent_slug,
        deliverable=member is not None,
        project=member.project if member else None,
        requested_classification=member.level if member else "",
        tier_floor=parent_tier,
        tier_floor_authority=parent_tier_authority,
        parent_receipt_id=parent_receipt_id,
    )
    receipt_hooks.bind_claim_receipt(record)
    try:
        res = admit(record)
        return bool(getattr(res, "lineage_complete", True))
    except Exception as exc:
        if common._is_systemic_error(exc):
            if origin is not None and temp_path.exists():
                # If this fails too, the stale sweep holds it later.
                with contextlib.suppress(OSError):
                    record.held = files.give_back(temp_path, drain.inbox)
                    drain.report["quarantined"].append(
                        {"file": name, "reason": "archive_member_interrupted", "parent": parent_slug,
                         **claims.held_fields(temp_path, record.held)})
                    receipt_hooks.record_claim_outcome(
                        record, "failed", reason="archive_member_interrupted",
                        classification=record.requested_classification)
            raise
        reason = "nested_processing_error"
        if temp_path.exists():
            record.held = files.quarantine_claim(
                temp_path,
                drain.quarantine_dir,
                reason,
                [f"{type(exc).__name__}: {exc}"],
            )
        receipt_hooks.record_claim_outcome(
            record,
            "failed",
            reason=reason,
            warnings=[f"{type(exc).__name__}: {exc}"],
            classification=parent_tier or "Internal",
        )
        entry = {"file": name, "reason": reason, "parent": parent_slug,
                 **claims.held_fields(temp_path, record.held)}
        vis = receipt_hooks.visible_receipt_id(
            drain, record.receipt_id, min_classification=parent_tier or None,
        )
        if vis:
            entry["receipt_id"] = vis
        drain.report["quarantined"].append(entry)
        return False


def process_nested(
    nested: list[dict[str, Any]],
    *,
    parent_slug: str,
    depth: int,
    budget: dict[str, int],
    drain: Any,
    admit: Callable[[ClaimRecord], Any],
    provenance: dict[str, Any] | None = None,
    parent_tier: str = "",
    parent_tier_authority: str = "trusted_parent",
    parent_receipt_id: str | None = None,
    origin: claims.Origin | None = None,
) -> bool:
    """Re-enter admission for each safe synthetic nested candidate.

    Returns ``True`` only when every member completed without depth/budget
    truncation, write/processing errors, or incomplete child containers.
    """
    if not nested:
        return True
    limits = getattr(drain, "transfer_limits", None)
    custom_decomp_cap = (
        limits is not None and limits.max_decompressed_bytes < common.MAX_TOTAL_NESTED_BYTES
    )
    max_nested_bytes = (
        min(common.MAX_TOTAL_NESTED_BYTES, limits.max_decompressed_bytes)
        if limits is not None
        else common.MAX_TOTAL_NESTED_BYTES
    )
    if depth >= common.MAX_NESTED_DEPTH:
        for item in nested:
            _record_nested_preflight(
                drain,
                "skipped",
                name=H.strip_control_chars(item.get("name") or "?"),
                status="skipped",
                reason="nested_depth_exceeded",
                parent_slug=parent_slug,
                parent_receipt_id=parent_receipt_id,
                parent_tier=parent_tier,
            )
        return False
    all_complete = True
    for idx, item in enumerate(nested):
        ok = _admit_nested_item(
            idx,
            item,
            parent_slug=parent_slug,
            depth=depth,
            budget=budget,
            max_nested_bytes=max_nested_bytes,
            custom_decomp_cap=custom_decomp_cap,
            drain=drain,
            admit=admit,
            provenance=provenance,
            parent_tier=parent_tier,
            parent_tier_authority=parent_tier_authority,
            parent_receipt_id=parent_receipt_id,
            origin=origin,
        )
        if not ok:
            all_complete = False
    return all_complete
