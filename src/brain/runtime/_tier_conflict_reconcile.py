"""Host-private storage, lineage, and live-derivative reconciliation for TRUST-01.

Private sibling of ``brain.runtime.tier_conflicts`` keeping both modules compact
and cycle-free (leaf: stdlib + ``classification``, ``config``, ``atomic_temp``,
``frontmatter``).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from collections.abc import Generator
from pathlib import Path
from typing import Any

from .. import classification as cls
from .. import config
from ..atomic_temp import atomic_temp_path

CONFLICT_LEDGER_NAME = "tier-conflicts.json"
CONFLICT_JOURNAL_NAME = "tier-conflicts.journal.json"
LINEAGE_LEDGER_NAME = "ingest-lineage.json"
SCHEMA_VERSION = 1
CONTAINER_SUFFIXES = frozenset({".zip", ".eml"})

_FLOOR_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS classification_floors ("
    "scope TEXT NOT NULL, key TEXT NOT NULL, tier TEXT NOT NULL, "
    "PRIMARY KEY (scope, key))"
)


class TierConflictStoreError(RuntimeError):
    """Raised when the host conflict store is symlinked, unreadable, or corrupt."""


def conflict_ledger_path(vault: Path) -> Path:
    """Host-private path for the durable conflict ledger."""
    return config.index_dir(Path(vault)) / CONFLICT_LEDGER_NAME


def conflict_journal_path(vault: Path) -> Path:
    """Host-private write-ahead journal path for interrupted conflict updates."""
    return config.index_dir(Path(vault)) / CONFLICT_JOURNAL_NAME


def lineage_ledger_path(vault: Path) -> Path:
    """Host-private durable parent->child container lineage map."""
    return config.index_dir(Path(vault)) / LINEAGE_LEDGER_NAME


def _strictest(a: str | None, b: str | None) -> str:
    best = ""
    best_rank = -1
    for tier in (a, b):
        if not tier:
            continue
        norm = cls.normalize(tier)
        r = cls.rank(norm)
        if r > best_rank:
            best = norm
            best_rank = r
    return best or cls.DEFAULT_DENY_TIER


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if path.is_symlink():
        raise TierConflictStoreError(f"refusing symlinked conflict store: {path}")
    if not path.exists():
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise TierConflictStoreError(f"unreadable conflict store {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise TierConflictStoreError(f"malformed conflict store {path}: expected JSON object")
    return raw


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    if path.is_symlink():
        raise TierConflictStoreError(f"refusing symlinked conflict store: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, sort_keys=True, indent=2) + "\n"
    tmp = atomic_temp_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(tmp, flags, config.SECURE_FILE_MODE), "w", encoding="utf-8") as fh:
            fh.write(text)
        config.secure_file_permissions(tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _validate_complete_containers(raw_complete: Any, path: Path) -> dict[str, dict[str, Any]]:
    if raw_complete is None:
        return {}
    if not isinstance(raw_complete, dict):
        raise TierConflictStoreError(f"malformed complete_containers in {path}")
    clean: dict[str, dict[str, Any]] = {}
    for cid, meta in raw_complete.items():
        if (
            not isinstance(cid, str)
            or not cid
            or not isinstance(meta, dict)
            or not isinstance(meta.get("sha256"), str)
            or not meta["sha256"]
            or not isinstance(meta.get("complete"), bool)
        ):
            raise TierConflictStoreError(f"malformed complete_containers entry in {path}")
        clean[cid] = {"sha256": meta["sha256"], "complete": meta["complete"]}
    return clean


def _validate_lineage_store(raw: dict[str, Any] | None, path: Path) -> dict[str, Any]:
    if raw is None:
        return {"version": SCHEMA_VERSION, "children_by_parent": {}, "complete_containers": {}}
    version = raw.get("version", SCHEMA_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
        raise TierConflictStoreError(f"unsupported lineage store version {version!r}: {path}")
    raw_map = raw.get("children_by_parent")
    if not isinstance(raw_map, dict):
        raise TierConflictStoreError(f"malformed lineage store schema: {path}")
    clean: dict[str, list[str]] = {}
    for parent_id, children in raw_map.items():
        if (
            not isinstance(parent_id, str)
            or not parent_id
            or not isinstance(children, list)
            or not all(isinstance(c, str) and c for c in children)
        ):
            raise TierConflictStoreError(f"malformed lineage entry in {path}")
        clean[parent_id] = sorted(set(children))
    complete = _validate_complete_containers(raw.get("complete_containers"), path)
    return {
        "version": version,
        "children_by_parent": clean,
        "complete_containers": complete,
    }


def record_container_lineage(
    vault: Path,
    *,
    edges: list[tuple[str, str]] | None = None,
    complete_containers: list[tuple[str, str]] | None = None,
) -> None:
    """Atomically persist parent->child lineage edges and certified complete containers."""
    path = lineage_ledger_path(vault)
    store = _validate_lineage_store(_read_json_safe(path), path)
    changed = False
    for parent_id, child_id in edges or ():
        if not parent_id or not child_id or parent_id == child_id:
            continue
        children = store["children_by_parent"].setdefault(parent_id, [])
        if child_id not in children:
            children.append(child_id)
            children.sort()
            changed = True
    for cid, sha in complete_containers or ():
        if not cid or not sha:
            continue
        rec = {"sha256": sha, "complete": True}
        if store["complete_containers"].get(cid) != rec:
            store["complete_containers"][cid] = rec
            changed = True
    if changed:
        _write_json_atomic(path, store)


def record_parent_child_link(vault: Path, parent_id: str, child_id: str) -> None:
    """Persist an authoritative parent container -> child member edge host-side."""
    if not parent_id or not child_id or parent_id == child_id:
        return
    record_container_lineage(vault, edges=[(parent_id, child_id)])


def read_raw_note_origin_suffix(vault: Path, note_id: str) -> str | None:
    """Read the lowercased suffix of a raw note's archived ``origin`` (``None`` if unreadable)."""
    if not note_id:
        return None
    target = Path(vault) / "raw" / f"{note_id}.md"
    if target.is_symlink() or not target.is_file():
        return None
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    from .. import frontmatter as fm

    meta, _ = fm.parse_text(text)
    origin = str(meta.get("origin") or "").strip() if isinstance(meta, dict) else ""
    if not origin:
        return None
    return Path(origin).suffix.lower()


