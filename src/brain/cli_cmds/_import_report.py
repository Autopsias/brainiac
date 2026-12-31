"""What a reader sees of an import report: `ingest`, `sync`, `check` and the local intake."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .. import classification as cls
from .._support.regular_file import read_regular_text
from ._common import _filter_dicts

_HIDDEN_NAME = "(above your level)"
_CONFLICT_KEYS = {"note_id", "existing_tier", "effective_tier", "parents", "sources"}
# What a limited reader sees of an import report. The first seven name notes, and each has
# its gate below. A new part is not shown until it is added here with a gate.
_SHOWN_PARTS = {
    "processed", "duplicates", "renditions", "skipped", "quarantined", "deliverables", "tier_conflicts",
    "egress", "duplicates_egress", "deliverables_withheld", "dry_run", "reason", "error", "tier_guard",
    "declassified", "kept_receipts",
    # Of the caller's own files: `_redact_inaccessible_receipt_ids` gates the receipts.
    "intake_dir", "destination", "claimed", "rejected", "staged_copies", "staged_receipts",
    "receipts", "ack_paths",
}


def _file_level(core, note_id: str) -> list[str]:
    """The levels of a raw note without the index: its file and a conflict on it."""
    from ..index_stages.floors import raw_note_conflict_tiers

    vault = getattr(core, "vault", None)
    state = _disk_duplicate_state(vault, f"raw/{note_id}.md") if vault else None
    return [state[0], *raw_note_conflict_tiers(vault, note_id)] if state else []


def _reader(core, max_tier: str):
    """``readable(note_id, *tiers)``: may a reader at ``max_tier`` see this note's name?"""
    from ..index_stages.floors import _strictest_tier

    def readable(note_id: str, *tiers: str) -> bool:
        known = list(tiers)
        try:
            if note := core.get(note_id):
                known.append(note.get("classification") or "")
        except sqlite3.Error:
            known.append(cls.DEFAULT_DENY_TIER)  # no readable index: deny
        # A note of this run is not in the index yet: its file says the level.
        known += _file_level(core, note_id)
        level = _strictest_tier(known) if known else cls.DEFAULT_DENY_TIER
        return bool(_filter_dicts([{"id": note_id, "classification": level}], max_tier)[0])

    return readable


def _gate_conflicts(res: dict, readable) -> None:
    kept = [c for c in res.pop("tier_conflicts", None) or []
            if readable(c["note_id"], c["existing_tier"], c["effective_tier"])]
    for c in kept:  # a readable child can name a parent that is hidden now
        if "parents" in c:
            c["parents"] = [p for p in c["parents"] if readable(p)]
        sources = c.get("sources") or []
        hidden = [s for s in sources if s.get("parent") and not readable(s["parent"])]
        if hidden:  # its file name and hash describe the hidden archive too
            c["sources"] = [{} if s in hidden else s for s in sources]
            for key in set(c) - _CONFLICT_KEYS:
                del c[key]
    if kept:
        res["tier_conflicts"] = kept


def _gate_parents(res: dict, readable) -> None:
    """A member has the level of its archive, so a hidden archive hides both names."""
    for bucket in ("processed", "duplicates", "renditions", "skipped", "quarantined"):
        for entry in res.get(bucket) or []:
            if not entry.get("parent") or readable(entry["parent"]):
                continue
            if bucket in ("skipped", "quarantined"):  # the row stays: no file is lost silently
                reason = entry["reason"]
                entry.clear()
                entry.update(file=_HIDDEN_NAME, reason=reason)
            else:
                del entry["parent"]


def _drop_error_text(res: dict) -> None:
    """``code:Kind: message`` keeps the code and the kind: the message can hold a path."""
    if "error" in res:
        res["error"] = str(res["error"]).split(": ")[0]
    for bucket in ("skipped", "quarantined", "rejected"):
        for entry in res.get(bucket) or []:
            entry["reason"] = str(entry.get("reason") or "").split(": ")[0]
            # The claim of an archive member has the name of its archive.
            if entry["reason"] == "repeated_ingest_failure" and "held" not in entry:
                entry["file"] = _HIDDEN_NAME


