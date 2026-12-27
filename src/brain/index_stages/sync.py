"""Reconcile indexed notes with vault state."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..notes import Note, scan_vault
from ..runtime.progress import ProgressReporter

if TYPE_CHECKING:
    from ..index.protocols import IndexHost


@dataclass
class SyncCounts:
    """Track one atomic incremental reconciliation."""

    added: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    rebased: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "added": self.added,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "deleted": self.deleted,
            "rebased": self.rebased,
        }


def _clear_search_caches(index: IndexHost) -> None:
    index._title_phrase_records_cache = None
    index._identity_owner_cache.clear()
    index._title_phrase_match_cache.clear()
    index._literal_text_cache.clear()


def _announce_escalation(index: IndexHost, reason: str, detail: str) -> None:
    """Say — before it starts — that a `sync` has become a full rebuild.

    This line is NOT gated on `progress_enabled()`, unlike the per-batch
    heartbeat. A rebuild escalation is rare, is the most expensive thing this
    engine does, and is a DECISION rather than a progress tick, so it is
    announced even into a redirected launchd log.

    Field cost (2026-08-26): a `sync` silently became a 9h45m rebuild of 2,959
    notes. Nothing in any log said it had escalated or why. Three sessions read
    the CPU-burning, byte-frozen process as a hang, and one recommended killing
    it minutes before it succeeded.
    """
    print(
        f"brain: sync ESCALATED to a full index rebuild ({reason}) — {detail}. "
        f"Every note in {index.db_path} is re-embedded; on a large vault this "
        "takes hours. Set BRAIN_PROGRESS=1 for per-batch progress.",
        file=sys.stderr,
        flush=True,
    )


def _upgrade_schema_in_place(index: IndexHost, vault: Path) -> int | None:
    """Format 4 -> 5 without re-embedding; the notes filled, or None.

    Format 5 added ONE nullable column, ``notes.frontmatter`` (PV-01). Its
    docstring in ``_schema`` ruled that filling it "means re-reading every
    note, which is a rebuild" — but a rebuild also re-embeds every chunk, and
    the chunks do not change between 4 and 5. Measured 2026-09-11 on the
    reference vault: the full rebuild was estimated at 13 hours; reading every
    note's frontmatter took 99 s. So: add the column, fill it from every note
    whose ``content_hash`` still matches the index, stamp the version, and let
    the incremental sync that follows rewrite the few notes that changed
    (``_write_planned`` names the column now that it exists). Any other
    version gap still escalates to a full rebuild.
    """
    if index.get_meta("schema_version") != "4" or not index._notes_columns():
        return None
    from ..provenance import index_frontmatter_json  # local: import cycle

    conn = index.conn
    conn.execute("BEGIN IMMEDIATE")
    if index.FRONTMATTER_COL not in index._notes_columns():
        conn.execute(f"ALTER TABLE notes ADD COLUMN {index.FRONTMATTER_COL} TEXT")
    index._frontmatter_column = None  # re-read the PRAGMA on the next use
    indexed = dict(conn.execute("SELECT path, content_hash FROM notes").fetchall())
    filled = 0
    # ponytail: a second vault scan (sync scans again right after); fold the
    # two together if a vault ever makes this scan cost more than seconds.
    for note in scan_vault(vault):
        path = note.path.as_posix()
        if indexed.get(path) != note.content_hash:
            continue  # changed since indexing: the sync below rewrites it
        conn.execute(
            f"UPDATE notes SET {index.FRONTMATTER_COL}=? WHERE path=?",  # nosec B608
            (index_frontmatter_json(note.meta), path),
        )
        filled += 1
    index._set_meta("schema_version", "5")
    conn.commit()
    print(
        f"brain: index schema upgraded in place 4 -> 5 ({filled} notes filled, "
        "no re-embed)",
        file=sys.stderr,
        flush=True,
    )
    return filled


def _fallback_rebuild(
    index: IndexHost, vault: Path, json_mode: bool, **guard: Any
) -> dict[str, Any] | None:
    if not index._schema_ready():
        _upgrade_schema_in_place(index, vault)
    if not index._schema_ready():
        from .settings import SCHEMA_VERSION

        _announce_escalation(
            index, "no-schema",
            f"index schema is {index.get_meta('schema_version')!r}, "
            f"this engine needs {SCHEMA_VERSION!r}",
        )
        result = index.rebuild(vault, json_mode=json_mode, **guard)
        result["mode"] = "rebuild(no-schema)"
        return result
    if not index.model_matches():
        _announce_escalation(
            index, "model-change",
            f"index was built with {index.get_meta('embed_model')!r} "
            f"(dim {index.get_meta('embed_dim')}), this process has "
            f"{index.embedder.model_id!r} (dim {index.embedder.dim})",
        )
        result = index.rebuild(vault, json_mode=json_mode, **guard)
        result["mode"] = "rebuild(model-change)"
        return result
    return None


def _scan_sync_inputs(
    index: IndexHost, vault: Path
) -> tuple[dict[str, Note], dict[str, tuple[int, str, str]], dict[str, int]]:
    scan_stats: dict[str, int] = {}
    on_disk = {
        note.path.as_posix(): note for note in scan_vault(vault, stats=scan_stats)
    }
    indexed = {
        row[0]: (int(row[1]), row[2] or "", row[3] or "")
        for row in index.conn.execute(
            "SELECT path, rowid, content_hash, classification FROM notes"
        ).fetchall()
    }
    return on_disk, indexed, scan_stats


def _rebase_moved_notes(
    index: IndexHost,
    on_disk: dict[str, Note],
    local_indexed: dict[str, tuple[int, str, str]],
    *,
    floor_by_path: dict[str, str] | None = None,
    vault: Path | None = None,
) -> int:
    """Rebase content-identical moves before path-keyed reconciliation, skipping
    any destination whose classification floor is stricter than the moved note."""
    from ..classification import normalize, rank

    gone: dict[str, list[tuple[str, int, str]]] = {}
    for path, (note_rowid, content_hash, tier) in local_indexed.items():
        if path not in on_disk and content_hash:
            gone.setdefault(content_hash, []).append((path, note_rowid, tier))
    rebased = 0
    for path, note in on_disk.items():
        if path in local_indexed:
            continue
        if floor_by_path and vault is not None:
            dest_floor = floor_by_path.get(_chain_key(path, vault))
            if dest_floor and rank(normalize(dest_floor)) > rank(normalize(note.classification)):
                continue
        candidates = gone.get(note.content_hash)
        if not candidates:
            continue
        old_path, note_rowid, tier = candidates.pop()
        index.conn.execute("UPDATE notes SET path=? WHERE rowid=?", (path, note_rowid))
        del local_indexed[old_path]
        local_indexed[path] = (note_rowid, note.content_hash, tier)
        rebased += 1
    return rebased


def _indexed_rows_by_id(index: IndexHost) -> dict[str, list[tuple[int, str, str]]]:
    """Group every indexed note row by id so duplicate-id rows cannot hide a
    stricter classification floor based on SQLite row order."""
    by_id: dict[str, list[tuple[int, str, str]]] = {}
    for row in index.conn.execute(
        "SELECT id, rowid, path, classification FROM notes"
    ).fetchall():
        note_id = row[0]
        if not note_id:
            continue
        by_id.setdefault(str(note_id), []).append(
            (int(row[1]), str(row[2]), row[3] or "")
        )
    return by_id


def _protected_stale_paths(
    on_disk: dict[str, Note],
    local_indexed: dict[str, tuple[int, str, str]],
    indexed_rows_by_id: dict[str, list[tuple[int, str, str]]],
    *,
    vault: Path,
    signed_hashes: dict[str, str] | None,
    dispositions: dict[str, dict] | None,
) -> set[str]:
    """Paths gone from disk whose note id moved onto a new or existing indexed
    path with an unexplained downgrade — keep every stale row that establishes
    the stricter classification floor intact."""
    from ..classification import rank

    protected: set[str] = set()
    for path, note in on_disk.items():
        if path in local_indexed and local_indexed[path][1] == note.content_hash:
            continue
        rows = indexed_rows_by_id.get(note.id)
        if not rows:
            continue
        tiers = [tier for _rowid, _prior_path, tier in rows]
        if path in local_indexed:
            tiers.append(local_indexed[path][2])
        effective_old = _strictest_tier(tiers)
        if effective_old is None or not _refused_downgrade(
            path, note, effective_old, vault=vault,
            signed_hashes=signed_hashes, dispositions=dispositions,
        ):
            continue
        new_rank = rank(note.classification)
        for _prior_rowid, prior_path, prior_tier in rows:
            if prior_path not in on_disk and rank(prior_tier) > new_rank:
                protected.add(prior_path)
    return protected


def _delete_stale_notes(
    index: IndexHost,
    on_disk: dict[str, Note],
    local_indexed: dict[str, tuple[int, str, str]],
    *,
    protected_paths: set[str] | None = None,
) -> int:
    """Propagate deletes before inserts can encounter same-id renames."""
    deleted = 0
    keep = protected_paths or set()
    for path, (note_rowid, _content_hash, _tier) in local_indexed.items():
        if path not in on_disk and path not in keep:
            index._delete_note(note_rowid)
            deleted += 1
    return deleted


def _chain_key(path: str, vault: Path) -> str:
    """The audit chain's vault-RELATIVE spelling of an on-disk path key.

    The chain and the drift dispositions record paths relative to the vault;
    sync's on_disk keys and the index's ``notes.path`` are scanner-resolved
    absolute paths — and "resolved" can differ between the two legs on a
    symlinked prefix (macOS ``/var`` vs ``/private/var``). Both sides resolved,
    one subtraction: the identity the triage flow (verify-audit, dispositions)
    already uses."""
    try:
        return Path(path).resolve().relative_to(Path(vault).resolve()).as_posix()
    except (ValueError, OSError):
        return path


def _refused_downgrade(
    path: str,
    note: Note,
    old_tier: str,
    *,
    vault: Path,
    signed_hashes: dict[str, str] | None,
    dispositions: dict[str, dict] | None,
) -> bool:
    """VULN-3387 (external pentest 2026-08): an out-of-band edit LOWERING a
    note's classification must not be honored by the index until the audit
    chain or a triaged disposition explains these exact bytes. The egress gate
    trusts the index, so an unexplained relabel (Confidential -> Internal)
    would otherwise hand higher-tier content to capped readers — the Cowork
    VM leg — within one sync. A RAISE is always honored (fail-closed
    direction), and these exact bytes being signed means the change came
    through the audited write path. Unrecognised/missing labels are never
    refused here: read-time default-deny normalization already fail-closes
    them to MNPI, which is the restrictive direction."""
    from ..classification import rank

    # The read filter's ranking on BOTH sides: an unknown/empty old tier reads
    # as MNPI, so lowering it out-of-band to Public is a downgrade too, and a
    # padded " Public" is Public.
    old_rank = rank(old_tier)
    new_rank = rank(note.classification)
    if new_rank >= old_rank:
        return False
    rel = _chain_key(path, vault)
    return not _bytes_are_audited(
        note, rel, signed_hashes=signed_hashes, dispositions=dispositions)


def _bytes_are_audited(
    note: Note,
    rel: str,
    *,
    signed_hashes: dict[str, str] | None,
    dispositions: dict[str, dict] | None,
) -> bool:
    """Did THESE EXACT BYTES come through the audited write path, or get
    triaged by the owner afterwards?

    The predicate behind the VULN-3387 downgrade guard, and its only caller.
    It was briefly shared with the concealment projection; that use was
    withdrawn with the provenance claim (owner ruling, 2026-09-04), and this
    answers nothing about a note's concealment verdict.

    RAW BYTES (M-7), not ``note.content_hash``. Both things this compares
    against — the chain's ``content_sha256`` and a disposition's
    ``actual_sha256`` — are hashes over the file's BYTES, while
    ``content_hash`` is over the DECODED text and text mode deletes every
    ``\r``. On a CRLF note the two conventions never agree, so a downgrade
    that WAS signed through the audited write path was refused anyway.

    IT READS NO FILE. ``note.raw_hash`` is the digest of the bytes this sync
    already read and parsed, so the guard decides about the same bytes it
    scanned. Re-opening the path here to authenticate bytes already in hand
    re-opens the substitution window (adversarial review round 5, 2026-09-04):
    an attacker who restores the signed file between the scan and this call
    makes the signed hash authorise the forged note.

    An empty ``raw_hash`` — a note not loaded from a file — answers False: it
    cannot be PROVEN audited, and the caller wants the fail-closed direction.
    """
    on_disk_sha = note.raw_hash
    if not on_disk_sha:
        return False
    if signed_hashes is not None and signed_hashes.get(rel) == on_disk_sha:
        return True  # these exact bytes were signed — audited change
    if dispositions:
        from ..auditing.drift import match_disposition

        if match_disposition(
            {"path": rel, "issue": "content_drift",
             "actual_sha256": on_disk_sha},
            dispositions,
        ):
            return True  # the owner triaged exactly these bytes
    return False


def _prior_tier_for_update(
    old_tier: str,
    note_id: str,
    prior_tiers: dict[str, str],
) -> str:
    from ..classification import normalize

    strictest = _strictest_tier((old_tier, prior_tiers.get(note_id)))
    return strictest if strictest is not None else normalize(old_tier)


def _refusal_record(
    path: str,
    old_tier: str,
    new_tier: str,
    vault: Path,
    *,
    reason: str = "unexplained-downgrade",
) -> dict[str, str]:
    from ..classification import normalize

    return {
        "path": _chain_key(path, vault),
        "from": normalize(old_tier),
        "to": new_tier or "(unlabelled)",
        "reason": reason,
    }


class _LiveRows:
    """Live rowid <-> (path, id, normalized tier) view kept in sync during upsert."""

    def __init__(self, index: IndexHost) -> None:
        from ..classification import normalize

        self._index = index
        self.rowid_to_id: dict[int, str] = {}
        self.rowid_to_path: dict[int, str] = {}
        self.rowid_to_tier: dict[int, str] = {}
        self.id_to_rowids: dict[str, set[int]] = {}
        self.path_to_rowid: dict[str, int] = {}
        self.path_to_id: dict[str, str] = {}
        max_rowid = 0
        for row in index.conn.execute(
            "SELECT rowid, id, path, classification FROM notes"
        ).fetchall():
            rid = int(row[0])
            nid = str(row[1] or "")
            path = str(row[2] or "")
            tier = normalize(row[3] or "")
            if rid > max_rowid:
                max_rowid = rid
            self.rowid_to_id[rid] = nid
            self.rowid_to_path[rid] = path
            self.rowid_to_tier[rid] = tier
            self.id_to_rowids.setdefault(nid, set()).add(rid)
            if path:
                self.path_to_rowid[path] = rid
                self.path_to_id[path] = nid
        self._next_rowid = max(max_rowid + 1, int(index._next_rowid("notes")))

    def alloc_rowid(self) -> int:
        rid = self._next_rowid
        self._next_rowid += 1
        return rid

    def drop_rowid(self, rid: int) -> None:
        if rid not in self.rowid_to_id:
            return
        self._index._delete_note(rid)
        old_id = self.rowid_to_id.pop(rid)
        old_path = self.rowid_to_path.pop(rid, "")
        self.rowid_to_tier.pop(rid, None)
        if old_path and self.path_to_rowid.get(old_path) == rid:
            del self.path_to_rowid[old_path]
        bucket = self.id_to_rowids.get(old_id)
        if bucket is not None:
            bucket.discard(rid)
            if not bucket:
                del self.id_to_rowids[old_id]

    def drop_path(self, path: str) -> int | None:
        rid = self.path_to_rowid.get(path)
        if rid is None:
            return None
        self.drop_rowid(rid)
        return rid

    def drop_id(self, note_id: str) -> None:
        for rid in list(self.id_to_rowids.get(note_id, ())):
            self.drop_rowid(rid)

    def record(self, rid: int, path: str, note_id: str, tier: str) -> None:
        from ..classification import normalize

        self.rowid_to_id[rid] = note_id
        self.rowid_to_path[rid] = path
        self.rowid_to_tier[rid] = normalize(tier)
        self.path_to_rowid[path] = rid
        self.id_to_rowids.setdefault(note_id, set()).add(rid)

    def has_floor(self, note_id: str, floor_tier: str) -> bool:
        from ..classification import rank

        floor_rank = rank(floor_tier)
        return any(
            rank(self.rowid_to_tier.get(rid, "")) >= floor_rank
            for rid in self.id_to_rowids.get(note_id, ())
        )


from .floors import (  # noqa: F401
    _FLOOR_TABLE_DDL,
    _strictest_tier,
    classification_floors_ledger_path,
    load_classification_floors,
    load_classification_floors_ledger,
    save_classification_floors,
    save_classification_floors_ledger,
)


def _seed_floors_from_notes(
    index: IndexHost,
    vault: Path,
    floor_by_id: dict[str, str],
    floor_by_path: dict[str, str],
) -> dict[str, str]:
    """Merge live ``notes`` rows into the floor maps and return ``path -> id``."""
    old_path_to_id: dict[str, str] = {}
    for row in index.conn.execute(
        "SELECT path, id, classification FROM notes"
    ).fetchall():
        raw_path = str(row[0] or "")
        nid = str(row[1] or "")
        tier = row[2] if row[2] is not None else ""
        if raw_path:
            if nid:
                old_path_to_id[raw_path] = nid
            rel = _chain_key(raw_path, vault)
            strictest_p = _strictest_tier((floor_by_path.get(rel), tier))
            if strictest_p is not None:
                floor_by_path[rel] = strictest_p
        if nid:
            strictest_id = _strictest_tier((floor_by_id.get(nid), tier))
            if strictest_id is not None:
                floor_by_id[nid] = strictest_id
    return old_path_to_id


def _admissible_max_rank(
    all_on_disk: dict[str, Note],
    refused_by_path: dict[str, dict[str, str]],
) -> dict[str, int]:
    from ..classification import rank

    out: dict[str, int] = {}
    for path, note in all_on_disk.items():
        if path in refused_by_path:
            continue
        r = rank(note.classification)
        if r > out.get(note.id, -1):
            out[note.id] = r
    return out


def _plan_reassignment_refusals(
    candidates: list[tuple[str, Note]],
    all_on_disk: dict[str, Note],
    refused_by_path: dict[str, dict[str, str]],
    *,
    floor_by_id: dict[str, str],
    floor_by_path: dict[str, str],
    old_path_to_id: dict[str, str],
    vault: Path,
    signed_hashes: dict[str, str] | None,
    dispositions: dict[str, dict] | None,
) -> None:
    """Fixed-point Phase 2: refuse unaudited in-place ID reassignments when no
    admissible note preserves the replaced ID at its classification floor."""
    from ..classification import rank

    if signed_hashes is None:
        return
    public_rank = rank("Public")
    while True:
        admissible_max = _admissible_max_rank(all_on_disk, refused_by_path)
        changed = False
        for path, note in candidates:
            if path in refused_by_path:
                continue
            old_id = old_path_to_id.get(path)
            if not old_id or old_id == note.id:
                continue
            rel = _chain_key(path, vault)
            old_floor = _strictest_tier((floor_by_path.get(rel), floor_by_id.get(old_id)))
            if old_floor is None or rank(old_floor) <= public_rank:
                continue
            if admissible_max.get(old_id, -1) >= rank(old_floor):
                continue
            if _bytes_are_audited(note, rel, signed_hashes=signed_hashes, dispositions=dispositions):
                continue
            rec = _refusal_record(
                path, old_floor, note.classification, vault,
                reason="unexplained-id-reassignment",
            )
            rec["_old_id"] = old_id
            refused_by_path[path] = rec
            changed = True
        if not changed:
            break


def plan_downgrade_guards(
    candidates: list[tuple[str, Note]],
    all_on_disk: dict[str, Note],
    *,
    floor_by_id: dict[str, str],
    floor_by_path: dict[str, str],
    old_path_to_id: dict[str, str],
    vault: Path,
    signed_hashes: dict[str, str] | None,
    dispositions: dict[str, dict] | None,
) -> dict[str, dict[str, str]]:
    """Unified two-phase downgrade and ID-reassignment planner shared by sync
    and rebuild. Phase 1 checks every candidate against the strictest persisted
    (path, id) floor; Phase 2 checks unaudited in-place ID reassignments using
    only Phase-1 admissible notes, iterated to a fixed point."""
    refused_by_path: dict[str, dict[str, str]] = {}
    for path, note in candidates:
        rel = _chain_key(path, vault)
        effective_floor = _strictest_tier((floor_by_path.get(rel), floor_by_id.get(note.id)))
        if effective_floor is not None and _refused_downgrade(
            path, note, effective_floor, vault=vault,
            signed_hashes=signed_hashes, dispositions=dispositions,
        ):
            refused_by_path[path] = _refusal_record(
                path, effective_floor, note.classification, vault,
            )
    _plan_reassignment_refusals(
        candidates, all_on_disk, refused_by_path,
        floor_by_id=floor_by_id, floor_by_path=floor_by_path,
        old_path_to_id=old_path_to_id, vault=vault,
        signed_hashes=signed_hashes, dispositions=dispositions,
    )
    return refused_by_path


def update_classification_floors(
    admissible_changed: list[tuple[str, Note]],
    admissible_unchanged: list[tuple[str, Note]],
    *,
    floor_by_id: dict[str, str],
    floor_by_path: dict[str, str],
    vault: Path,
    signed_hashes: dict[str, str] | None,
    dispositions: dict[str, dict] | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Advance floor records for admissible notes without dropping floors of
    refused or deleted notes; lower a floor only for audited/triaged bytes."""
    from ..classification import normalize

    next_by_id = dict(floor_by_id)
    next_by_path = dict(floor_by_path)
    admissible_id_max: dict[str, str] = {}
    for _path, note in (*admissible_changed, *admissible_unchanged):
        strictest = _strictest_tier((admissible_id_max.get(note.id), note.classification))
        if strictest is not None:
            admissible_id_max[note.id] = strictest
    for path, note in admissible_unchanged:
        rel = _chain_key(path, vault)
        norm = normalize(note.classification)
        next_by_path[rel] = _strictest_tier((next_by_path.get(rel), norm)) or norm
        next_by_id[note.id] = _strictest_tier((next_by_id.get(note.id), norm)) or norm
    for path, note in admissible_changed:
        rel = _chain_key(path, vault)
        norm = normalize(note.classification)
        if _bytes_are_audited(note, rel, signed_hashes=signed_hashes, dispositions=dispositions):
            next_by_path[rel] = norm
            next_by_id[note.id] = admissible_id_max.get(note.id, norm)
        else:
            next_by_path[rel] = _strictest_tier((next_by_path.get(rel), norm)) or norm
            next_by_id[note.id] = _strictest_tier((next_by_id.get(note.id), norm)) or norm
    return next_by_id, next_by_path


