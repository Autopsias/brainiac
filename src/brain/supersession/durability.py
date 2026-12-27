"""Durable file primitives for the supersession transaction facade."""
from __future__ import annotations

import errno
import os
from collections.abc import Callable
from pathlib import Path

from ..atomic_temp import _fsync_dir_strict, write_bytes_durable

def _write_atomic_durable(
    path: Path, data: bytes, *, mode: int, dir_fd: int | None = None
) -> None:
    """:func:`brain.atomic_temp.write_bytes_durable` with an explicit ``mode``.

    Never route this through a chief-of-staff helper: pointing ``write_note`` at
    ``cos._write_atomic`` made every note write hit a COS test double."""
    write_bytes_durable(path, data, mode=mode, dir_fd=dir_fd)

# Pinning needs directory handles and dir_fd on open/rename (not Windows).
# ``os.replace`` is absent from ``supports_dir_fd`` but takes src/dst_dir_fd
# wherever ``os.rename`` does.
_CAN_PIN_DIR = (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
                and os.open in os.supports_dir_fd and os.rename in os.supports_dir_fd)

# Search-only directory handle (``x`` without ``r``): O_SEARCH (macOS, BSDs) or
# Linux O_PATH; ``None`` where neither exists. Used for ANCESTORS only, and only
# after a plain O_RDONLY open was refused, so a readable path opens exactly as
# before on every platform. Safe on Linux because every open also carries
# O_DIRECTORY|O_NOFOLLOW: O_PATH|O_NOFOLLOW alone would hand back an fd for a
# symlink itself, but with O_DIRECTORY a link fails ENOTDIR (the swap signal).
_SEARCH_ONLY = getattr(os, "O_SEARCH", getattr(os, "O_PATH", None))

def _open_dir_at(name: str, dir_fd: int | None, ancestor: bool) -> int:
    directory, nofollow = getattr(os, "O_DIRECTORY", 0), getattr(os, "O_NOFOLLOW", 0)
    if not (directory and nofollow):  # without them the open would follow a link
        raise OSError(errno.ENOTSUP, "cannot pin a directory on this platform")
    flags = directory | nofollow
    try:
        return os.open(name, os.O_RDONLY | flags, dir_fd=dir_fd)
    except PermissionError:
        # A plain path walk needs only search permission on an ancestor (a
        # root-owned 0711 /data); the FINAL directory is fsynced, so it keeps
        # O_RDONLY and its refusal, as before.
        if not (ancestor and _SEARCH_ONLY is not None):
            raise
        return os.open(name, _SEARCH_ONLY | flags, dir_fd=dir_fd)

def _open_dir_pinned(d: Path) -> int:
    """Open the ABSOLUTE, already-resolved directory ``d`` as an fd, walking
    from ``/`` one component at a time with ``O_NOFOLLOW``.

    ``write_note`` resolves its target before signing, so no component of ``d``
    is a link; this is the same statement made race-free. A component swapped
    for a link afterwards fails here (ELOOP, or ENOTDIR on macOS/Linux) instead
    of carrying a signed write elsewhere (F72)."""
    parts = d.parts
    fd = _open_dir_at(parts[0], None, len(parts) > 1)
    try:
        for i in range(1, len(parts)):
            nxt = _open_dir_at(parts[i], fd, i < len(parts) - 1)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd

def _write_note_durable(target: Path, content: str) -> None:
    """Atomically replace ``target`` with ``content``, durably.

    ``0o644``: a vault note is ordinary readable content, not host-private
    state (the 0o600 default belongs to the COS queues and the crash journal).

    ``target`` is expected to be an absolute, RESOLVED path (``write_note``
    resolves it before signing); the write is then pinned to its parent
    directory handle so nothing re-resolves the path after the containment
    check (F72). A relative path, or a platform without directory handles,
    writes by path as before."""
    data = content.encode("utf-8")
    if not (_CAN_PIN_DIR and target.is_absolute()):
        return _write_atomic_durable(target, data, mode=0o644)
    try:
        dfd = _open_dir_pinned(target.parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"write target moved during signing: {target.name}") from exc
        raise
    try:
        _write_atomic_durable(target, data, mode=0o644, dir_fd=dfd)
    finally:
        os.close(dfd)

class SupersedeNotDurable(RuntimeError):
    """This platform cannot prove the crash journal reached the disk, so the
    supersession is refused before anything is signed.

    The journal is the ONLY record of both notes' pre-transaction bytes, and
    ``supersede`` writes two signed notes on the strength of it. Where the
    write cannot be shown durable, the failure mode is a signed half-chain
    with no rollback record — strictly worse than not superseding at all
    (adversarial review round 4, 2026-08-10). Windows is the case that trips
    it: no directory descriptor to fsync, and CPython's ``os.replace`` passes
    ``MOVEFILE_REPLACE_EXISTING`` without ``MOVEFILE_WRITE_THROUGH``, so the
    move is not guaranteed to reach disk before it returns. Refusing by name
    is the fallback the review named; a durable Windows replace is a real fix
    that needs a Windows host to test, and this refusal is what says so out
    loud instead of pretending the guarantee holds.
    """

def _require_durable_replace(what: str) -> None:
    """Raise :class:`SupersedeNotDurable` unless an atomic replace on this
    platform can be PROVEN to have reached the disk."""
    if os.name == "nt":
        raise SupersedeNotDurable(
            f"refusing to {what}: durability cannot be established on this "
            f"platform (os.name={os.name!r}). Windows has no directory fsync "
            f"and CPython's os.replace is not write-through, so a power loss "
            f"can lose the crash journal that a signed half-chain would be "
            f"rolled back from. Nothing was written.")

def _mkdir_durable(
    d: Path, *, fsync_dir: Callable[[Path], None] = _fsync_dir_strict
) -> None:
    """``mkdir(parents=True, exist_ok=True)``, with every directory entry it
    actually CREATES fsynced into its own parent.

    ``_write_atomic_durable`` fsyncs the file and the directory it lands in,
    which is enough only when that directory already existed. On the FIRST
    transaction after the journal store is created, the directory entry itself
    is not durably anchored, so a power loss can take the whole journal with
    it (adversarial review round 4). Fsyncing the ancestry costs microseconds
    once."""
    created: list[Path] = []
    p = d
    while not p.exists():
        created.append(p)
        if p.parent == p:
            break
        p = p.parent
    d.mkdir(parents=True, exist_ok=True)
    for made in reversed(created):        # shallowest first
        fsync_dir(made.parent)
