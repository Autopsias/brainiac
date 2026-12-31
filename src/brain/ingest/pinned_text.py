"""Read, append and rewrite small host files under ``<vault>/.brain/`` without following links.

The Cowork VM can write ``.brain/`` when the vault sits on its mount, so it can
plant a link, a FIFO or a plain file at any name below it (security finding F7,
CWE-59). Checking first and then writing by path loses a race: the VM swaps a
folder for a link between the two. So every call here pins the last ``levels``
folders of the path with ``O_DIRECTORY|O_NOFOLLOW`` from a folder the VM cannot
rename (``pinned_parent``), opens the file through that folder handle with
``O_NOFOLLOW|O_NONBLOCK``, and refuses anything that is not a regular file.
A rewrite goes to an ``O_EXCL`` temp file renamed over the name, which replaces
a planted link instead of writing through it.

Every refusal is an ``OSError``, so callers that already catch ``OSError`` keep
working. ``cli_append`` appends stdin to a path the same way, for shell scripts.
"""
from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
from collections.abc import Callable, Generator
from pathlib import Path

from .._support.regular_file import MAX_TEXT_CHARS
from ..atomic_temp import atomic_temp_path
from .pipeline_files import pinned_parent

_LEAF_FLAGS = (getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
               | getattr(os, "O_BINARY", 0))
_LIST_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)


class RefusedFile(OSError):
    """A link, FIFO or other non-regular file sits where a regular file belongs."""


def _open_leaf(name: Path, dir_fd: int | None, flags: int) -> int:
    """Open ``name`` inside ``dir_fd`` with no link followed; a regular file only."""
    if dir_fd is None and name.is_symlink():
        # shortcut: Windows has no dir_fd or O_NOFOLLOW. A link swapped in between
        # this check and the open below is still followed (race); acceptable
        # until a Windows host shares .brain/ with a VM.
        raise RefusedFile(errno.ELOOP, "a link sits at the name; refused", str(name))
    try:
        fd = os.open(name, flags | _LEAF_FLAGS, 0o644, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:  # O_NOFOLLOW met a link, live or dangling
            raise RefusedFile(errno.ELOOP, "a link sits at the name; refused", str(name)) from None
        raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise RefusedFile(errno.EINVAL, "not a regular file; refused", str(name))
    return fd


def read_fd(fd: int) -> bytes:
    chunks, size = [], 0
    while chunk := os.read(fd, 1 << 16):
        size += len(chunk)
        if size > MAX_TEXT_CHARS:
            raise OSError(errno.EFBIG, "file too large")
        chunks.append(chunk)
    return b"".join(chunks)


def read_bytes(path: Path, levels: int) -> bytes | None:
    """The bytes of ``path``, or ``None`` when it or a pinned folder is missing."""
    try:
        with pinned_parent(path, levels, create=False) as (name, dir_fd):
            fd = _open_leaf(name, dir_fd, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        return read_fd(fd)
    finally:
        os.close(fd)


def read_text(path: Path, levels: int) -> str | None:
    """``read_bytes`` decoded as UTF-8."""
    data = read_bytes(path, levels)
    return None if data is None else data.decode("utf-8")


@contextlib.contextmanager
def open_for_append(path: Path, levels: int) -> Generator[int]:
    """A read+append descriptor on ``path``, created if missing (folders too)."""
    with pinned_parent(path, levels) as (name, dir_fd):
        fd = _open_leaf(name, dir_fd, os.O_RDWR | os.O_APPEND | os.O_CREAT)
    try:
        yield fd
    finally:
        os.close(fd)


def append_text(path: Path, text: str, levels: int) -> None:
    """Append ``text`` to ``path``, creating it (and its pinned folders) if missing."""
    with open_for_append(path, levels) as fd:
        os.write(fd, text.encode("utf-8"))


def _replace_in(name: Path, dir_fd: int | None, data: bytes, temp: Path) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags, 0o644, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp, dir_fd=dir_fd)
        raise


def replace_bytes(path: Path, data: bytes, levels: int) -> None:
    """Rewrite ``path`` whole: an ``O_EXCL`` temp file renamed over the name.

    A link at the name is replaced, never written through; folders are pinned
    and created if missing."""
    with pinned_parent(path, levels) as (name, dir_fd):
        _replace_in(name, dir_fd, data, name.with_name(atomic_temp_path(path).name))


def replace_text(path: Path, text: str, levels: int) -> None:
    """``replace_bytes`` of ``text`` encoded as UTF-8."""
    replace_bytes(path, text.encode("utf-8"), levels)


@contextlib.contextmanager
def pinned_dir(directory: Path, levels: int, create: bool = True) -> Generator["PinnedDir"]:
    """``directory`` itself, pinned with its ``levels - 1`` parents.

    A plain file where the folder belongs raises (``FileExistsError`` when
    ``create``, else ``NotADirectoryError``); a link there raises
    ``UnsafeVaultDir``. All are ``OSError``."""
    with pinned_parent(directory / "_", levels, create) as (_, dir_fd):
        yield PinnedDir(directory, dir_fd)


class PinnedDir:
    """A pinned folder: list it, read and create files in it through its handle."""

    def __init__(self, path: Path, dir_fd: int | None) -> None:
        self.path, self.dir_fd = path, dir_fd

    def _name(self, name: str) -> Path:
        return Path(name) if self.dir_fd is not None else self.path / name

    def names(self) -> list[str]:
        """Entry names, sorted (a link's name too: opening it is what refuses)."""
        if self.dir_fd is None:
            return sorted(os.listdir(self.path))
        fd = os.open(".", _LIST_FLAGS, dir_fd=self.dir_fd)  # the pinned inode, readable
        try:
            return sorted(os.listdir(fd))
        finally:
            os.close(fd)

    def read_text(self, name: str) -> str:
        fd = _open_leaf(self._name(name), self.dir_fd, os.O_RDONLY)
        try:
            return read_fd(fd).decode("utf-8")
        finally:
            os.close(fd)

    def create_text(self, name: str, text: str) -> None:
        """Create ``name``; ``FileExistsError`` if anything, a link included, holds it."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._name(name), flags, 0o644, dir_fd=self.dir_fd)
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))

    def append_text(self, name: str, text: str) -> None:
        fd = _open_leaf(self._name(name), self.dir_fd, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        try:
            os.write(fd, text.encode("utf-8"))
        finally:
            os.close(fd)


def subdir_names(directory: Path, levels: int, keep: Callable[[str], bool]) -> list[str]:
    """Names in ``directory`` that ``keep`` accepts; ``[]`` when it is missing."""
    try:
        with pinned_dir(directory, levels, create=False) as d:
            return [n for n in d.names() if keep(n)]
    except FileNotFoundError:
        return []


def cli_append(path: str, levels: int = 2) -> int:
    """Append stdin to ``path`` for a shell script; 1 and a stderr line on refusal.

    ``scripts/brain-retrieval-watch.sh`` calls it through ``python -c``."""
    try:
        append_text(Path(path), sys.stdin.read(), levels)
    except OSError as exc:
        print(f"refused to append to {path}: {exc}", file=sys.stderr)
        return 1
    return 0
