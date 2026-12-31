"""Is this sha256 a DUPLICATE of an ingested document, or a RETRY of one the
engine failed to read?

The two look identical from the manifest, which is why they were confused: the
duplicate check keys on the ORIGINAL's sha256 and runs before extraction, so
nothing in it can see whether the note that sha already produced holds the
document or holds a failure to read it.
"""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from . import pipeline_files as files
from .handlers.base import NO_TEXT_MARKER
from .pipeline_anchor import record_attachment_receipt
from .._support.regular_file import read_regular_text

if TYPE_CHECKING:  # the stage record; a runtime import here would be a cycle
    from .pipeline_stages import ClaimRecord


def prior_extraction_failed(vault: Path, existing_id: str) -> bool:
    """True when the note this sha256 already produced is a FAILED EXTRACTION.

    An image whose OCR returned nothing is still ingested — its dimensions and
    format are a real record — but the note carries `NO_TEXT_MARKER` where its
    text should be. That note is not the document; it is the record of a
    failure to read it, and the document itself never entered the corpus.

    Until 2026-08-19 nothing could tell the two apart, and the consequence was
    permanent: the failed extraction put the binary in the ingest manifest, and
    re-offering the same bytes — after installing tesseract, after any handler
    improvement — was refused as "identical content already ingested". Measured
    on the reference vault the same day: 20 sources, every one a carve-out memo
    annex or scenario deck, each holding 616-4199 characters that the CURRENT
    engine reads perfectly, none of it reachable and none of it re-ingestible.

    The PDF handler never had this problem because it QUARANTINES a no-text-
    layer file, and a quarantined file never enters the manifest.
    """
    note = vault / "raw" / f"{existing_id}.md"
    try:
        return NO_TEXT_MARKER in read_regular_text(note, errors="replace")
    except OSError:
        return False


def rendition_slug(
    record: "ClaimRecord", note_path: Path, existing_meta: dict
) -> str:
    """``"<slug>-<ext>"`` when the incoming file is another FORMAT of the note
    already at ``<slug>``, else ``""``.

    The drop zone slugifies a filename STEM, so `memo_v15.pdf` and
    `memo_v15.md` claim one id and the second arrived as a
    ``note_id_collision`` — refused, reachable by nobody. Measured 2026-08-25
    on the reference vault: one such file in quarantine, and every future
    docx+pdf attachment pair would have joined it. A format twin is ingested
    under its own id instead; the version-link lane's format-twin rule
    (`versionlink_stages`) then proposes retiring it under the primary, which
    keeps the RETIREMENT an owner decision rather than an ingest-time guess.
    A same-format collision is still a collision.
    """
    assert record.claimed is not None
    incoming = record.claimed.suffix.casefold()
    existing = Path(str(existing_meta.get("origin") or "")).suffix.casefold()
    if not incoming or not existing or incoming == existing:
        return ""
    candidate = f"{record.slug}-{incoming.lstrip('.')}"
    if (note_path.parent / f"{candidate}.md").exists():
        return ""   # the rendition id is taken too — a real collision, refuse
    return candidate


def take_rendition(
    record: "ClaimRecord", note_path: Path, existing_meta: dict
) -> Path | None:
    """Retarget ``record`` at its rendition id, or ``None`` to refuse.

    Only the ``id`` moves. The archived original is unchanged and still the
    file this note came from, and every other key was already decided for
    these exact bytes.

    It REBUILT the metadata from ``pipeline._meta`` until 2026-08-25, and that
    silently undid the ENF-04 tier verdict: ``_meta`` declares ``Internal``
    for every drop-zone ingest, and the guard's raise, its
    ``classification_guard*`` stamps and the deliverable lane's declared tier
    are all written AFTER it returns. A rendition of an MNPI document was
    therefore signed as ``Internal``, admitted into the guard's own corpus at
    ``Internal``, and anchored at ``Internal`` — three lanes, one cause. The
    rebuild could never have been right either way: ``slug`` is ``_meta``'s
    only changed argument and it reaches exactly one key.
    """
    slug = rendition_slug(record, note_path, existing_meta)
    if not slug:
        return None
    record.append("renditions", {
        "file": record.orig_name, "id": slug, "primary": record.slug,
    })
    primary, record.slug = record.slug, slug
    record.meta["id"] = slug
    if record.deliverable:
        record.drain.lane.rename_journal(record, primary)
    return record.drain.vault / "raw" / f"{slug}.md"