def _initial_prior_tiers(
    indexed_rows_by_id: dict[str, list[tuple[int, str, str]]] | None,
) -> dict[str, str]:
    prior_tiers: dict[str, str] = {}
    for note_id, rows in (indexed_rows_by_id or {}).items():
        strictest = _strictest_tier(tier for _rowid, _path, tier in rows)
        if strictest is not None:
            prior_tiers[note_id] = strictest
    return prior_tiers


def _upsert_notes(
    index: IndexHost,
    on_disk: dict[str, Note],
    local_indexed: dict[str, tuple[int, str, str]],
    *,
    json_mode: bool,
    vault: Path,
    indexed_rows_by_id: dict[str, list[tuple[int, str, str]]] | None = None,
    signed_hashes: dict[str, str] | None = None,
    dispositions: dict[str, dict] | None = None,
    floor_by_id: dict[str, str] | None = None,
    floor_by_path: dict[str, str] | None = None,
    old_path_to_id: dict[str, str] | None = None,
) -> tuple[int, int, int, list[dict]]:
    if floor_by_id is None or floor_by_path is None:
        loaded_id, loaded_path = load_classification_floors(index.conn)
        floor_by_id = dict(loaded_id) if floor_by_id is None else dict(floor_by_id)
        floor_by_path = dict(loaded_path) if floor_by_path is None else dict(floor_by_path)
    else:
        floor_by_id = dict(floor_by_id)
        floor_by_path = dict(floor_by_path)
    seeded_path_to_id = _seed_floors_from_notes(index, vault, floor_by_id, floor_by_path)
    if old_path_to_id is None:
        old_path_to_id = seeded_path_to_id
    for nid, tier in _initial_prior_tiers(indexed_rows_by_id).items():
        strictest = _strictest_tier((floor_by_id.get(nid), tier))
        if strictest is not None:
            floor_by_id[nid] = strictest

    candidates = [
        (path, note) for path, note in on_disk.items()
        if path not in local_indexed or local_indexed[path][1] != note.content_hash
    ]
    refused_by_path = plan_downgrade_guards(
        candidates, on_disk,
        floor_by_id=floor_by_id, floor_by_path=floor_by_path,
        old_path_to_id=old_path_to_id, vault=vault,
        signed_hashes=signed_hashes, dispositions=dispositions,
    )

    live = _LiveRows(index)
    reporter = ProgressReporter("sync", len(on_disk), json_mode=json_mode)
    chunk_rowid = index._next_rowid("chunks")
    added = updated = unchanged = 0
    refused: list[dict] = []
    admissible_changed: list[tuple[str, Note]] = []
    admissible_unchanged: list[tuple[str, Note]] = []

    for number, (path, note) in enumerate(on_disk.items(), start=1):
        rec = refused_by_path.get(path)
        if rec is not None:
            refused.append({k: v for k, v in rec.items() if not k.startswith("_")})
            reporter.update(number)
            continue
        if path not in local_indexed:
            live.drop_id(note.id)
            note_rowid = live.alloc_rowid()
            chunk_rowid = index._insert_note(note, note_rowid, chunk_rowid)
            live.record(note_rowid, path, note.id, note.classification)
            admissible_changed.append((path, note))
            added += 1
        elif local_indexed[path][1] != note.content_hash:
            freed = live.drop_path(path)
            live.drop_id(note.id)
            note_rowid = freed if freed is not None else live.alloc_rowid()
            chunk_rowid = index._insert_note(note, note_rowid, chunk_rowid)
            live.record(note_rowid, path, note.id, note.classification)
            admissible_changed.append((path, note))
            updated += 1
        else:
            admissible_unchanged.append((path, note))
            unchanged += 1
        reporter.update(number)

    next_by_id, next_by_path = update_classification_floors(
        admissible_changed, admissible_unchanged,
        floor_by_id=floor_by_id, floor_by_path=floor_by_path,
        vault=vault, signed_hashes=signed_hashes, dispositions=dispositions,
    )
    _apply_durable_conflict_floors(
        index, on_disk, vault=vault, next_by_id=next_by_id, next_by_path=next_by_path,
    )
    save_classification_floors(index.conn, next_by_id, next_by_path)
    return added, updated, unchanged, refused


