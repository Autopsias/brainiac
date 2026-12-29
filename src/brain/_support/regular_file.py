"""Read a file on the VM-writable mount without ever blocking on it.

A plain ``open()`` of a FIFO waits for a writer that never comes, so one planted
name would hang the host. A leaf: standard library only. A link is followed, as
``open()`` does. To read a NOTE, use ``notes.read_note_text_safe``, which also
refuses a link that leaves the vault.
"""
from __future__ import annotations

import errno
import os
import stat
from typing import IO, Any


def open_regular(path: str | os.PathLike[str], mode: str = "rb", **kwargs: Any) -> IO[Any]:
    """``open(path, mode, **kwargs)`` for reading, or ``OSError`` for anything
    that is not a regular file."""
    flags = os.O_RDONLY
    for name in ("O_NONBLOCK", "O_BINARY", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return os.fdopen(fd, mode, **kwargs)
    except BaseException:
        os.close(fd)
        raise


def read_regular_bytes(path: str | os.PathLike[str]) -> bytes:
    with open_regular(path) as fh:
        return fh.read()


def read_regular_text(
    path: str | os.PathLike[str], errors: str = "strict", max_chars: int | None = None,
) -> str:
    """``Path(path).read_text(encoding="utf-8", errors=errors)``, never blocking.
    ``OSError`` for a file longer than ``max_chars``, with no more of it read."""
    with open_regular(path, "r", encoding="utf-8", errors=errors) as fh:
        text = fh.read() if max_chars is None else fh.read(max_chars + 1)
    if max_chars is not None and len(text) > max_chars:
        raise OSError(errno.EFBIG, "file too large", str(path))
    return text
