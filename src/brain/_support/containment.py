"""Resolved-path containment, below every module that checks it.

``core`` checks draft and capture paths with it, and ``interview.note_excerpt``
checks a VM-nominated note path with it before note text goes into a model
prompt (F33). It lived in ``core._shared``; importing ``brain.core`` from
``interview`` would put the whole core graph behind a prompt helper and add an
import cycle (ADR-0016 prep, s12). Stdlib only. ``core._contained_in`` is this
same function.
"""
from __future__ import annotations

import contextlib
import errno
import os
from collections.abc import Generator
from pathlib import Path

# Search-only (O_SEARCH, macOS; O_PATH, Linux), as the by-path calls needed. Elsewhere
# O_RDONLY also needs the read bit, so a write+search-only directory is refused there.
DIR_FLAGS = (getattr(os, "O_SEARCH", None) or getattr(os, "O_PATH", os.O_RDONLY)) | getattr(
    os, "O_DIRECTORY", 0)


def contained_in(target: Path, base: Path) -> bool:
    """True iff RESOLVED ``target`` is strictly inside RESOLVED ``base``.

    Uses Path.is_relative_to on resolved paths — never string-prefix checks
    (sibling-directory bypass, e.g. ``vault-x`` matching ``vault``). Resolving
    also follows symlinks, so a symlink inside the vault pointing outside it
    fails containment. Path.resolve() is non-strict, so a not-yet-existing
    target (draft-capture writes NEW files) resolves fine.
    """
    target = target.resolve()
    base = base.resolve()
    return target != base and target.is_relative_to(base)


@contextlib.contextmanager
def pinned_runtime_dir(directory: Path) -> Generator[int | None]:
    """Yield an open handle on ``directory``, or ``None`` outside a ``.brain`` folder.

    A Cowork VM can write a vault's ``.brain``, so it can plant a link there that
    sends a host write into a host folder. ``.brain`` and each folder below it are
    opened ``O_NOFOLLOW`` relative to the one above: a link raises ``OSError``, and one
    swapped in later cannot redirect a write made through the handle. The folders above
    are followed, so a vault that is itself reached through a link keeps working.
    ``~/.brain`` is the host's own folder, not a vault's: yields ``None``. Where
    ``dir_fd`` is unsupported (Windows) it is a check, and yields ``None``.
    """
    parts = directory.parts
    at = max((i for i, part in enumerate(parts) if part == ".brain"), default=-1)
    base = Path(*parts[:max(at, 0)])
    if at < 0 or os.path.abspath(base) == os.path.expanduser("~"):
        yield None
        return
    if os.open not in os.supports_dir_fd:
        for n in range(at + 1, len(parts) + 1):
            if Path(*parts[:n]).is_symlink():
                raise OSError(errno.ELOOP, "linked vault folder refused", str(directory))
        yield None
        return
    fd = os.open(base, DIR_FLAGS)
    try:
        for name in parts[at:]:
            child = os.open(name, DIR_FLAGS | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)