def _apply_durable_conflict_floors(
    index: IndexHost,
    on_disk: dict[str, Note],
    *,
    vault: Path,
    next_by_id: dict[str, str],
    next_by_path: dict[str, str],
) -> None:
    """Enforce host-controlled durable tier conflicts on indexed rows and floors.

    Historical originals are never rewritten on disk, so their signed bytes
    pass ``_bytes_are_audited``; durable conflicts must therefore override both
    the indexed row's ``classification`` and the persisted floor maps.
    """
    from ..classification import rank
    from ..runtime.tier_conflicts import effective_conflict_floors

    c_id, c_path = effective_conflict_floors(vault)
    if not c_id and not c_path:
        return
    for nid, tier in c_id.items():
        next_by_id[nid] = _strictest_tier((next_by_id.get(nid), tier)) or tier
    for rel, tier in c_path.items():
        next_by_path[rel] = _strictest_tier((next_by_path.get(rel), tier)) or tier
    for path, note in on_disk.items():
        rel = _chain_key(path, vault)
        ctier = _strictest_tier((c_id.get(note.id), c_path.get(rel)))
        if ctier is None:
            continue
        row = index.conn.execute(
            "SELECT rowid, classification FROM notes WHERE path = ?", (path,)
        ).fetchone()
        if row and rank(row[1]) < rank(ctier):
            index.conn.execute(
                "UPDATE notes SET classification = ?, content_hash = '' WHERE rowid = ?",
                (ctier, row[0]),
            )


