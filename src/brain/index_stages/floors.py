"""Persisted classification floor ledger helpers shared by sync, rebuild, and draft guards."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable


_FLOOR_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS classification_floors ("
    "scope TEXT NOT NULL, key TEXT NOT NULL, tier TEXT NOT NULL, "
    "PRIMARY KEY (scope, key))"
)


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


def _strictest_tier(tiers: Iterable[str | None]) -> str | None:
    """Highest-ranked normalized classification across ``tiers``, independent of order."""
    from ..classification import normalize, rank

    best: str | None = None
    best_rank = -1
    for tier in tiers:
        if tier is None:
            continue
        norm = normalize(tier)
        tier_rank = rank(norm)
        if tier_rank > best_rank:
            best = norm
            best_rank = tier_rank
    return best


def raw_note_conflict_tiers(vault: Any, note_id: str) -> list[str]:
    """The level that an active tier conflict sets for one raw/ note, else ``[]``.
    The index can lack it until the next sync; an unreadable store denies."""
    from ..classification import DEFAULT_DENY_TIER
    from ..runtime._tier_conflict_reconcile import TierConflictStoreError
    from ..runtime.tier_conflicts import effective_conflict_policy, floor_for_note

    try:
        policy = effective_conflict_policy(Path(vault))
    except (OSError, ValueError, TierConflictStoreError):
        return [DEFAULT_DENY_TIER]
    floor = floor_for_note(note_id, f"raw/{note_id}.md", "raw", *policy)
    return [floor] if floor else []


def load_classification_floors(conn: Any) -> tuple[dict[str, str], dict[str, str]]:
    """Read persisted (id -> tier, rel_path -> tier) floors from ``conn``.

    Returns empty dicts when ``classification_floors`` does not exist yet
    (pre-migration index); any real I/O or lock error propagates."""
    floor_by_id: dict[str, str] = {}
    floor_by_path: dict[str, str] = {}
    try:
        rows = conn.execute(
            "SELECT scope, key, tier FROM classification_floors"
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return floor_by_id, floor_by_path
        raise
    for scope, key, tier in rows:
        if not key:
            continue
        bucket = floor_by_id if scope == "id" else floor_by_path if scope == "path" else None
        if bucket is None:
            continue
        k = str(key)
        strictest = _strictest_tier((bucket.get(k), tier))
        if strictest is not None:
            bucket[k] = strictest
    return floor_by_id, floor_by_path


def classification_floors_ledger_path(db_path: Path) -> Path:
    """Host-private sidecar mirroring ``classification_floors`` beside ``db_path``."""
    p = Path(db_path)
    return p.with_name(p.name + ".classification-floors.json")


def load_classification_floors_ledger(
    db_path: Path,
) -> tuple[dict[str, str], dict[str, str]]:
    """Read the host-private floor sidecar; fail closed on symlinks or corruption."""
    p = classification_floors_ledger_path(db_path)
    if p.is_symlink():
        raise ValueError(f"refusing symlinked classification floors ledger: {p}")
    if not p.exists():
        return {}, {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"unreadable classification floors ledger: {p}: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), dict) or not isinstance(raw.get("path"), dict):
        raise ValueError(f"malformed classification floors ledger: {p}")
    out_id: dict[str, str] = {}
    out_path: dict[str, str] = {}
    for src, dst in ((raw["id"], out_id), (raw["path"], out_path)):
        for k, tier in src.items():
            if k and (s := _strictest_tier((dst.get(str(k)), tier))) is not None:
                dst[str(k)] = s
    return out_id, out_path


def save_classification_floors_ledger(
    db_path: Path, floor_by_id: dict[str, str], floor_by_path: dict[str, str],
) -> None:
    """Atomically mirror ``classification_floors`` to the host-private sidecar."""
    from .. import config
    from ..atomic_temp import atomic_temp_path

    if Path(db_path) == Path(":memory:") or not (floor_by_id or floor_by_path):
        return
    p = classification_floors_ledger_path(db_path)
    if p.is_symlink():
        raise ValueError(f"refusing symlinked classification floors ledger: {p}")
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"id": dict(sorted(floor_by_id.items())), "path": dict(sorted(floor_by_path.items()))}, sort_keys=True, indent=2) + "\n"
    tmp = atomic_temp_path(p)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(tmp, flags, config.SECURE_FILE_MODE), "w", encoding="utf-8") as fh:
            fh.write(payload)
        config.secure_file_permissions(tmp)
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def save_classification_floors(
    conn: Any,
    floor_by_id: dict[str, str],
    floor_by_path: dict[str, str],
) -> None:
    """Persist classification floors inside the active write transaction."""
    conn.execute(_FLOOR_TABLE_DDL)
    rows = [
        ("id", k, v) for k, v in floor_by_id.items() if k and v
    ] + [
        ("path", k, v) for k, v in floor_by_path.items() if k and v
    ]
    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO classification_floors (scope, key, tier) VALUES (?, ?, ?)",
            rows,
        )