def is_container_lineage_complete(
    vault: Path,
    parent_id: str,
    original_sha: str,
    *,
    container_suffixes: frozenset[str] = CONTAINER_SUFFIXES,
) -> bool:
    """True only when ``parent_id`` and every transitive container child are certified complete."""
    if not parent_id or not original_sha:
        return False
    path = lineage_ledger_path(vault)
    store = _validate_lineage_store(_read_json_safe(path), path)
    complete = store["complete_containers"]
    root_meta = complete.get(parent_id)
    if not root_meta or not root_meta.get("complete") or root_meta.get("sha256") != original_sha:
        return False
    children_map = store["children_by_parent"]
    seen = {parent_id}
    queue = [parent_id]
    while queue:
        cur = queue.pop(0)
        for child in children_map.get(cur, ()):
            if child in seen:
                continue
            seen.add(child)
            suffix = read_raw_note_origin_suffix(vault, child)
            may_be_container = (
                child in children_map
                or suffix is None
                or suffix in container_suffixes
            )
            if may_be_container:
                cmeta = complete.get(child)
                if not cmeta or not cmeta.get("complete"):
                    return False
                queue.append(child)
    return True


def pre_lineage_nested_descendants(
    vault: Path, seed_ids: list[str],
) -> dict[str, set[str]]:
    """Discover pre-lineage ``<date>-<parent>-nested-<idx>-...`` raw notes via anchored BFS."""
    raw_dir = Path(vault) / "raw"
    if not seed_ids or raw_dir.is_symlink() or not raw_dir.is_dir():
        return {}
    stems: list[str] = []
    try:
        with os.scandir(raw_dir) as it:
            for entry in it:
                if entry.name.endswith(".md") and not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                    stems.append(entry.name[:-3])
    except OSError:
        return {}
    if not stems:
        return {}
    edges: dict[str, set[str]] = {}
    seen = set(seed_ids)
    queue = list(seed_ids)
    while queue:
        cur = queue.pop(0)
        pat = re.compile(rf"^\d{{4}}-\d{{2}}-\d{{2}}-{re.escape(cur)}-nested-\d+")
        for stem in stems:
            if stem in seen:
                continue
            if pat.match(stem):
                edges.setdefault(cur, set()).add(stem)
                seen.add(stem)
                queue.append(stem)
    return edges


