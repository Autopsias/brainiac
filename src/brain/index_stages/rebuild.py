"""Build a complete derived index."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..notes import scan_vault
from ..runtime.progress import ProgressReporter


@dataclass
class RebuildPlan:
    """Describe one resumable rebuild execution."""

    notes: list[Any]
    scan_stats: dict[str, int]
    fingerprint: str
    order: str
    resume_from_batch: int
    start_chunk_rowid: int
    notes_per_batch: int
    batch_starts: list[int]
    vault_root: str
    kept: list[dict]  # VULN-3387: notes indexed with their OLD label (see _kept_label)
    floors: tuple[dict[str, str], dict[str, str]] = (
        {},
        {},
    )


class _OldLabels(dict[str, str]):
    """Path -> normalized tier, carrying id -> highest normalized tier,
    path -> old_id, and persisted floor ledger maps so renames, copies,
    ID reassignments, and deletions follow the same downgrade rule as sync."""

    def __init__(
        self,
        by_path: dict[str, str] | None = None,
        by_id: dict[str, str] | None = None,
        *,
        path_to_id: dict[str, str] | None = None,
        floor_by_path: dict[str, str] | None = None,
        floor_by_id: dict[str, str] | None = None,
    ) -> None:
        super().__init__(by_path or {})
        self.by_id: dict[str, str] = by_id or {}
        self.path_to_id: dict[str, str] = path_to_id or {}
        self.floor_by_path: dict[str, str] = floor_by_path or {}
        self.floor_by_id: dict[str, str] = floor_by_id or {}

    def __bool__(self) -> bool:
        return bool(
            super().__len__()
            or self.by_id
            or self.path_to_id
            or self.floor_by_path
            or self.floor_by_id
        )


def _strictest_tier(first: str | None, second: str | None) -> str | None:
    from ..classification import rank

    if first is None:
        return second
    if second is None:
        return first
    return first if rank(first) >= rank(second) else second


def _strictest_by_key(rows: list[tuple[Any, Any]]) -> dict[str, str]:
    from ..classification import normalize, rank

    out: dict[str, str] = {}
    for key, tier in rows:
        if not key:
            continue
        norm = normalize(tier)
        k = str(key)
        prev = out.get(k)
        if prev is None or rank(norm) > rank(prev):
            out[k] = norm
    return out


def _merge_strictest(dst: dict[str, str], src: dict[str, str]) -> None:
    for key, tier in src.items():
        merged = _strictest_tier(dst.get(key), tier)
        if merged is not None:
            dst[key] = merged


def old_labels(index: Any) -> dict[str, str]:
    """path -> label of the index this rebuild replaces, as the read filter
    ranks it (an unknown or missing label is MNPI).

    ``{}`` when there is no old index, or it is damaged (not a database, no
    notes table): the rebuild is then the recovery path and runs as before.
    Any other read error is retried, then FAILS the rebuild before the old
    index is replaced, so a lowered label is never taken for lack of a read."""
    import sqlite3
    import time

    from .sync import load_classification_floors, load_classification_floors_ledger

    def _ledger_only() -> dict[str, str]:
        l_id, l_path = load_classification_floors_ledger(index.db_path)
        if not l_id and not l_path:
            return {}
        return _OldLabels({}, l_id, path_to_id={}, floor_by_path=l_path, floor_by_id=l_id)

    if index.db_path != Path(":memory:") and not Path(index.db_path).is_file():
        return _ledger_only()
    error: Exception | None = None
    for attempt in range(3):
        if attempt:
            time.sleep(0.2 * attempt)
        try:
            by_path = _strictest_by_key(
                index.conn.execute("SELECT path, classification FROM notes").fetchall()
            )
            by_id = _strictest_by_key(
                index.conn.execute("SELECT id, classification FROM notes").fetchall()
            )
            path_to_id = {
                str(p): str(nid)
                for p, nid in index.conn.execute("SELECT path, id FROM notes").fetchall()
                if p and nid
            }
            floor_by_id, floor_by_path = load_classification_floors(index.conn)
            ledger_id, ledger_path = load_classification_floors_ledger(index.db_path)
            _merge_strictest(floor_by_id, ledger_id)
            _merge_strictest(floor_by_path, ledger_path)
            merged_by_id = dict(by_id)
            _merge_strictest(merged_by_id, floor_by_id)
            return _OldLabels(
                by_path,
                merged_by_id,
                path_to_id=path_to_id,
                floor_by_path=floor_by_path,
                floor_by_id=merged_by_id,
            )
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return _ledger_only()  # damaged or empty old index: still defend host ledger
            error = exc
        except sqlite3.DatabaseError:
            return _ledger_only()  # not a database / malformed: still defend host ledger
        except Exception as exc:  # noqa: BLE001 — retried, then raised below
            error = exc
    raise RuntimeError(
        f"could not read the labels of the current index {index.db_path} "
        f"({type(error).__name__}: {error}); nothing was replaced. Stop other "
        "brain processes using the index and run `brain rebuild` again. If the "
        "index file is damaged, move it aside and rebuild."
    )


def _rebuild_floor_inputs(
    labels: Any, vault: Path,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    from .sync import _chain_key

    floor_by_id = dict(getattr(labels, "floor_by_id", None) or getattr(labels, "by_id", None) or {})
    floor_by_path = dict(getattr(labels, "floor_by_path", None) or {})
    if isinstance(labels, dict):
        for raw_path, tier in labels.items():
            rel = _chain_key(str(raw_path), vault)
            merged = _strictest_tier(floor_by_path.get(rel), tier)
            if merged is not None:
                floor_by_path[rel] = merged
    old_path_to_id = dict(getattr(labels, "path_to_id", None) or {})
    return floor_by_id, floor_by_path, old_path_to_id


def _signed_first(scanned: list[Any], vault: Path, guard: dict[str, Any]) -> list[Any]:
    """Of the files with one id, the first gets it: a signed file, then the one that had it."""
    from .sync import _bytes_are_audited, _chain_key

    count = Counter(note.id for note in scanned)
    had = {_chain_key(str(path), vault): note_id
           for path, note_id in (getattr(guard.get("old_labels"), "path_to_id", None) or {}).items()}

    def order(note: Any) -> tuple[bool, bool]:
        if count[note.id] < 2:
            return False, False
        rel = _chain_key(note.path.as_posix(), vault)
        audited = _bytes_are_audited(
            note, rel, signed_hashes=guard.get("signed_hashes"), dispositions=guard.get("dispositions"))
        return not audited, had.get(rel) != note.id

    return sorted(scanned, key=order)


def _plan_rebuild(
    index: Any, vault: Path, resume: Any | None, guard: dict[str, Any],
) -> RebuildPlan:
    from ..classification import normalize, rank
    from ..runtime.tier_conflicts import effective_conflict_floors, recover_conflict_journal
    from .sync import _chain_key, plan_downgrade_guards, update_classification_floors

    recover_conflict_journal(vault)
    if resume is None:
        index._create_schema()
    index._seen_ids = set()
    scan_stats: dict[str, int] = {}
    scanned = _signed_first(list(scan_vault(vault, stats=scan_stats)), vault, guard)
    notes = [index._plan_note(note, number) for number, note in enumerate(scanned, start=1)]
    on_disk = {note.path.as_posix(): note for note in scanned}

    raw_labels = guard.get("old_labels")
    floor_by_id, floor_by_path, old_path_to_id = _rebuild_floor_inputs(
        raw_labels if raw_labels is not None else {}, vault,
    )
    conflict_by_id, conflict_by_path = effective_conflict_floors(vault)
    _merge_strictest(floor_by_id, conflict_by_id)
    _merge_strictest(floor_by_path, conflict_by_path)
    refused_by_path = plan_downgrade_guards(
        list(on_disk.items()), on_disk,
        floor_by_id=floor_by_id, floor_by_path=floor_by_path,
        old_path_to_id=old_path_to_id, vault=vault,
        signed_hashes=guard.get("signed_hashes"),
        dispositions=guard.get("dispositions"),
    )
    kept = [
        dict(
            refused_by_path[path],
            _db_path=path,
            _rel_path=_chain_key(path, vault),
            _note_id=on_disk[path].id,
            _kept_tier=_strictest_tier(
                _strictest_tier(
                    refused_by_path[path]["from"],
                    normalize(on_disk[path].classification),
                ),
                _strictest_tier(
                    conflict_by_id.get(on_disk[path].id),
                    conflict_by_path.get(_chain_key(path, vault)),
                ),
            ) or refused_by_path[path]["from"],
        )
        for path in on_disk
        if path in refused_by_path
    ]
    for path, note in on_disk.items():
        if path in refused_by_path:
            continue
        rel = _chain_key(path, vault)
        ctier = _strictest_tier(conflict_by_id.get(note.id), conflict_by_path.get(rel))
        if ctier is not None and rank(ctier) > rank(normalize(note.classification)):
            kept.append({
                "path": rel,
                "from": ctier,
                "to": normalize(note.classification),
                "reason": "tier-conflict-floor",
                "_db_path": path,
                "_rel_path": rel,
                "_note_id": note.id,
                "_kept_tier": ctier,
            })
    admissible = [(path, note) for path, note in on_disk.items() if path not in refused_by_path]
    next_id, next_path = update_classification_floors(
        admissible, [],
        floor_by_id=floor_by_id, floor_by_path=floor_by_path,
        vault=vault,
        signed_hashes=guard.get("signed_hashes"),
        dispositions=guard.get("dispositions"),
    )
    _merge_strictest(next_id, conflict_by_id)
    _merge_strictest(next_path, conflict_by_path)
    next_floors = (next_id, next_path)
    fingerprint = index._vault_fingerprint(notes)
    # The fingerprint sorts its paths, and a signature can change the order (`_signed_first`).
    order = hashlib.sha256("\0".join(plan.row["path"] for plan in notes).encode()).hexdigest()
    resume_from_batch = 0
    start_chunk_rowid = 1
    if resume is not None:
        if resume.vault_fingerprint != fingerprint or index.get_meta("rebuild_order") != order:
            index._create_schema()
            index._seen_ids = set()
        else:
            resume_from_batch = resume.committed_batches
            start_chunk_rowid = resume.start_chunk_rowid
    if resume is not None and resume_from_batch > 0:
        notes_per_batch = resume.notes_per_batch
    else:
        notes_per_batch = max(
            1, int(os.environ.get("BRAIN_REBUILD_NOTES_PER_BATCH", "200"))
        )
    return RebuildPlan(
        notes=notes,
        scan_stats=scan_stats,
        fingerprint=fingerprint,
        order=order,
        resume_from_batch=resume_from_batch,
        start_chunk_rowid=start_chunk_rowid,
        notes_per_batch=notes_per_batch,
        batch_starts=list(range(0, len(notes), notes_per_batch)),
        vault_root=Path(vault).as_posix(),  # unresolved: scan_vault stores paths as passed
        kept=kept,
        floors=next_floors,
    )


def _write_manifest(index: Any, schema_version: int, format_version: int) -> None:
    if index.db_path == Path(":memory:"):
        return
    manifest_path = index.db_path.with_name(index.db_path.name + ".manifest.json")
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": str(schema_version),
                "index_format_version": str(format_version),
                "vector_backend": index.backend.name,
                "embed_model": index.embedder.model_id,
                "embed_dim": str(index.embedder.dim),
            }
        ),
        encoding="utf-8",
    )


def _commit_rebuild_batch(
    index: Any,
    batch: list[Any],
    vectors: list[list[float]],
    start_rowid: int,
    batch_number: int,
    is_last_batch: bool,
    plan: RebuildPlan,
    format_version: int,
) -> int:
    conn = index.conn
    conn.execute("BEGIN IMMEDIATE")
    chunk_rowid = start_rowid
    vector_offset = 0
    for note_plan in batch:
        chunk_count = len(note_plan.inputs)
        chunk_rowid = index._write_planned(
            note_plan,
            vectors[vector_offset : vector_offset + chunk_count],
            chunk_rowid,
        )
        vector_offset += chunk_count
    index._set_meta("committed_batches", str(batch_number + 1))
    index._set_meta("vault_fingerprint", plan.fingerprint)
    index._set_meta("rebuild_order", plan.order)
    index._set_meta("vault_root", plan.vault_root)
    index._set_meta("index_format_version", str(format_version))
    index._set_meta("notes_per_batch", str(plan.notes_per_batch))
    index._set_meta("finished", "true" if is_last_batch else "false")
    conn.commit()
    return chunk_rowid


def _run_rebuild_batches(
    index: Any,
    plan: RebuildPlan,
    reporter: ProgressReporter,
    format_version: int,
    retry: Callable[..., Any],
) -> int:
    chunk_rowid = plan.start_chunk_rowid
    for batch_number, batch_start in enumerate(plan.batch_starts):
        if batch_number < plan.resume_from_batch:
            continue
        batch = plan.notes[batch_start : batch_start + plan.notes_per_batch]
        inputs = [text for note_plan in batch for text in note_plan.inputs]
        vectors = index.embedder.embed_batch(inputs, is_query=False) if inputs else []
        is_last = batch_number == len(plan.batch_starts) - 1

        def commit() -> int:
            return _commit_rebuild_batch(
                index,
                batch,
                vectors,
                chunk_rowid,
                batch_number,
                is_last,
                plan,
                format_version,
            )

        chunk_rowid = retry(commit, conn=index.conn)
        reporter.update(chunk_rowid - 1)
    return chunk_rowid


def _commit_empty_rebuild(index: Any, plan: RebuildPlan, format_version: int) -> None:
    if plan.batch_starts:
        return
    index.conn.execute("BEGIN IMMEDIATE")
    index._set_meta("committed_batches", "0")
    index._set_meta("vault_fingerprint", plan.fingerprint)
    index._set_meta("rebuild_order", plan.order)
    index._set_meta("vault_root", plan.vault_root)
    index._set_meta("index_format_version", str(format_version))
    index._set_meta("finished", "true")
    index.conn.commit()


def _restore_kept_id(conn: Any, db_path: str, old_id: str) -> bool:
    """Restore ``old_id`` on both ``notes`` and ``notes_fts`` if unoccupied."""
    taken = conn.execute(
        "SELECT 1 FROM notes WHERE id=? AND path!=?", (old_id, db_path),
    ).fetchone()
    if taken is not None:
        return False
    row_info = conn.execute(
        "SELECT rowid, title, body FROM notes WHERE path=?", (db_path,),
    ).fetchone()
    conn.execute("UPDATE notes SET id=? WHERE path=?", (old_id, db_path))
    if row_info is not None:
        conn.execute("DELETE FROM notes_fts WHERE rowid=?", (row_info[0],))
        conn.execute(
            "INSERT INTO notes_fts(rowid, id, title, body) VALUES (?,?,?,?)",
            (row_info[0], old_id, row_info[1], row_info[2]),
        )
    return True


def _write_kept_labels(
    index: Any, plan: RebuildPlan, retry: Callable[..., Any], *, live_db_path: Path | None = None,
) -> None:
    """Put the strictest labels (and old IDs on refused ID reassignments) on the
    rows just written, and persist the classification floor ledger. Runs after
    EVERY batch loop, resumed ones included, before swapping the staging DB to
    live.

    The stored ``content_hash`` is blanked on kept rows so the next sync sees
    them as changed and runs its own downgrade guard."""
    from .sync import save_classification_floors

    floor_by_id = dict(plan.floors[0])
    floor_by_path = dict(plan.floors[1])
    if not plan.kept and not floor_by_id and not floor_by_path:
        return

    def write() -> None:
        index.conn.execute("BEGIN IMMEDIATE")
        for record in plan.kept:
            db_path = record["_db_path"]
            kept_tier = record.get("_kept_tier") or record["from"]
            index.conn.execute(
                "UPDATE notes SET classification=?, content_hash='' WHERE path=?",
                (kept_tier, db_path),
            )
            rel_path = record.get("_rel_path") or record.get("path") or ""
            if rel_path:
                floor_by_path[rel_path] = (
                    _strictest_tier(floor_by_path.get(rel_path), kept_tier) or kept_tier
                )
            old_id = record.get("_old_id")
            effective_id = record.get("_note_id") or ""
            if old_id:
                if _restore_kept_id(index.conn, db_path, old_id):
                    effective_id = old_id
                floor_by_id[old_id] = (
                    _strictest_tier(floor_by_id.get(old_id), kept_tier) or kept_tier
                )
            if effective_id:
                floor_by_id[effective_id] = (
                    _strictest_tier(floor_by_id.get(effective_id), kept_tier) or kept_tier
                )
        save_classification_floors(index.conn, floor_by_id, floor_by_path)
        index.conn.commit()

    retry(write, conn=index.conn)
    from .sync import save_classification_floors_ledger

    live_db = live_db_path if live_db_path is not None else index.db_path
    save_classification_floors_ledger(live_db, floor_by_id, floor_by_path)


def _refused_file(
    conn: Any, record: dict, floor: Callable[[str, str | None], str | None],
) -> dict[str, Any]:
    """One kept record as the report names it, with the id that is stored now."""
    from .floors import _strictest_tier as strictest

    row = conn.execute("SELECT id FROM notes WHERE path=?", (record["_db_path"],)).fetchone()
    return {
        "path": record["path"], "reason": record["reason"],
        "stored_id": row[0] if row else None,
        "classification": strictest([
            record["from"], record["to"], record.get("_kept_tier"),
            floor(record.get("_note_id") or "", record["_db_path"])]),
    }


def rebuild_index(
    index: Any,
    vault: Path,
    *,
    resume: Any | None,
    json_mode: bool,
    schema_version: int,
    format_version: int,
    retry: Callable[..., Any],
    old_labels: dict[str, str] | None = None,
    signed_hashes: dict[str, str] | None = None,
    dispositions: dict[str, dict] | None = None,
    live_db_path: Path | None = None,
) -> dict[str, Any]:
    """Execute the resumable three-pass rebuild."""
    plan = _plan_rebuild(index, vault, resume, {
        "old_labels": old_labels, "signed_hashes": signed_hashes,
        "dispositions": dispositions,
    })
    _write_manifest(index, schema_version, format_version)
    total_chunks = sum(len(note_plan.inputs) for note_plan in plan.notes)
    reporter = ProgressReporter("rebuild", total_chunks, json_mode=json_mode)
    reporter.update(plan.start_chunk_rowid - 1)
    chunk_rowid = _run_rebuild_batches(index, plan, reporter, format_version, retry)
    _commit_empty_rebuild(index, plan, format_version)
    _write_kept_labels(index, plan, retry, live_db_path=live_db_path)
    index._seen_ids = None
    from .shared_ids import conflict_level

    floor = conflict_level(vault)
    refused_files = [_refused_file(index.conn, record, floor) for record in plan.kept]
    return {
        "indexed": len(plan.notes),
        "excluded_machine_output": plan.scan_stats.get("excluded_machine_output", 0),
        "excluded_unsafe_note": plan.scan_stats.get("excluded_unsafe_note", 0),
        "chunks": chunk_rowid - 1,
        "backend": index.backend.name,
        "embed_model": index.embedder.model_id,
        "embed_dim": index.embedder.dim,
        "vault_fingerprint": index.get_meta("vault_fingerprint"),
        "db": str(index.db_path),
        # VULN-3387: same records as sync's; the note IS indexed, with its old label.
        "refused_downgrades": [
            {k: v for k, v in record.items() if not k.startswith("_")}
            for record in plan.kept
        ],
        "refused_files": refused_files,
    }
