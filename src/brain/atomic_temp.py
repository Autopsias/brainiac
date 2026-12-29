"""Durable-write temp-name helper and the one write-then-replace helper."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import stat
from pathlib import Path
from typing import Any

from ._support.containment import pinned_runtime_dir
from .lock import _atomic_temp_path

atomic_temp_path = _atomic_temp_path


def _fsync_dir(d: Path) -> None:
    """fsync a directory so a rename in it survives a crash; unsupported is fine."""
    if os.name == "nt":
        return  # no directory descriptors on Windows
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def _fsync_dir_strict(d: Path) -> None:
    """fsync a directory entry and raise on failure (ADR-0015 §1.3).

    ``supersede`` unlinks its crash journal on the strength of "both notes are
    on disk"; a directory fsync that failed silently would make that false.
    """
    if os.name == "nt":
        return  # no directory descriptors on Windows
    dfd = os.open(d, getattr(os, "O_DIRECTORY", os.O_RDONLY))
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _write_all(fd: int, data: bytes, name: str) -> None:
    """Write all of ``data`` to ``fd``; ``os.write`` may take only part of it."""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(f"write made no progress on {name} ({len(view)} bytes left)")
        view = view[n:]


#: What fsync says on a filesystem that cannot sync, not on one that lost data.
_CANNOT_SYNC = (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)


def _replace_bytes(path: Path, data: bytes, *, mode: int | None, dir_fd: int | None = None,
                   strict: bool = True) -> OSError | None:
    """Publish ``data`` at ``path`` through a fresh sibling temp file.

    ``O_EXCL | O_NOFOLLOW`` refuses anything already at the temp name (a planted
    link or FIFO) and leaves it in place. ``mode=None`` gives the umask default,
    as ``open(path, "w")`` does. The caller fsyncs the parent directory.
    ``strict=False``: a failed chmod is ignored and a failed fsync is returned,
    not raised. Unless the filesystem just cannot sync, the old file is first
    kept as ``<name>.kept`` (a hard link, where there are any; an older one stays).
    """
    tmp = atomic_temp_path(path)
    pinned = dir_fd is not None
    ref = tmp.name if pinned else tmp
    at: dict[str, Any] = {"dir_fd": dir_fd} if pinned else {}
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(ref, flags, 0o666 if mode is None else 0o600, **at)
    closed = False
    unsynced: OSError | None = None
    try:
        st_mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(st_mode):
            raise OSError(f"refusing to write {tmp.name}: not a regular file")
        _write_all(fd, data, tmp.name)
        with contextlib.suppress(*(() if strict else (OSError,))):
            if mode is not None and stat.S_IMODE(st_mode) != mode and hasattr(os, "fchmod"):
                os.fchmod(fd, mode)  # on the fd: the name is never re-resolved
        try:
            os.fsync(fd)
        except OSError as exc:
            if strict:
                raise
            unsynced = exc
            if exc.errno not in _CANNOT_SYNC:
                with contextlib.suppress(OSError):
                    os.link(path, path.with_name(f"{path.name}.kept"))
        os.close(fd)
        closed = True
        if pinned:
            os.replace(ref, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.replace(tmp, path)
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(ref, **at)
        except OSError:
            pass
        raise
    return unsynced


def write_text_atomic(path: Path, text: str) -> None:
    """Write ``text`` to a sibling temp file, fsync, then ``os.replace`` it in.

    The temp file is removed on any error, so the target keeps its old content.
    A linked ``.brain``, or a linked folder below it, raises ``OSError``.
    """
    # os.linesep: the newline translation a text-mode open() does on Windows.
    data = text.replace("\n", os.linesep).encode("utf-8")
    with pinned_runtime_dir(path.parent) as dir_fd:
        _replace_bytes(path, data, mode=None, dir_fd=dir_fd)
    _fsync_dir(path.parent)  # after the replace: the target must not be unlinked on failure


def write_json_atomic(path: Path, obj: Any) -> None:
    """``write_text_atomic`` of ``json.dumps(obj, indent=2)`` plus a newline."""
    write_text_atomic(path, json.dumps(obj, indent=2) + "\n")


def write_bytes_durable(
    path: Path, data: bytes, *, mode: int = 0o600, dir_fd: int | None = None
) -> None:
    """Replace ``path`` with ``data`` atomically and durably, or raise.

    Unlike :func:`write_text_atomic`, a parent directory fsync that fails for
    any reason raises, and the file gets exactly ``mode``.

    ``dir_fd``: an open handle on ``path.parent``. The temp create, the replace,
    the cleanup and the directory fsync then all go through that handle by bare
    name, so a parent swapped for a link cannot redirect the write (F72).
    """
    _replace_bytes(path, data, mode=mode, dir_fd=dir_fd)
    if dir_fd is None:
        _fsync_dir_strict(path.parent)
    else:
        os.fsync(dir_fd)


def write_private_json(path: Path, obj: Any, *, sort_keys: bool = False) -> None:
    """``obj`` as indented JSON in an owner-only (0600) file, by :func:`write_bytes_durable`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, sort_keys=sort_keys, indent=2) + "\n"
    # os.linesep: the newline translation a text-mode write does on Windows.
    write_bytes_durable(path, text.replace("\n", os.linesep).encode("utf-8"))


def put_bytes_nofollow(dst: Path, data: bytes, mode: int | None = None) -> None:
    """Write ``data`` to ``dst`` without ever writing THROUGH a link at ``dst``.

    Writes to a fresh O_EXCL temp file beside ``dst`` and atomically renames it
    over ``dst``; a rename replaces a planted link rather than following it.
    Refuses if ``dst``'s parent directory is a symlink.
    """
    import tempfile

    if dst.parent.is_symlink():
        raise OSError(f"refusing to stage into a symlinked folder: {dst.parent}")
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o644 if mode is None else mode)
        os.replace(tmp, dst)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def put_file_nofollow(src: Path, dst: Path, mode: int | None = None) -> None:
    """:func:`put_bytes_nofollow` of ``src``'s bytes."""
    put_bytes_nofollow(dst, Path(src).read_bytes(), mode)