def limit_sync_report(res: dict | None, max_tier: str) -> None:
    """Take the names of drafts and changed notes out of a `sync` or `snapshot` result."""
    if not res or max_tier == cls.TIERS[-1]:
        return
    if isinstance(res.get("drain"), dict):
        res["drain"].pop("details", None)
    for part in (res, res.get("snapshot") or {}):
        if (paths := part.pop("withheld_drift_paths", None)) is not None:
            part["withheld_drift"] = len(paths)


def _gate_named_notes(res: dict, core, max_tier: str) -> None:
    """A report names notes outside its two gated lists too: gate each at its level.
    A refused deliverable keeps its row and loses only the name of its twin."""
    readable = _reader(core, max_tier)
    _gate_conflicts(res, readable)
    _gate_parents(res, readable)
    for entry in res.get("processed") or []:
        if entry.get("autolink_added"):
            entry["autolink_added"] = [n for n in entry["autolink_added"] if readable(n)]
    if renditions := res.get("renditions"):
        res["renditions"] = [r for r in renditions if readable(r["id"]) and readable(r["primary"])]
    if deliverables := res.get("deliverables"):
        res["deliverables"] = [d for d in deliverables if readable(d["id"])]
        if hidden := len(deliverables) - len(res["deliverables"]):
            res["deliverables_withheld"] = hidden
    for entry in res.get("quarantined") or []:
        if entry.get("existing_id") and not readable(
            entry["existing_id"], entry.get("existing_classification") or "",
            entry.get("declared_classification") or "",
        ):
            del entry["existing_id"]
            entry.pop("existing_classification", None)


def _apply_intake_egress_filters(res: dict, core, caller_max_tier: str, *, protect_fn) -> None:
    """Gate each note that an import report names (ADR-0003 Ruling 8), for
    ``ingest``, ``sync`` and the local intake: ``duplicates`` carries a real
    note id as much as ``processed`` does."""
    if res.get("processed"):
        surfaced, egress_report = _filter_dicts(res["processed"], caller_max_tier)
        res["processed"] = surfaced
        res["egress"] = egress_report
    if res.get("duplicates"):
        gated_dups = [
            {
                **entry,
                "classification": protect_fn(
                    core,
                    str(entry.get("existing_id") or ""),
                    claimed_tier=entry.get("classification"),
                ),
            }
            for entry in res["duplicates"]
        ]
        dup_surfaced, dup_egress = _filter_dicts(gated_dups, caller_max_tier)
        res["duplicates"] = dup_surfaced
        res["duplicates_egress"] = dup_egress
    _gate_named_notes(res, core, caller_max_tier)
    if caller_max_tier != cls.TIERS[-1]:
        if hidden_parts := sorted(set(res) - _SHOWN_PARTS):
            for key in hidden_parts:
                del res[key]
            res["not_shown"] = hidden_parts
        _drop_error_text(res)


def gate_sync_ingest_report(sync_res: dict | None, core, max_tier: str) -> None:
    """The import part of a `sync` result gets the gates of `brain ingest`."""
    from ..ingest.receipts import default_host_principal

    limit_sync_report(sync_res, max_tier)
    if not (report := (sync_res or {}).get("ingest")):
        return
    _apply_intake_egress_filters(report, core, max_tier, protect_fn=_protected_existing_classification)
    principal = default_host_principal(role=getattr(core, "role", None) or "host", max_tier=max_tier)
    _redact_inaccessible_receipt_ids(report, core.vault, principal, core)


def _index_duplicate_rows_and_floors(core, existing_id: str, rel: str):
    """Read protected index rows and persisted floors for ``existing_id``."""
    from ..index_stages.sync import load_classification_floors

    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if conn is None or not callable(getattr(conn, "execute", None)):
        return None
    try:
        rows = conn.execute(
            "SELECT classification, path, content_hash FROM notes WHERE id=?",
            (existing_id,),
        ).fetchall()
        floor_by_id, floor_by_path = load_classification_floors(conn)
    except Exception:  # noqa: BLE001 — fail closed on index lookup failure
        return None
    floors = [t for t in (floor_by_id.get(existing_id), floor_by_path.get(rel)) if t]
    return rows, floors