def record_existing_note(
    record: "ClaimRecord", existing_meta: dict
) -> "ClaimRecord":
    """File the claim as a duplicate of the note ALREADY at ``record.slug``
    (same id, same bytes) and record its tier, so a capped reader learns the
    copy exists at a tier it cannot see rather than nothing at all."""
    from . import pipeline_conflicts
    from . import tier_conflicts
    from .pipeline_records import _quarantine_handler_failure

    assert record.claimed is not None
    record_attachment_receipt(record)
    record.drain.manifest[record.original_sha] = record.slug
    files.save_manifest(record.drain.vault, record.drain.manifest)
    if getattr(record, "parent", None):
        tier_conflicts.record_parent_child_link(
            record.drain.vault, str(record.parent), record.slug,
        )
    existing_tier = str(existing_meta.get("classification") or "")
    incoming_tier = getattr(record, "classification", "") or getattr(record, "tier_floor", "")
    conflict = None
    if incoming_tier:
        from .. import classification as cls

        tier_floor = getattr(record, "tier_floor", "") or ""
        floor_auth = getattr(record, "tier_floor_authority", "trusted_parent") or "trusted_parent"
        if getattr(record, "deliverable", False):
            authority = "deliverable_lane"
        elif tier_floor in cls.TIERS and cls.rank(tier_floor) >= cls.rank(incoming_tier):
            authority = floor_auth
        else:
            authority = "tierguard_verdict"
        res = pipeline_conflicts.apply_duplicate_tier_conflicts(
            record,
            record.slug,
            floors=[(incoming_tier, authority)],
            index=getattr(getattr(record.drain, "core", None), "index", None),
        )
        if res.propagation_error is not None:
            if res.primary_conflict is not None:
                res.primary_conflict["nested_propagation_error"] = res.propagation_error
            if res.conflicts:
                record.drain.report.setdefault("tier_conflicts", []).extend(res.conflicts)
            return _quarantine_handler_failure(
                record, f"conflict_nested_propagation_failed:{res.propagation_error}", [],
            )
        conflict = res.primary_conflict
        extras = [c for c in res.conflicts if c is not conflict]
        if extras:
            record.drain.report.setdefault("tier_conflicts", []).extend(extras)
    record.claimed.unlink(missing_ok=True)
    tier = conflict["effective_tier"] if conflict else (existing_tier or None)
    entry: dict = {
        "file": record.orig_name,
        "existing_id": record.slug,
        "classification": str(tier) if tier else None,
    }
    if conflict is not None:
        entry["tier_conflict"] = True
        entry["existing_classification"] = existing_tier or None
        entry["conflict_authority"] = conflict["authority"]
        record.drain.report.setdefault("tier_conflicts", []).append(conflict)
    from . import receipt_hooks

    receipt_status = (
        "awaiting_review"
        if conflict is not None and str(conflict.get("status") or "") != "applied"
        else "duplicate"
    )
    receipt_hooks.record_claim_outcome(
        record,
        receipt_status,
        reason="tier_conflict" if receipt_status == "awaiting_review" else "duplicate",
        note_id=record.slug,
        classification=str(tier) if tier else None,
        signed=True,
    )
    record.append("duplicates", entry)
    record.terminal = True
    return record


def record_duplicate(
    record: "ClaimRecord",
    existing_id: str,
    *,
    conflict: dict | None = None,
) -> "ClaimRecord":
    """Move the claimed file aside as a duplicate of an already-ingested note."""
    assert record.claimed is not None
    kept_name = files.fit_name(record.claimed.name)
    files.move_path(record.claimed, record.drain.duplicate_dir / kept_name, 2)
    existing_tier = files.existing_note_classification(record.drain.vault, existing_id)
    sidecar = f"identical content already ingested as raw/{existing_id}.md\n"
    if conflict is not None:
        sidecar += (
            f"tier conflict recorded: effective_tier={conflict['effective_tier']} "
            f"(existing={existing_tier or 'unlabelled'}, "
            f"authority={conflict['authority']}, status={conflict['status']})\n"
        )
        if getattr(record, "parent", None):
            sidecar += f"parent={record.parent}\n"
    files.write_sidecar(
        record.drain.duplicate_dir / f"{kept_name}.duplicate-of.txt",
        sidecar,
        2,
    )
    entry: dict = {
        "file": record.claimed.name,
        "existing_id": existing_id,
        "classification": conflict["effective_tier"] if conflict else existing_tier,
    }
    if conflict is not None:
        entry["tier_conflict"] = True
        entry["existing_classification"] = existing_tier
        entry["conflict_authority"] = conflict["authority"]
        record.drain.report.setdefault("tier_conflicts", []).append(conflict)
    from . import receipt_hooks

    receipt_status = (
        "awaiting_review"
        if conflict is not None and str(conflict.get("status") or "") != "applied"
        else "duplicate"
    )
    receipt_hooks.record_claim_outcome(
        record,
        receipt_status,
        reason="tier_conflict" if receipt_status == "awaiting_review" else "duplicate",
        note_id=existing_id,
        classification=str(entry.get("classification") or "") or None,
        signed=True,
    )
    record.append("duplicates", entry)
    record.terminal = True
    return record