def _read_disk_note_tier(vault: Path, rel_path: str) -> str:
    """Read a note's on-disk frontmatter tier without following symlinks (fail closed)."""
    if not rel_path:
        return cls.DEFAULT_DENY_TIER
    target = Path(vault) / rel_path
    if target.is_symlink() or not target.is_file():
        return cls.DEFAULT_DENY_TIER
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return cls.DEFAULT_DENY_TIER
    from .. import frontmatter as fm

    meta, _ = fm.parse_text(text)
    raw_tier = meta.get("classification") if isinstance(meta, dict) else None
    if isinstance(raw_tier, str) and raw_tier in cls.TIERS:
        return raw_tier
    return cls.DEFAULT_DENY_TIER


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _path_matches_rel(raw_path: str, vault: Path | None, rel_path: str) -> bool:
    norm_rel = rel_path.replace("\\", "/").lstrip("/")
    if not norm_rel:
        return False
    norm_raw = raw_path.replace("\\", "/")
    if norm_raw == norm_rel:
        return True
    if vault is None:
        return norm_raw.endswith("/" + norm_rel)
    vault_p = Path(vault)
    if norm_raw == (vault_p / norm_rel).as_posix():
        return True
    try:
        vault_resolved = vault_p.resolve()
        if norm_raw == (vault_resolved / norm_rel).as_posix():
            return True
        if Path(raw_path).resolve().relative_to(vault_resolved).as_posix() == norm_rel:
            return True
    except (ValueError, OSError):
        pass
    return False


def _matching_note_rows(
    conn: Any, vault: Path | None, note_id: str, rel_path: str,
) -> list[tuple[int, str, str, str]]:
    """Select exact matching ``notes`` rows without unescaped SQL LIKE wildcards."""
    norm_rel = rel_path.replace("\\", "/").lstrip("/")
    abs_path = (Path(vault) / norm_rel).as_posix() if (vault is not None and norm_rel) else norm_rel
    if norm_rel:
        escaped = _escape_like(norm_rel)
        candidates = conn.execute(
            "SELECT rowid, id, path, classification FROM notes "
            "WHERE id = ? OR path = ? OR path = ? OR replace(path, '\\', '/') LIKE ? ESCAPE '\\'",
            (note_id, norm_rel, abs_path, f"%/{escaped}"),
        ).fetchall()
    else:
        candidates = conn.execute(
            "SELECT rowid, id, path, classification FROM notes WHERE id = ?",
            (note_id,),
        ).fetchall()
    return [
        (int(rid), str(nid or ""), str(p or ""), str(tier or ""))
        for rid, nid, p, tier in candidates
        if str(nid or "") == note_id or _path_matches_rel(str(p or ""), vault, norm_rel)
    ]


@contextlib.contextmanager
def _open_reconcile_target(
    index: Any | None, vault: Path, *, readonly: bool = False,
) -> Generator[tuple[Any | None, Path | None]]:
    """Resolve the exact ``(conn, db_path)`` target shared by baseline reads and reconciliation."""
    conn = getattr(index, "conn", None)
    if conn is not None:
        yield conn, getattr(index, "db_path", None)
        return
    default_db = config.index_path(Path(vault))
    if default_db.is_symlink():
        raise TierConflictStoreError(f"refusing symlinked index database: {default_db}")
    if not default_db.is_file():
        yield None, default_db
        return
    con = (
        sqlite3.connect(f"file:{default_db}?mode=ro", uri=True)
        if readonly
        else sqlite3.connect(str(default_db))
    )
    try:
        yield con, default_db
    finally:
        con.close()


def _read_sidecar_floor(db_path: Path | None, note_id: str, rel_path: str) -> str | None:
    if db_path is None or Path(db_path) == Path(":memory:"):
        return None
    sidecar = Path(db_path).with_name(Path(db_path).name + ".classification-floors.json")
    if sidecar.is_symlink():
        raise TierConflictStoreError(f"refusing symlinked classification floors sidecar: {sidecar}")
    if not sidecar.is_file():
        return None
    raw = _read_json_safe(sidecar)
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), dict) or not isinstance(raw.get("path"), dict):
        raise TierConflictStoreError(f"malformed classification floors sidecar: {sidecar}")
    tiers: list[str] = []
    for bucket, key in ((raw["id"], note_id), (raw["path"], rel_path)):
        if key:
            val = bucket.get(key)
            if isinstance(val, str) and val in cls.TIERS:
                tiers.append(val)
    return max(tiers, key=cls.rank) if tiers else None


