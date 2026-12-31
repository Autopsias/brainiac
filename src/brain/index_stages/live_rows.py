"""The rows of `notes` as `sync` changes them."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..notes import Note
    from ..index.protocols import IndexHost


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

    def id_is_held(self, path: str, note: Note, on_disk: dict[str, Note], audited: Callable[..., bool]) -> bool:
        """A new or changed file must not take the id of a note whose own file is still there,
        except a file from the audited write path when nobody signed the other one."""
        holders = [p for rid in self.id_to_rowids.get(note.id, ())
                   if (p := self.rowid_to_path.get(rid, "")) != path and p in on_disk and on_disk[p].id == note.id]
        return bool(holders) and not (
            audited(path, note) and not any(audited(p, on_disk[p]) for p in holders))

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
