"""F44: the audit-chain pin a retirement fold requires before it supersedes a note.
Shared by the dedup and version-chain folds."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .._support.regular_file import read_regular_bytes


def _note_file(core: Any, note: dict[str, Any]) -> Path:
    path = Path(note["path"])
    return path if path.is_absolute() else Path(core.vault) / path


class _HostVerified:
    """F44: ``verified(note)`` is the note's pinned content hash when its CURRENT
    bytes are the bytes the host audit chain last signed for its path, else None.

    The chain is host-private (off the mount), so unlike frontmatter this is not
    something a vault writer can author: a planted note has no entry and an
    edited one a stale hash. A missing or unreadable chain verifies nothing.

    The pin is ``sha256_text`` of the note as ``Path.read_text`` sees it, the
    convention ``supersede(expect=...)`` compares. The pin AND the draft/untrusted
    decision (:meth:`untrusted`) are both derived from the SAME single read of the
    bytes matched against the chain (whose hashes are over raw bytes and differ
    for a CR/CRLF note; a CR-only swap in the window leaves the text supersede
    signs unchanged), so a swap between two reads cannot show the trust check
    one version of the note and the supersede another. :meth:`supersede` hands
    the pin to ``core.supersede``, which checks it inside the writer lock before
    the first signed write, so bytes swapped in after the check are refused,
    not signed."""

    def __init__(self, core: Any) -> None:
        self._core = core
        self._signed: dict[str, str] | None = None
        self._dirty: set[str] = set()
        self._pin: dict[str, str | None] = {}
        self._untrusted: dict[str, bool] = {}

    def note(self, nid: str) -> dict[str, str]:
        row = self._core.index.conn.execute(
            "SELECT path FROM notes WHERE id = ?", (nid,)).fetchone()
        return {"id": nid, "path": str(row[0] or "") if row else ""}

    def __call__(self, note: dict[str, Any]) -> str | None:
        nid = note["id"]
        if nid not in self._pin:
            if self._signed is None or nid in self._dirty:
                self._signed, self._dirty = self._read_chain(), set()
            self._pin[nid] = self._verify(note)
        return self._pin[nid]

    def pin(self, nid: str) -> str | None:
        """``self(note)`` for the note with this id."""
        return self(self.note(nid))

    def untrusted(self, note: dict[str, Any]) -> bool:
        """Marked draft/untrusted in the very bytes ``self(note)`` verified (or
        failed to): unreadable or unparseable reads as untrusted."""
        self(note)
        return self._untrusted[note["id"]]

    def _read_chain(self) -> dict[str, str]:
        try:
            return self._core.audit.latest_signed_hashes()
        except Exception:  # noqa: BLE001 — no/unreadable chain: fail closed
            return {}

    def _verify(self, note: dict[str, Any]) -> str | None:
        from ..index_stages.sync import _chain_key
        from ..notes import sha256_text

        nid, path = note["id"], _note_file(self._core, note)
        try:
            raw = read_regular_bytes(path)
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):  # unreadable = fail closed
            self._untrusted[nid] = True
            return None
        text = text.replace("\r\n", "\n").replace("\r", "\n")  # as read_text folds them
        self._untrusted[nid] = _text_untrusted(text)
        signed = (self._signed or {}).get(_chain_key(str(path), self._core.vault))
        if signed != hashlib.sha256(raw).hexdigest():
            return None
        return sha256_text(text)

    def supersede(self, batch: Any, old_id: str, new_id: str, *, reason: str) -> dict[str, Any]:
        """``batch.supersede`` pinned to the verified bytes of BOTH notes."""
        expect = {"old_sha256": self.pin(old_id), "new_sha256": self.pin(new_id)}
        try:
            return batch.supersede(old_id, new_id, reason=reason, expect=expect)
        finally:  # supersede re-signs both sides: look at the chain afresh next time
            for nid in (old_id, new_id):
                self._pin.pop(nid, None)
                self._dirty.add(nid)


def _text_untrusted(text: str) -> bool:
    """The DDP-01/VER-01 trust rule over note text already read: marked draft or
    untrusted, and an unparseable frontmatter fails closed as untrusted."""
    from .. import frontmatter as fm

    try:
        meta, _ = fm.parse_text(text)
    except Exception:  # noqa: BLE001 — unparseable = fail closed
        return True
    return (
        str(meta.get("status", "")).strip().lower() == "draft"
        or str(meta.get("provenance.trust", "")).strip().lower() == "untrusted"
    )