def _disk_duplicate_state(vault, rel: str) -> tuple[str, str] | None:
    """Return ``(declared_tier, content_sha256)`` for ``rel`` on disk, or None."""
    from pathlib import Path

    from .. import frontmatter as fm
    from .._support.containment import contained_in
    from ..notes import sha256_text

    vpath = Path(vault)
    target = vpath / rel
    if not contained_in(target, vpath / "raw") or not target.is_file():
        return None
    try:
        text = read_regular_text(target)
        meta, _ = fm.parse_text(text)
    except (OSError, UnicodeDecodeError):
        return None
    raw_tier = meta.get("classification")
    if not isinstance(raw_tier, str) or raw_tier.strip() not in cls.RANK:
        return None
    return raw_tier.strip(), sha256_text(text)


def _protected_existing_classification(
    core, existing_id: str, *, claimed_tier: str | None = None,
) -> str:
    """Resolve a duplicate note's classification through the protected index.

    Fails closed to ``DEFAULT_DENY_TIER`` (MNPI) on unresolved lookup, path
    mismatch, unaudited raw-file edit/drift, or tier mismatch."""
    from ..index_stages.floors import raw_note_conflict_tiers
    from ..index_stages.sync import _chain_key, _strictest_tier

    if not existing_id or not getattr(core, "vault", None):
        return cls.DEFAULT_DENY_TIER
    rel = f"raw/{existing_id}.md"
    loaded = _index_duplicate_rows_and_floors(core, existing_id, rel)
    if loaded is None:
        return cls.DEFAULT_DENY_TIER
    rows, floors = loaded
    if not rows:
        return cls.DEFAULT_DENY_TIER
    if any(_chain_key(str(r[1] or ""), core.vault) != rel for r in rows):
        return cls.DEFAULT_DENY_TIER
    idx_tier = _strictest_tier([*(r[0] for r in rows), *floors])
    if idx_tier is None:
        return cls.DEFAULT_DENY_TIER
    disk = _disk_duplicate_state(core.vault, rel)
    if disk is None:
        return cls.DEFAULT_DENY_TIER
    disk_tier, disk_digest = disk
    if cls.normalize(disk_tier) != idx_tier:
        return cls.DEFAULT_DENY_TIER
    if any(not str(r[2] or "") or str(r[2]) != disk_digest for r in rows):
        return cls.DEFAULT_DENY_TIER
    # After the disk comparison: the file keeps its old level while a conflict raises it.
    tier = _strictest_tier([idx_tier, *raw_note_conflict_tiers(core.vault, existing_id)]) or cls.DEFAULT_DENY_TIER
    if claimed_tier is not None and cls.normalize(claimed_tier) != tier:
        return cls.DEFAULT_DENY_TIER
    return tier


def _redact_inaccessible_receipt_ids(res: dict, vault: Path, principal, core) -> None:
    """Remove any receipt identifier the caller's principal is not authorized to read,
    and the level and project in the path of a deliverable held above its cap."""
    from ..ingest.receipt_store import is_receipt_accessible, normalize_principal

    for bucket in (
        "processed",
        "duplicates",
        "quarantined",
        "skipped",
        "renditions",
        "claimed",
        "rejected",
    ):
        items = res.get(bucket)
        if not isinstance(items, list):
            continue
        for entry in items:
            if isinstance(entry, dict) and "held" in entry:
                caller = normalize_principal(principal)
                level = entry["held"].split("/")[2]
                if caller is None or cls.rank(level) > cls.rank(caller["max_tier"]):
                    entry.update(held="inbox/_held", file=_HIDDEN_NAME)
                    entry.pop("remedy", None)
            if isinstance(entry, dict) and "receipt_id" in entry:
                rid = entry.get("receipt_id")
                if not (rid and is_receipt_accessible(vault, str(rid), principal, core=core)):
                    entry.pop("receipt_id", None)
    if isinstance(res.get("staged_receipts"), list):
        res["staged_receipts"] = [
            rid
            for rid in res["staged_receipts"]
            if rid and is_receipt_accessible(vault, str(rid), principal, core=core)
        ]
