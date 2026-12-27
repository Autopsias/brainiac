"""Thin pipeline hooks connecting ingest stages to host-private receipts (RECEIPT-01)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import classification as cls
from . import deliverable_claims as claims
from .receipt_store import (
    append_child_receipt,
    find_staged_receipt_for_claim,
    is_receipt_accessible,
    save_receipt,
    update_receipt,
)
from .receipts import (
    build_receipt_record,
    can_authorized_read_find,
    recovery_instructions_for,
    safe_origin_name,
    verify_media_type,
)


def _record_destination(record: Any) -> str:
    if getattr(record, "deliverable", False):
        project = getattr(record, "project", None)
        return f"inbox/_deliverables/{project}" if project else "inbox/_deliverables"
    return "inbox"


def held_remedy(record: Any) -> str:
    """What to do with a deliverable that this claim put in ``inbox/_held/``, or ``""``."""
    held = getattr(record, "held", None)
    return claims.held_fields(record.claimed, held).get("remedy", "") if held else ""


def _record_source_trust(record: Any) -> str:
    prov = getattr(record, "provenance", None)
    if isinstance(prov, dict):
        if prov.get("verified"):
            return "verified_email"
        if prov.get("trust"):
            return str(prov["trust"])
    if getattr(record, "deliverable", False):
        return "deliverable_lane"
    if getattr(getattr(record, "drain", None), "operation", None) == "local_intake":
        return "local_intake"
    return "host_owner"


def _record_initial_classification(record: Any) -> str:
    for candidate in (
        getattr(record, "classification", ""),
        getattr(record, "requested_classification", ""),
        getattr(record, "tier_floor", ""),
    ):
        if isinstance(candidate, str) and candidate.strip() in cls.RANK:
            return candidate.strip()
    return "Internal"


def visible_receipt_id(
    drain: Any,
    receipt_id: str | None,
    *,
    min_classification: str | None = None,
) -> str | None:
    """Return ``receipt_id`` only when ``drain.principal`` is authorized to inspect it."""
    if not receipt_id or drain is None:
        return None
    vault = getattr(drain, "vault", None)
    principal = getattr(drain, "principal", None)
    if vault is None or principal is None:
        return None
    if is_receipt_accessible(
        Path(vault),
        receipt_id,
        principal,
        core=getattr(drain, "core", None),
        min_classification=min_classification,
    ):
        return receipt_id
    return None


def bind_claim_receipt(record: Any) -> str | None:
    """Bind an in-flight staged receipt or mint a new host receipt when a claim is read."""
    drain = record.drain
    principal = getattr(drain, "principal", None)
    if principal is None:
        return None
    vault = Path(drain.vault)
    dest = _record_destination(record)
    sha = str(getattr(record, "original_sha", "") or "")
    raw_bytes = getattr(record, "original_bytes", None) or b""
    origin = safe_origin_name(record.orig_name)
    vtype = verify_media_type(raw_bytes, origin) if raw_bytes else "application/octet-stream"
    parent_rid = getattr(record, "parent_receipt_id", None)

    if parent_rid is None and sha:
        existing = find_staged_receipt_for_claim(
            vault,
            destination=dest,
            sha256=sha,
            principal=principal,
            staged_file=record.orig_name,
        )
        if existing is not None:
            rid = str(existing["receipt_id"])
            record.receipt_id = rid
            record.receipt_principal = existing.get("principal")
            if existing.get("status") == "received":
                update_receipt(vault, rid, {
                    "status": "processing",
                    "stage": "processing",
                    "verified_type": vtype,
                })
            return rid

    rec = build_receipt_record(
        vault,
        principal=principal,
        destination=dest,
        operation="ingest_nested" if parent_rid else getattr(drain, "operation", "ingest_dropzone"),
        status="processing",
        sha256=sha,
        size_bytes=len(raw_bytes),
        verified_type=vtype,
        safe_origin=origin,
        source_trust=_record_source_trust(record),
        classification=_record_initial_classification(record),
        parent_receipt_id=parent_rid,
        limits=getattr(drain, "transfer_limits", None),
    )
    save_receipt(vault, rec)
    rid = str(rec["receipt_id"])
    record.receipt_id = rid
    record.receipt_principal = rec.get("principal")
    if parent_rid:
        append_child_receipt(vault, parent_rid, rid)
    return rid


def record_preflight_receipt(
    drain: Any,
    orig_name: str,
    status: str,
    reason: str,
    *,
    warnings: list[str] | None = None,
    size_bytes: int = 0,
    destination: str = "inbox",
    parent_receipt_id: str | None = None,
    classification: str = "Internal",
    remedy: str = "",
) -> str | None:
    """Persist a receipt for a file rejected before bytes completed transfer/read."""
    principal = getattr(drain, "principal", None)
    if principal is None:
        return None
    vault = Path(drain.vault)
    origin = safe_origin_name(orig_name)
    remedy = remedy or (
        recovery_instructions_for(reason, warnings)
        if status in ("quarantined", "failed")
        else ""
    )
    rec = build_receipt_record(
        vault,
        principal=principal,
        destination=destination,
        operation="ingest_nested" if parent_receipt_id else getattr(drain, "operation", "ingest_dropzone"),
        status=status,
        sha256="",
        size_bytes=size_bytes,
        verified_type="application/octet-stream",
        safe_origin=origin,
        source_trust="host_owner",
        classification=classification,
        warnings=warnings,
        recovery_instructions=remedy,
        parent_receipt_id=parent_receipt_id,
        limits=getattr(drain, "transfer_limits", None),
    )
    rec["reason"] = str(reason or "")
    save_receipt(vault, rec)
    rid = str(rec["receipt_id"])
    if parent_receipt_id:
        append_child_receipt(vault, parent_receipt_id, rid)
    return rid


def record_claim_outcome(
    record: Any,
    status: str,
    *,
    reason: str = "",
    warnings: list[str] | None = None,
    note_id: str | None = None,
    archived_origin: str | None = None,
    classification: str | None = None,
    signed: bool = False,
) -> None:
    """Update the host receipt bound to ``record`` with its pipeline outcome."""
    rid = getattr(record, "receipt_id", None)
    if not rid:
        rid = bind_claim_receipt(record)
    if not rid:
        return
    vault = Path(record.drain.vault)
    final_status = status
    stage = status
    if status == "written_pending_index":
        check_principal = (
            getattr(record, "receipt_principal", None)
            or getattr(record.drain, "principal", None)
        )
        if note_id and can_authorized_read_find(
            record.drain.core, note_id, check_principal,
        ):
            final_status = "indexed"
            stage = "indexed"
        else:
            final_status = "processing"
            stage = "written_pending_index"
    updates: dict[str, Any] = {
        "status": final_status,
        "stage": stage,
        "source_trust": _record_source_trust(record),
    }
    if reason:
        updates["reason"] = str(reason)
    if warnings is not None:
        updates["warnings"] = [str(w) for w in warnings if str(w).strip()]
    remedy = held_remedy(record)
    if remedy or final_status in ("quarantined", "failed"):
        updates["recovery_instructions"] = remedy or recovery_instructions_for(reason, warnings)
    if note_id:
        updates["note_id"] = str(note_id)
    if archived_origin:
        updates["archived_origin"] = str(archived_origin)
    if classification and classification in cls.RANK:
        updates["classification"] = classification
    if signed:
        updates["signed"] = True
    update_receipt(vault, rid, updates)