def _read_stored_index_floor(
    index: Any | None, vault: Path, note_id: str, rel_path: str,
) -> str | None:
    """Read the strictest tier stored in ``notes``, ``classification_floors``, or sidecar."""
    tiers: list[str] = []
    with _open_reconcile_target(index, vault, readonly=True) as (conn, db_path):
        if conn is not None:
            try:
                for _rid, _nid, _p, tier in _matching_note_rows(conn, vault, note_id, rel_path):
                    if tier in cls.TIERS:
                        tiers.append(tier)
            except sqlite3.OperationalError:
                pass
            try:
                for scope, key in (("id", note_id), ("path", rel_path)):
                    row = conn.execute(
                        "SELECT tier FROM classification_floors WHERE scope = ? AND key = ?",
                        (scope, key),
                    ).fetchone()
                    if row and row[0] in cls.TIERS:
                        tiers.append(row[0])
            except sqlite3.OperationalError:
                pass
        sidecar_tier = _read_sidecar_floor(db_path, note_id, rel_path)
        if sidecar_tier is not None:
            tiers.append(sidecar_tier)
    return max(tiers, key=cls.rank) if tiers else None


def _reconcile_floor_sidecar(
    db_path: Path | None, note_id: str, rel_path: str, target_tier: str, *, allow_lower: bool,
) -> bool:
    if db_path is None or Path(db_path) == Path(":memory:"):
        return False
    sidecar = Path(db_path).with_name(Path(db_path).name + ".classification-floors.json")
    if sidecar.is_symlink():
        raise TierConflictStoreError(f"refusing symlinked classification floors sidecar: {sidecar}")
    if not sidecar.is_file():
        return False
    raw = _read_json_safe(sidecar)
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), dict) or not isinstance(raw.get("path"), dict):
        raise TierConflictStoreError(f"malformed classification floors sidecar: {sidecar}")
    changed = False
    for bucket, key in ((raw["id"], note_id), (raw["path"], rel_path)):
        if not key:
            continue
        cur = bucket.get(key)
        if allow_lower:
            if cur != target_tier:
                bucket[key] = target_tier
                changed = True
        elif cur is None or cls.rank(target_tier) > cls.rank(cur):
            bucket[key] = target_tier
            changed = True
    if changed:
        _write_json_atomic(sidecar, raw)
    return changed


def _reconcile_live_index_conn(
    conn: Any,
    db_path: Path | None,
    vault: Path,
    note_id: str,
    rel_path: str,
    target_tier: str,
    *,
    allow_lower: bool,
) -> bool:
    updated = False
    in_tx = bool(getattr(conn, "in_transaction", False))
    try:
        rows = _matching_note_rows(conn, vault, note_id, rel_path)
        if not in_tx:
            conn.execute("BEGIN IMMEDIATE")
        for rowid, _nid, _p, cur_tier in rows:
            need = cls.rank(cur_tier) != cls.rank(target_tier) if allow_lower else cls.rank(cur_tier) < cls.rank(target_tier)
            if need:
                conn.execute(
                    "UPDATE notes SET classification = ?, content_hash = '' WHERE rowid = ?",
                    (target_tier, rowid),
                )
                updated = True
        conn.execute(_FLOOR_TABLE_DDL)
        for scope, key in (("id", note_id), ("path", rel_path)):
            if not key:
                continue
            row = conn.execute(
                "SELECT tier FROM classification_floors WHERE scope = ? AND key = ?",
                (scope, key),
            ).fetchone()
            stored = row[0] if row else None
            next_tier = target_tier if allow_lower else _strictest(stored, target_tier)
            if stored is None or (allow_lower and stored != next_tier) or cls.rank(next_tier) > cls.rank(stored):
                conn.execute(
                    "INSERT OR REPLACE INTO classification_floors (scope, key, tier) VALUES (?, ?, ?)",
                    (scope, key, next_tier),
                )
                updated = True
        if not in_tx:
            conn.commit()
    except sqlite3.OperationalError as exc:
        if not in_tx and getattr(conn, "in_transaction", False):
            conn.rollback()
        if "no such table" in str(exc).lower():
            return False
        raise
    sidecar_updated = _reconcile_floor_sidecar(
        db_path, note_id, rel_path, target_tier, allow_lower=allow_lower,
    )
    return updated or sidecar_updated


