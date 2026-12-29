"""The capture-inbox collision-safe staging primitive (closed-stacks S04, DESK-04).

Split out of :mod:`brain.core._capture` for the same reason
:mod:`brain.mcp_tools._housekeeping_verbs` was split out of :mod:`brain.mcp_tools._verbs`: a
single function with its own docstring belongs on its own, once the file it
was living in sits at the file-size ratchet ceiling. At module scope this
imports only the stdlib plus the two small helpers it needs from
:mod:`brain.core._shared` — nothing from ``._capture`` itself, so this stays a
LEAF.
"""
from __future__ import annotations

import os
import stat
import uuid as _uuid
from pathlib import Path

from ._shared import _contained_in


class DraftTooLarge(ValueError):
    """The staged draft is over the drain's byte cap; nothing was written.

    A ``ValueError`` so every caller that already answers a refused id
    (``brain draft-capture``, ``brain capture``, the MCP ``capture`` verb)
    turns it into its ordinary error answer.
    """


def stage_draft_unique(inbox: Path, note_id: str, staged: str) -> Path:
    """Write ``staged`` under ``inbox`` at a name derived from ``note_id``,
    WITHOUT ever silently overwriting a file that is already there.

    The plain name (``{note_id}.md``) wins whenever it is free — every
    existing caller that stages one draft per id still sees exactly that
    path, unchanged. Only on a COLLISION (two captures landing in the same
    instant, an MCP client and the CLI racing on the same id, a caller
    resubmitting under a chosen id before the first is drained) does this
    fall back to a suffixed name — construction-based (``uuid4``), never a
    timestamp, so two stagers racing on the same wall-clock tick never
    derive the same fallback name from "now".

    ``os.O_EXCL`` makes "does this name exist" and "create it" one atomic
    step at the OS level, so the check is race-free across processes and
    threads, not just within one — a plain ``Path.exists()`` guard followed
    by ``write_text`` would still let two racing writers both pass the check
    and one clobber the other.

    A draft over the drain's own cap (``draft_drain.MAX_DRAFT_BYTES``, the same
    bytes the drain measures) is refused BEFORE any file is created: the drain
    would refuse to read it and never remove it, so staging it could only fill
    the disk (F52).

    The Cowork VM can write ``.brain/``, so it can swap a folder of the path for
    a link after the check. The inbox is therefore created and opened in one
    walk, no link followed, and every name is created inside that open folder (F24).
    """
    data = staged.encode("utf-8")
    # Lazy: draft_drain is loaded through core._shared, so a module-scope import
    # here would be a cycle. Read at call time so one cap governs both ends.
    from ..drafts import drain as draft_drain
    from ..ingest.pipeline_move_rescue import UnsafeVaultDir

    cap = draft_drain.MAX_DRAFT_BYTES
    if len(data) > cap:
        raise DraftTooLarge(
            f"draft for {note_id!r} is {len(data)} bytes, over the {cap}-byte "
            "capture limit; nothing was staged"
        )
    # The vault folder, .brain and the inbox. BrainCore resolves the vault path at start,
    # so a link that is at the vault path before then is followed; for the vault folder
    # this stops only a later swap. $BRAIN_CAPTURE_INBOX can name a folder outside .brain:
    # the owner chose its parents, so only the folder itself is pinned.
    levels = 3 if inbox.parent.name == ".brain" else 1
    try:
        dir_fd = _open_inbox(inbox, levels)
    except UnsafeVaultDir as exc:
        raise ValueError(f"draft target escapes capture inbox: {note_id!r} ({exc})") from None
    try:
        return _create_unique(inbox, dir_fd, note_id, data)
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def _open_inbox(inbox: Path, levels: int) -> int | None:
    """Create and open ``inbox``; its last ``levels`` folders may not be links (``UnsafeVaultDir``).

    Only the folders above those are created by path. ``None`` on Windows, which has no
    folder handles: there it is a check before the use. The same walk as
    ``ingest.pipeline_files.pinned_parent``, which this does not call: that module
    loads every document library, about 2 s for one small draft."""
    from .._support.containment import DIR_FLAGS
    from ..ingest.pipeline_move_rescue import UnsafeVaultDir, _open_dir_nofollow

    if os.open not in os.supports_dir_fd:
        for folder in (inbox, *inbox.parents)[:levels]:
            if _is_link(folder):
                raise UnsafeVaultDir(f"{folder.name} is a link — refused")
        inbox.mkdir(parents=True, exist_ok=True)
        return None
    base = Path(*inbox.parts[:-levels])
    base.mkdir(parents=True, exist_ok=True)
    fd = os.open(base, DIR_FLAGS)
    for name in inbox.parts[-levels:]:
        try:
            child = _open_dir_nofollow(fd, name)
        finally:
            os.close(fd)
        fd = child
    return fd


def _is_link(folder: Path) -> bool:
    """A link or a Windows junction (``Path.is_junction`` needs Python 3.12)."""
    try:
        st = os.lstat(folder)
    except FileNotFoundError:
        return False
    junction = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == junction


def _create_unique(inbox: Path, dir_fd: int | None, note_id: str, data: bytes) -> Path:
    """Create the draft inside the open inbox (by path where ``dir_fd`` is ``None``: Windows)."""
    names = (f"{note_id}.md", *(f"{note_id}-{_uuid.uuid4().hex[:8]}.md" for _ in range(8)))
    for name in names:
        candidate = inbox / name
        # Belt over the slug check: the resolved candidate (symlinks
        # followed) must stay inside the inbox — checked for every attempted
        # name, not just the first, though only the first is ever untrusted
        # (the suffixed names are ours).
        if not _contained_in(candidate, inbox):
            raise ValueError(f"draft target escapes capture inbox: {note_id!r}")
        try:
            fd = os.open(candidate if dir_fd is None else name,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            continue
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        return candidate
    raise RuntimeError(
        f"could not stage a unique capture-inbox file for {note_id!r} after "
        f"{len(names)} attempts"
    )