def _project_concealment(
    index: IndexHost,
    on_disk: dict[str, Note],
) -> int:
    """Fill the M-3b verdict on rows the ALTER TABLE migration left NULL.

    ``_concealment_sql`` migrates a pre-column index with
    ``ALTER TABLE ... ADD COLUMN``, and SQLite gives every existing row NULL.
    Nothing else would ever fill them: ``_upsert_notes`` skips a note whose
    ``content_hash`` is unchanged, which is every already-indexed note, so only
    a full ``brain rebuild`` projected the value — and nothing triggered or
    reported that (adversarial review B3, 2026-09-04).

    The verdict is derived PURELY from frontmatter, so this is a metadata-only
    UPDATE: no re-chunk, no re-embed, no vector write. It is bounded by the
    number of NULL rows, is self-clearing (``_write_planned`` never writes
    NULL), and therefore runs once, on the first ``sync`` after a migration.

    A NULL row whose path is no longer on disk gets ``unknown`` — the honest
    answer for a note this sync cannot read.

    THE INDEXED BODY IS NOT ALWAYS THE FILE ON DISK. ``_upsert_notes`` above
    REFUSES an unexplained classification downgrade and keeps the OLD indexed
    row; the file on disk is the rejected replacement. Deriving the verdict
    from ``note.meta`` there would stamp the retained body with a verdict read
    off bytes this same sync just refused — a rejected note claiming
    ``hidden: 0`` would make the retained one read ``clean``, the vocabulary's
    ONE positive assurance, granted to a record that did not earn it
    (adversarial review C1, 2026-09-04). So the row is filled only when the
    indexed ``content_hash`` still equals the on-disk note's; anything else is
    ``unknown``.
    """
    if index._concealment_sql() != index.CONCEALMENT_COL:
        return 0  # pre-column index that could not be migrated; nothing to fill
    from ..security.injection_fold import retrieval_verdict

    rows = index.conn.execute(
        "SELECT rowid, path, content_hash FROM notes WHERE concealment IS NULL"
    ).fetchall()
    for rowid, path, indexed_hash in rows:
        note = on_disk.get(path)
        if note is None or note.content_hash != indexed_hash:
            verdict = "unknown"  # not the body that is indexed — see the docstring
        else:
            verdict = retrieval_verdict(note.meta or {})
        index.conn.execute(
            "UPDATE notes SET concealment = ? WHERE rowid = ?", (verdict, rowid)
        )
    return len(rows)