def _reconcile_live_index(
    index: Any | None,
    vault: Path,
    entry: dict[str, Any],
    *,
    allow_lower: bool = False,
) -> bool:
    """Reconcile live ``notes`` and ``classification_floors`` (both raises and dismissals)."""
    note_id = str(entry["note_id"])
    rel_path = str(entry.get("rel_path") or f"raw/{note_id}.md")
    if allow_lower:
        disk_tier = _read_disk_note_tier(vault, rel_path)
        target_tier = _strictest(
            _strictest(disk_tier, entry.get("trusted_tier")),
            entry.get("pre_untrusted_floor"),
        )
    else:
        target_tier = str(entry["effective_tier"])
    with _open_reconcile_target(index, vault, readonly=False) as (conn, db_path):
        if conn is None:
            return _reconcile_floor_sidecar(
                db_path, note_id, rel_path, target_tier, allow_lower=allow_lower,
            )
        return _reconcile_live_index_conn(
            conn, db_path, vault, note_id, rel_path, target_tier,
            allow_lower=allow_lower,
        )


def _snapshot_exposes_below_floor(
    snap_db: Path,
    existing_id: str,
    rel_path: str,
    effective_tier: str,
    *,
    vault: Path | None = None,
) -> bool:
    if snap_db.is_symlink() or not snap_db.is_file():
        return False
    con = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    try:
        rows = _matching_note_rows(con, vault, existing_id, rel_path)
    except sqlite3.OperationalError:
        return True
    finally:
        con.close()
    return any(cls.rank(tier) < cls.rank(effective_tier) for _rid, _nid, _p, tier in rows)


def _is_raw_note_row(raw_path: str, zone: str) -> bool:
    z = (zone or "").strip().lower()
    if z == "raw":
        return True
    if z == "brain":
        return False
    norm = raw_path.replace("\\", "/").lstrip("/")
    return norm.startswith("raw/") or "/raw/" in norm or not (
        norm.startswith("brain/") or "/brain/" in norm
    )


def _snapshot_exposes_raw_zone_below_floor(snap_db: Path, raw_zone_floor: str) -> bool:
    if not raw_zone_floor or snap_db.is_symlink() or not snap_db.is_file():
        return False
    con = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(notes)").fetchall()}
        if "zone" in cols:
            rows = con.execute("SELECT path, zone, classification FROM notes").fetchall()
        else:
            rows = [(p, "", t) for p, t in con.execute("SELECT path, classification FROM notes").fetchall()]
    except sqlite3.OperationalError:
        return True
    finally:
        con.close()
    floor_rank = cls.rank(raw_zone_floor)
    return any(
        _is_raw_note_row(str(p or ""), str(z or "")) and cls.rank(t) < floor_rank
        for p, z, t in rows
    )


def _unlink_local_snapshot(vault: Path) -> bool:
    snap_dir = config.snapshot_dir(Path(vault))
    removed = False
    for name in (config.SNAPSHOT_DB, "snapshot.manifest.json"):
        target = snap_dir / name
        if not target.is_symlink() and target.exists():
            target.unlink(missing_ok=True)
            removed = True
    return removed


def _invalidate_stale_local_snapshot(
    vault: Path, existing_id: str, rel_path: str, effective_tier: str,
) -> bool:
    """Remove local host-managed snapshot files if they expose the note below floor."""
    snap_dir = config.snapshot_dir(Path(vault))
    snap_db = snap_dir / config.SNAPSHOT_DB
    if not _snapshot_exposes_below_floor(
        snap_db, existing_id, rel_path, effective_tier, vault=vault,
    ):
        return False
    _unlink_local_snapshot(vault)
    return True


def _invalidate_stale_local_snapshot_raw_zone(vault: Path, raw_zone_floor: str) -> bool:
    """Remove local host-managed snapshot if any raw note sits below an unresolved container floor."""
    snap_dir = config.snapshot_dir(Path(vault))
    snap_db = snap_dir / config.SNAPSHOT_DB
    if not _snapshot_exposes_raw_zone_below_floor(snap_db, raw_zone_floor):
        return False
    _unlink_local_snapshot(vault)
    return True
