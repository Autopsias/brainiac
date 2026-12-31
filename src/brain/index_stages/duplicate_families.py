"""Collapse byte-identical supersession families."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable


FAMILY_COLUMNS = (
    "SELECT rowid, id, path, classification, zone, type, "
    "is_latest_version, superseded_by, length(cast(body as blob)) FROM notes "
)


def _load_family_rows(
    index: Any,
    rows: dict[int, dict[str, Any]],
    where: str,
    params: tuple[Any, ...],
) -> list[dict[str, Any]]:
    fresh = []
    for rowid, note_id, path, tier, zone, note_type, latest, successor, size in (
        index.conn.execute(FAMILY_COLUMNS + where, params)  # nosec B608
    ):
        rid = int(rowid)
        if rid in rows:
            continue
        rows[rid] = {
            "id": str(note_id or ""),
            "path": str(path or ""),
            "cls": str(tier or ""),
            "zone": str(zone or ""),
            "type": str(note_type or ""),
            "retired": bool(
                (successor or "") or str(latest or "").strip().lower() == "false"
            ),
            "sup": str(successor or ""),
            "len": int(size or 0),
        }
        fresh.append(rows[rid])
    return fresh


def _linked_candidate_rows(index: Any, candidates: set[int]) -> dict[int, dict[str, Any]]:
    rows: dict[int, dict[str, Any]] = {}
    placeholders = ",".join("?" * len(candidates))
    frontier = _load_family_rows(
        index, rows, f"WHERE rowid IN ({placeholders})", tuple(candidates)
    )
    for _hop in range(8):
        wanted = {row["sup"] for row in frontier if row["sup"]}
        wanted -= {row["id"] for row in rows.values()}
        if not wanted:
            break
        placeholders = ",".join("?" * len(wanted))
        frontier = _load_family_rows(
            index,
            rows,
            f"WHERE id IN ({placeholders})",
            tuple(sorted(wanted)),
        )
    return rows


def _supersession_groups(rows: dict[int, dict[str, Any]]) -> list[list[int]]:
    by_note_id = {row["id"]: rid for rid, row in rows.items() if row["id"]}
    parent = {rid: rid for rid in rows}

    def root(rowid: int) -> int:
        while parent[rowid] != rowid:
            parent[rowid] = parent[parent[rowid]]
            rowid = parent[rowid]
        return rowid

    for rid, row in rows.items():
        successor = by_note_id.get(row["sup"])
        if successor is not None and successor != rid:
            parent[root(rid)] = root(successor)
    groups: dict[int, list[int]] = {}
    for rid in rows:
        groups.setdefault(root(rid), []).append(rid)
    return list(groups.values())


def _raise_hidden_copies(index: Any, rows: dict[int, dict[str, Any]]) -> None:
    """Give each row that a tier conflict hides from this reader its raised level,
    which the index can lack until the next sync: a hidden copy must not fold with a
    readable one. No other row changes, so a reader of both copies keeps the fold. The
    store sits beside the host index; a VM snapshot has none and is already raised."""
    from .. import classification as cls
    from ..retrieval import fold_level
    from ..runtime.tier_conflicts import effective_conflict_policy_from_dir, floor_for_note

    level = fold_level.current()
    if level is None or level == cls.TIERS[-1]:
        return
    policy = effective_conflict_policy_from_dir(Path(index.db_path).parent)
    if not any(policy):
        return
    allowed = cls.ClassificationFilter(max_tier=level)
    for row in rows.values():
        floor = floor_for_note(row["id"], index._vault_path(row["path"]), row["zone"], *policy)
        if floor and not allowed.allows(floor) and cls.rank(floor) > cls.rank(row["cls"]):
            row["cls"] = floor


def _metadata_allows_collapse(meta: list[dict[str, Any]], min_body: int) -> bool:
    """Apply the ENF-01 floor before every other family predicate."""
    if min(row["len"] for row in meta) < min_body:
        return False
    if len({row["cls"] for row in meta}) > 1:
        return False
    if len({row["zone"] for row in meta}) > 1:
        return False
    return len({row["type"] for row in meta}) <= 1


def _body_identity_groups(
    index: Any, members: list[int]
) -> tuple[dict[str, list[int]], dict[str, int]]:
    from .._support.family_floor import _floor_bytes, body_sha256

    same: dict[str, list[int]] = {}
    normalized_sizes: dict[str, int] = {}
    placeholders = ",".join("?" * len(members))
    for rowid, body in index.conn.execute(
        f"SELECT rowid, body FROM notes WHERE rowid IN ({placeholders})",  # nosec B608
        tuple(members),
    ):
        digest = body_sha256(body or "")
        same.setdefault(digest, []).append(int(rowid))
        normalized_sizes[digest] = _floor_bytes(body or "")
    return same, normalized_sizes


def _record_identity_groups(
    output: Any,
    rows: dict[int, dict[str, Any]],
    same: dict[str, list[int]],
    normalized_sizes: dict[str, int],
    min_body: int,
) -> bool:
    collapsed = False
    for digest, family in same.items():
        if len(family) < 2 or normalized_sizes.get(digest, 0) < min_body:
            continue
        canonical = min(
            family,
            key=lambda rid: (
                rows[rid]["retired"],
                rows[rid]["path"].count("/"),
                len(rows[rid]["path"]),
                rows[rid]["id"],
            ),
        )
        absorbed = sorted(rid for rid in family if rid != canonical)
        for rid in absorbed:
            output.canonical_of[rid] = canonical
        output.absorbed_ids[canonical] = [rows[rid]["id"] for rid in absorbed]
        collapsed = True
    return collapsed


def _readable_groups(groups: list[list[int]], rows: dict[int, dict[str, Any]]) -> list[list[int]]:
    """A copy the limited reader may not see is no member: it is not folded and not counted."""
    from .. import classification as cls
    from ..retrieval import fold_level

    level = fold_level.current()
    if level is None:
        return groups
    allows = cls.ClassificationFilter(max_tier=level).allows
    seen = [[rid for rid in members if allows(rows[rid]["cls"])] for members in groups]
    return [members for members in seen if len(members) > 1]


def collapse_duplicate_families(
    index: Any,
    lexical: list[int],
    dense: list[int],
    exact: Any,
    *,
    enabled: bool,
    min_body: int,
    collapse_factory: Callable[[], Any],
) -> Any:
    """Group eligible candidates into one-document ranking votes."""
    output = collapse_factory()
    candidates = set(lexical) | set(dense)
    if not candidates or not enabled:
        return output
    rows = _linked_candidate_rows(index, candidates)
    groups = [members for members in _supersession_groups(rows) if len(members) > 1]
    if groups:
        _raise_hidden_copies(index, rows)
        groups = _readable_groups(groups, rows)
    for members in groups:
        meta = [rows[rid] for rid in members]
        if not _metadata_allows_collapse(meta, min_body):
            output.declined += 1
            continue
        if any(rid in exact.tiers or rid in exact.owner_rowids for rid in members):
            output.declined += 1
            continue
        same, normalized_sizes = _body_identity_groups(index, members)
        if not _record_identity_groups(
            output, rows, same, normalized_sizes, min_body
        ):
            output.declined += 1
    return output