def _commit_vault_fingerprint(index: IndexHost, vault: Path) -> None:
    fingerprint = index._vault_fingerprint_projection(
        (str(path), str(content_hash or ""))
        for path, content_hash in index.conn.execute(
            "SELECT path, content_hash FROM notes"
        ).fetchall()
    )
    index._set_meta("vault_fingerprint", fingerprint)
    # SF-02: the root THIS INDEX was built from, so `_vault_path` can strip it
    # lexically at read time instead of resolving against the READER's own
    # environment — wrong on the Cowork VM, whose vault root is a mount path
    # that differs from the host's.
    # Unresolved on purpose: scan_vault stores note paths in the form the vault
    # was passed, so a resolved root never prefixes them through a symlink.
    index._set_meta("vault_root", Path(vault).as_posix())


def _do_sync(
    index: IndexHost,
    on_disk: dict[str, Note],
    indexed: dict[str, tuple[int, str, str]],
    *,
    json_mode: bool,
    vault: Path,
    signed_hashes: dict[str, str] | None = None,
    dispositions: dict[str, dict] | None = None,
) -> tuple[dict[str, int], list[dict]]:
    """Run every mutation stage inside one CC-01 transaction."""
    from ..runtime.tier_conflicts import recover_conflict_journal

    recover_conflict_journal(vault, index=index)
    index.conn.execute("BEGIN IMMEDIATE")
    local_indexed = dict(indexed)
    counts = SyncCounts()
    floor_by_id, floor_by_path = load_classification_floors(index.conn)
    counts.rebased = _rebase_moved_notes(
        index, on_disk, local_indexed, floor_by_path=floor_by_path, vault=vault,
    )
    old_path_to_id = _seed_floors_from_notes(index, vault, floor_by_id, floor_by_path)
    indexed_rows_by_id = _indexed_rows_by_id(index)
    protected = _protected_stale_paths(
        on_disk, local_indexed, indexed_rows_by_id,
        vault=vault, signed_hashes=signed_hashes, dispositions=dispositions,
    )
    counts.deleted = _delete_stale_notes(
        index, on_disk, local_indexed, protected_paths=protected,
    )
    counts.added, counts.updated, counts.unchanged, refused = _upsert_notes(
        index, on_disk, local_indexed, json_mode=json_mode, vault=vault,
        indexed_rows_by_id=indexed_rows_by_id,
        signed_hashes=signed_hashes, dispositions=dispositions,
        floor_by_id=floor_by_id, floor_by_path=floor_by_path,
        old_path_to_id=old_path_to_id,
    )
    _project_concealment(index, on_disk)
    _commit_vault_fingerprint(index, vault)
    index.conn.commit()
    save_classification_floors_ledger(
        index.db_path, *load_classification_floors(index.conn)
    )
    return counts.as_dict(), refused


