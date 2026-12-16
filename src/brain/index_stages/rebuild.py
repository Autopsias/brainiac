"""Build a complete derived index."""

from __future__ import annotations

import json
import os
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
    resume_from_batch: int
    start_chunk_rowid: int
    notes_per_batch: int
    batch_starts: list[int]
    vault_root: str
    kept: list[dict]  # VULN-3387: notes indexed with their OLD label (see _kept_label)


def old_labels(index: Any) -> dict[str, str]:
    """path -> label of the index this rebuild replaces, as the read filter
    ranks it (an unknown or missing label is MNPI).

    ``{}`` when there is no old index, or it is damaged (not a database, no
    notes table): the rebuild is then the recovery path and runs as before.
    Any other read error is retried, then FAILS the rebuild before the old
    index is replaced, so a lowered label is never taken for lack of a read."""
    import sqlite3
    import time

    from ..classification import normalize

    if index.db_path != Path(":memory:") and not Path(index.db_path).is_file():
        return {}
    error: Exception | None = None
    for attempt in range(3):
        if attempt:
            time.sleep(0.2 * attempt)
        try:
            rows = index.conn.execute("SELECT path, classification FROM notes").fetchall()
            return {str(path): normalize(tier) for path, tier in rows}
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return {}  # damaged or empty old index: nothing to defend
            error = exc
        except sqlite3.DatabaseError:
            return {}  # not a database / malformed: the rebuild is its repair
        except Exception as exc:  # noqa: BLE001 — retried, then raised below
            error = exc
    raise RuntimeError(
        f"could not read the labels of the current index {index.db_path} "
        f"({type(error).__name__}: {error}); nothing was replaced. Stop other "
        "brain processes using the index and run `brain rebuild` again. If the "
        "index file is damaged, move it aside and rebuild."
    )


def _kept_label(
    note: Any, old: str | None, vault: Path,
    signed_hashes: dict[str, str] | None, dispositions: dict[str, dict] | None,
) -> dict | None:
    """VULN-3387 on a rebuild: the same rule as sync's ``_refused_downgrade``,
    but the note is indexed (new body, OLD label) instead of left as it was.
    Ranked with the read filter's ``rank`` so a padded " Public" counts as
    Public."""
    from ..classification import rank
    from .sync import _bytes_are_audited, _chain_key

    if old is None or rank(note.classification) >= rank(old):  # old is already normalized
        return None
    rel = _chain_key(note.path.as_posix(), vault)
    if _bytes_are_audited(note, rel, signed_hashes=signed_hashes, dispositions=dispositions):
        return None
    return {"path": rel, "from": old, "to": note.classification,
            "reason": "unexplained-downgrade", "_db_path": note.path.as_posix()}


def _plan_rebuild(
    index: Any, vault: Path, resume: Any | None, guard: dict[str, Any],
) -> RebuildPlan:
    if resume is None:
        index._create_schema()
    index._seen_ids = set()
    scan_stats: dict[str, int] = {}
    labels = guard.get("old_labels") or {}
    notes = []
    kept = []
    for number, note in enumerate(scan_vault(vault, stats=scan_stats), start=1):
        notes.append(index._plan_note(note, number))
        record = labels and _kept_label(
            note, labels.get(note.path.as_posix()), vault,
            guard.get("signed_hashes"), guard.get("dispositions"))
        if record:
            kept.append(record)
    fingerprint = index._vault_fingerprint(notes)
    resume_from_batch = 0
    start_chunk_rowid = 1
    if resume is not None:
        if resume.vault_fingerprint != fingerprint:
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
        resume_from_batch=resume_from_batch,
        start_chunk_rowid=start_chunk_rowid,
        notes_per_batch=notes_per_batch,
        batch_starts=list(range(0, len(notes), notes_per_batch)),
        vault_root=Path(vault).as_posix(),  # unresolved: scan_vault stores paths as passed
        kept=kept,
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
    index._set_meta("vault_root", plan.vault_root)
    index._set_meta("index_format_version", str(format_version))
    index._set_meta("finished", "true")
    index.conn.commit()


def _write_kept_labels(index: Any, plan: RebuildPlan, retry: Callable[..., Any]) -> None:
    """Put the old labels on the rows just written. Runs after EVERY batch
    loop, resumed ones included: rows committed by an earlier attempt are
    fixed too, and the swap to live only happens after this returns.

    The stored ``content_hash`` is blanked so the next sync sees the note as
    changed and runs its own downgrade guard on it: approved bytes (signed or
    triaged) are then taken, unapproved ones stay refused and reported."""
    if not plan.kept:
        return

    def write() -> None:
        index.conn.execute("BEGIN IMMEDIATE")
        index.conn.executemany(
            "UPDATE notes SET classification=?, content_hash='' WHERE path=?",
            [(record["from"], record["_db_path"]) for record in plan.kept],
        )
        index.conn.commit()

    retry(write, conn=index.conn)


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
    _write_kept_labels(index, plan, retry)
    index._seen_ids = None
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
            {k: v for k, v in record.items() if k != "_db_path"} for record in plan.kept
        ],
    }
