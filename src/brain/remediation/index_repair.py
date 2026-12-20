"""CARE-01 — Safe automatic repair for I3/I4 corrupt index files only.

Only file-level SQLite corruption (I3 non-database bytes, I4 malformed or
truncated database pages) is eligible. Logical/schema damage (F1, V1) is never
repaired here. Acquires ``vault_writer_lock``, verifies disk space, audit chain,
drift, prior trusted floors, content, and recall on a staged replacement, writes
a durable activation journal, preserves the original DB and sidecars, and
reconciles interrupted activations on any subsequent host access.
"""
from __future__ import annotations

import datetime as _dt
import errno
import os
import secrets
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from .. import config
from ..atomic_temp import _fsync_dir
from ..classification import TIERS, normalize, rank
from ..index_stages.activation import (
    activation_journal_path,
    activation_lock,
    discard_stage_files,
    file_sha256,
    fsync_file as _fsync_file,
    reconcile_interrupted_activation,
    reconcile_interrupted_activation_locked,
    write_activation_journal as _write_activation_journal,
)
from ..index_stages.rebuild import _OldLabels, _merge_strictest, _strictest_by_key
from ..index_stages.sync import (
    _chain_key,
    load_classification_floors,
    load_classification_floors_ledger,
    save_classification_floors_ledger,
)
from ..lock import vault_writer_lock
from ..notes import scan_vault
from . import faults as rfault

_SPACE_MARGIN = 1 << 20  # 1 MiB safety margin


def _check_space(db_path: Path, vault: Path) -> None:
    orig_bytes = 0
    for p in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
        if p.is_file():
            orig_bytes += p.stat().st_size
    vault_bytes = 0
    for zone in ("brain", "raw"):
        zdir = vault / zone
        if zdir.is_dir():
            for md in zdir.rglob("*.md"):
                if md.name not in ("catalog.md", "backlinks.md") and md.is_file():
                    vault_bytes += md.stat().st_size
    need = orig_bytes + max(orig_bytes, vault_bytes * 2, _SPACE_MARGIN) + _SPACE_MARGIN
    free = shutil.disk_usage(db_path.parent).free
    if free < need:
        raise OSError(
            errno.ENOSPC,
            f"insufficient disk space for safe index repair: need {need} bytes, {free} free",
        )


def _check_audit_and_drift(core: Any) -> str | None:
    """Return a refusal reason if audit history is absent, unverified, tampered,
    or untriaged drift exists. Always fails closed."""
    audit = getattr(core, "audit", None)
    if audit is None:
        return "audit history unavailable (no audit verifier)"
    try:
        log_path = Path(audit.log_path)
        if not log_path.is_file() or log_path.stat().st_size == 0:
            return "audit history missing or empty"
        verdict = audit.verify()
        if (
            verdict.get("status") != "ok"
            or verdict.get("errors")
            or int(verdict.get("entries_checked") or 0) <= 0
        ):
            return f"audit history verification failed ({verdict.get('status')})"
        drift = audit.content_drift(core.vault)
        untriaged = [rec for rec in drift if rec.get("disposition") is None]
        if untriaged:
            return f"untriaged content drift on {len(untriaged)} note(s)"
    except Exception as exc:  # noqa: BLE001 — fail closed on any verification uncertainty
        return f"audit/drift verification uncertain ({type(exc).__name__}: {exc})"
    return None