def sync_index(
    index: IndexHost,
    vault: Path,
    *,
    json_mode: bool,
    retry: Callable[..., Any],
    signed_hashes: dict[str, str] | None = None,
    dispositions: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """Execute schema checks then one incremental reconciliation."""
    _clear_search_caches(index)
    fallback = _fallback_rebuild(
        index, vault, json_mode,
        signed_hashes=signed_hashes, dispositions=dispositions,
    )
    if fallback is not None:
        return fallback
    on_disk, indexed, scan_stats = _scan_sync_inputs(index, vault)

    def reconcile() -> tuple[dict[str, int], list[dict]]:
        return _do_sync(
            index, on_disk, indexed, json_mode=json_mode, vault=vault,
            signed_hashes=signed_hashes, dispositions=dispositions,
        )

    counts, refused = retry(reconcile, conn=index.conn)
    total_chunks = int(index.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
    return {
        "mode": "incremental",
        **counts,
        "indexed": counts["added"] + counts["updated"] + counts["unchanged"],
        "excluded_machine_output": scan_stats.get("excluded_machine_output", 0),
        "excluded_unsafe_note": scan_stats.get("excluded_unsafe_note", 0),
        "chunks": total_chunks,
        "backend": index.backend.name,
        "embed_model": index.embedder.model_id,
        "embed_dim": index.embedder.dim,
        "vault_fingerprint": index.get_meta("vault_fingerprint"),
        "languages": index._refresh_language_census(),
        "db": str(index.db_path),
        # VULN-3387: out-of-band classification downgrades the audit chain
        # (and no disposition) does not explain — refused, index unchanged.
        "refused_downgrades": refused,
    }