def _independent_floors(db_path: Path, vault: Path) -> _OldLabels:
    """Load prior trusted classification floors independently of the damaged DB."""
    from ..snapshot import check_signed_snapshot

    floor_id, floor_path = load_classification_floors_ledger(db_path)
    by_id: dict[str, str] = dict(floor_id)
    by_path: dict[str, str] = {}
    path_to_id: dict[str, str] = {}

    snap = config.snapshot_db_path(vault)
    if snap.is_file():
        try:
            check_signed_snapshot(snap.parent, snap)
            conn = sqlite3.connect(snap.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                snap_by_path = _strictest_by_key(
                    conn.execute("SELECT path, classification FROM notes").fetchall()
                )
                snap_by_id = _strictest_by_key(
                    conn.execute("SELECT id, classification FROM notes").fetchall()
                )
                for p, nid in conn.execute("SELECT path, id FROM notes").fetchall():
                    if p and nid:
                        path_to_id[str(p)] = str(nid)
                s_fid, s_fpath = load_classification_floors(conn)
                _merge_strictest(floor_id, s_fid)
                _merge_strictest(floor_path, s_fpath)
                _merge_strictest(by_id, snap_by_id)
                _merge_strictest(by_id, floor_id)
                _merge_strictest(by_path, snap_by_path)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 — unsigned/unreadable snapshot never weakens ledger floors
            pass

    return _OldLabels(
        by_path,
        by_id,
        path_to_id=path_to_id,
        floor_by_path=floor_path,
        floor_by_id=by_id,
    )


def _checkpoint_and_close(staged_idx: Any, stage_path: Path) -> None:
    conn = staged_idx.conn
    busy, log_frames, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy or log_frames:
        raise RuntimeError(
            f"staged repair WAL checkpoint incomplete (busy={busy}, log={log_frames})"
        )
    staged_idx.close()
    for suf in ("-wal", "-shm"):
        Path(str(stage_path) + suf).unlink(missing_ok=True)
    _fsync_file(stage_path)


def _verify_staged_note_row(
    rel_path: str,
    note: Any,
    row: tuple[Any, ...],
    vault: Path,
    prior_floors: _OldLabels,
    signed_hashes: dict[str, Any],
    dispositions: dict[str, Any],
) -> str | None:
    _, nid, tier, staged_title, staged_body, staged_hash = row[:6]
    ckey = _chain_key(rel_path, vault)
    is_authorized = (signed_hashes.get(ckey) == note.content_hash) or (ckey in dispositions)
    expected_ids = {str(note.id)}
    if not is_authorized and prior_floors.path_to_id.get(rel_path):
        expected_ids.add(str(prior_floors.path_to_id[rel_path]))
    if str(nid) not in expected_ids:
        return "staged note identity mismatch"
    if str(staged_title or "") != str(note.title or ""):
        return "staged note title mismatch"
    if str(staged_body or "") != str(note.body or ""):
        return "staged note body mismatch"
    return _verify_staged_note_tier_and_hash(rel_path, note, nid, tier, staged_hash, ckey, is_authorized, prior_floors)


def _verify_staged_note_tier_and_hash(
    rel_path: str,
    note: Any,
    nid: Any,
    tier: Any,
    staged_hash: Any,
    ckey: str,
    is_authorized: bool,
    prior_floors: _OldLabels,
) -> str | None:
    norm_tier = normalize(tier)
    if norm_tier not in TIERS:
        return f"staged note has invalid classification {tier!r}"
    raw_cls = note.meta.get("classification") if isinstance(note.meta, dict) else None
    kept_stricter = (not is_authorized) and (rank(norm_tier) > rank(normalize(raw_cls)))
    if note.content_hash:
        allowed_hashes = ("", str(note.content_hash)) if kept_stricter else (str(note.content_hash),)
        if str(staged_hash or "") not in allowed_hashes:
            return "staged note content hash mismatch"
    if normalize(raw_cls) == "MNPI" and norm_tier != "MNPI":
        return "staged note failed unknown/missing classification MNPI floor"
    if not is_authorized:
        floors = (prior_floors.floor_by_path.get(ckey), prior_floors.floor_by_id.get(str(nid)), prior_floors.get(rel_path))
        if any(fl and rank(norm_tier) < rank(normalize(fl)) for fl in floors):
            return "staged note violated prior trusted classification floor"
    return None


def _verify_staged_db(
    core: Any,
    stage_path: Path,
    expected_notes: list[Any],
    prior_floors: _OldLabels,
    guard_facts: dict[str, Any],
) -> str | None:
    """Verify integrity, content, labels/floors, audit, and recall on staged DB."""
    damage = rfault.index_damage(stage_path, deep=True)
    if damage is not None:
        return f"staged replacement failed integrity check: {damage}"

    expected_by_path = {n.path.as_posix(): n for n in expected_notes}
    conn = sqlite3.connect(stage_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT path, id, classification, title, body, content_hash, is_latest_version FROM notes"
        ).fetchall()
    finally:
        conn.close()

    indexed_by_path = {str(r[0]): r for r in rows}
    if set(indexed_by_path) != set(expected_by_path):
        return (
            f"staged content mismatch: {len(indexed_by_path)} indexed vs "
            f"{len(expected_by_path)} expected"
        )

    vault = Path(core.vault)
    signed_hashes = guard_facts.get("signed_hashes") or {}
    dispositions = guard_facts.get("dispositions") or {}
    for rel_path, note in expected_by_path.items():
        err = _verify_staged_note_row(
            rel_path, note, indexed_by_path[rel_path], vault, prior_floors, signed_hashes, dispositions,
        )
        if err is not None:
            return err

    audit_err = _check_audit_and_drift(core)
    if audit_err is not None:
        return audit_err

    if rows:
        err = _run_staged_recall_probe(stage_path, core, rows)
        if err is not None:
            return err
    return None


def _select_recall_probe(rows: list[tuple[Any, ...]]) -> tuple[str, str, bool]:
    """Choose a live note with a unique non-empty title when possible."""
    title_counts: dict[str, int] = {}
    for row in rows:
        title = str(row[3] or "").strip()
        if title:
            title_counts[title] = title_counts.get(title, 0) + 1
    active = [r for r in rows if str(r[6] or "").strip().lower() != "false"]
    candidates = active or rows
    include_retired = not active
    for row in candidates:
        title = str(row[3] or "").strip()
        if title and title_counts.get(title, 0) == 1:
            return str(row[1]), title, include_retired
    for row in candidates:
        title = str(row[3] or "").strip()
        if title:
            return str(row[1]), title, include_retired
    first = candidates[0]
    return str(first[1]), str(first[3] or first[1]), include_retired


def _run_staged_recall_probe(stage_path: Path, core: Any, rows: list[tuple[Any, ...]]) -> str | None:
    """Verify direct get and search recall on the staged replacement index."""
    from ..index import BrainIndex

    probe_idx = BrainIndex(
        db_path=stage_path,
        backend=core.index.backend,
        embedder=core.index.embedder,
        read_only=True,
    )
    try:
        probe_id, probe_title, include_retired = _select_recall_probe(rows)
        if probe_idx.get(probe_id) is None:
            return "staged index failed direct get recall check"
        hits = probe_idx.hybrid_search(probe_title, k=5, include_retired=include_retired)
        hit_ids = {
            h.get("id") if isinstance(h, dict) else getattr(h, "id", getattr(h, "note_id", None))
            for h in hits
        }
        if probe_id not in hit_ids:
            return "staged index failed known recall search check"
    finally:
        probe_idx.close()
    return None


def _preserve_damaged_files(db_path: Path) -> tuple[Path, list[str]]:
    """Copy damaged DB and any existing sidecars to timestamped backup paths."""
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(3)
    backup = db_path.with_name(f"{db_path.name}.damaged-{stamp}.bak")
    while backup.exists():
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(3)
        backup = db_path.with_name(f"{db_path.name}.damaged-{stamp}.bak")

    shutil.copy2(db_path, backup)
    if backup.stat().st_size != db_path.stat().st_size:
        raise OSError("preserved backup size mismatch")
    _fsync_file(backup)

    preserved_sidecars: list[str] = []
    for suf in ("-wal", "-shm"):
        side = Path(str(db_path) + suf)
        if side.is_file():
            side_bak = Path(str(backup) + suf)
            shutil.copy2(side, side_bak)
            _fsync_file(side_bak)
            preserved_sidecars.append(str(side_bak))
    _fsync_dir(db_path.parent)
    return backup, preserved_sidecars


def _discard_temp(stage_path: Path) -> None:
    discard_stage_files(stage_path, include_db=True)


def _discard_temp_sidecars(stage_path: Path) -> None:
    discard_stage_files(stage_path, include_db=False)


def repair_corrupt_index(core: Any) -> dict[str, Any]:
    """Safely replace an I3/I4 corrupt index file from verified vault sources.

    Host-only. Acquires ``vault_writer_lock``. Never modifies vault sources,
    never deletes backups, and leaves the damaged DB untouched on any
    uncertainty or error.
    """
    from ..index import BrainIndex

    core._require_host("repair a damaged index")
    db_path = Path(core.index.db_path)
    if db_path == Path(":memory:"):
        return {"repaired": False, "reason": "in-memory"}

    with vault_writer_lock(core.vault, verb="repair-index"):
        reconcile_interrupted_activation(db_path)
        corrupt_reason = rfault.is_corrupt_index_file(db_path)
        if corrupt_reason is None:
            return {"repaired": False, "reason": "not-corrupt-index-file"}

        _check_space(db_path, Path(core.vault))

        refusal = _check_audit_and_drift(core)
        if refusal is not None:
            return {"repaired": False, "refused": True, "reason": refusal, "damage": corrupt_reason}

        prior_floors = _independent_floors(db_path, Path(core.vault))
        guard_facts = core._sync_guard_facts()
        guard = {"old_labels": prior_floors, **guard_facts}
        expected_notes = list(scan_vault(Path(core.vault)))

        core.index.close()
        stage_path = db_path.with_name(f"{db_path.name}.repair.{secrets.token_hex(6)}.tmp")
        activation_started = False
        try:
            staged_idx = BrainIndex(
                db_path=stage_path,
                backend=core.index.backend,
                embedder=core.index.embedder,
            )
            try:
                staged_idx._rebuild_impl(Path(core.vault), json_mode=False, guard=guard)
                _checkpoint_and_close(staged_idx, stage_path)
            except BaseException:
                staged_idx.close()
                raise

            verify_err = _verify_staged_db(
                core, stage_path, expected_notes, prior_floors, guard_facts
            )
            if verify_err is not None:
                _discard_temp(stage_path)
                return {
                    "repaired": False,
                    "refused": True,
                    "reason": verify_err,
                    "damage": corrupt_reason,
                }

            backup, preserved_sidecars = _preserve_damaged_files(db_path)
            stage_sha = file_sha256(stage_path)
            with activation_lock(db_path):
                try:
                    _write_activation_journal(
                        db_path, stage_path, stage_sha, backup, preserved_sidecars,
                    )
                    activation_started = True
                    for suf in ("-wal", "-shm"):
                        Path(str(db_path) + suf).unlink(missing_ok=True)
                    _fsync_dir(db_path.parent)
                    os.replace(stage_path, db_path)
                    _fsync_dir(db_path.parent)
                    _discard_temp_sidecars(stage_path)
                    activation_journal_path(db_path).unlink(missing_ok=True)
                    _fsync_dir(db_path.parent)
                except BaseException:
                    if activation_started:
                        reconcile_interrupted_activation_locked(db_path)
                    raise
        except BaseException:
            if not activation_started:
                _discard_temp(stage_path)
            raise

        # Persist merged classification floors ledger off the newly activated DB.
        new_fid, new_fpath = load_classification_floors(core.index.conn)
        _merge_strictest(new_fid, prior_floors.floor_by_id)
        _merge_strictest(new_fpath, prior_floors.floor_by_path)
        save_classification_floors_ledger(db_path, new_fid, new_fpath)
        core.index._refresh_language_census()

        return {
            "repaired": True,
            "damage": corrupt_reason,
            "backup": str(backup),
            "preserved_sidecars": preserved_sidecars,
            "notes": len(expected_notes),
        }
