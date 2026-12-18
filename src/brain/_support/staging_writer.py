"""Write into the Cowork staging folder without following a link the VM planted (F1, F6).

The staging folder (``<vault>/.brain``, or a relocated staging root) sits on the
mount the untrusted Cowork VM can write. A write by path there (``cat >``,
``cp -f``, ``rm -rf``, ``mkdir -p``, ``Path.write_text``) follows a link the VM
planted at the leaf name or at any folder on the way, and lands on a host file.
Checking first does not help: the VM swaps a folder for a link between the
check and the write.

So every step here goes through folder handles. The walk starts at a root the
VM cannot rename (the attached folder itself, as the host resolved it) and
opens each folder below with ``O_NOFOLLOW`` relative to the one above. A file
is written to a random ``O_EXCL|O_NOFOLLOW`` name in its folder and renamed
over the final name through the same handle: a link at the final name is
replaced, never followed. A delete unlinks a link and never descends into it.

Stdlib only, because ``tools/cowork_workspace_install.sh`` runs it before it
knows the engine's dependencies import::

    python -m brain._support.staging_writer ROOT TARGET OP ARGS...

TARGET must be ROOT or inside it; every path after OP is relative to TARGET.

    mkdirs [REL ...]                 create folders (none: only re-check TARGET)
    put SRC DST MODE [SRC DST MODE]  copy host files in (SRC ``-`` = stdin)
    rm REL ...                       delete a file, a link or a folder tree
    tree SRC DST                     replace DST with a copy of SRC, like
                                     ``cp -RL``: links in SRC are followed,
                                     ``__pycache__`` is skipped
    sums DIR                         write DIR/SHA256SUMS for the frozen ELFs

Any refusal exits 1 with ``[install] REFUSED ...`` on stderr.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import os
import secrets
import shutil
import stat
import sys
from pathlib import Path
from typing import BinaryIO

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)
# O_NONBLOCK: a FIFO planted where a folder or file is expected must not block the open.
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW | _NONBLOCK
# shortcut: Windows has no dir_fd. There each step is an lstat check, then a call
# by path, so a link swapped in between the two is still followed on Windows.
_PINNED = os.open in os.supports_dir_fd and os.rename in os.supports_dir_fd
_CHUNK = 1 << 20
#: The only names ``sums`` hashes: the frozen ELFs and their version markers,
#: in the order ``sha256sum brain-linux-*`` listed them.
SUM_NAMES = tuple(f"brain-linux-{arch}{suffix}" for arch in ("aarch64", "x86_64")
                  for suffix in ("", ".version"))


class Refused(OSError):
    """A staging step met a link, a non-folder or a non-regular file it will not use."""


def _check_name(name: str) -> str:
    if name in ("", ".", "..") or "/" in name or "\\" in name:
        raise Refused(f"unsafe name in a staging path: {name!r}")
    return name


def _parts(rel: str) -> list[str]:
    return [_check_name(p) for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]


class Folder:
    """An open folder: a handle where the OS has ``dir_fd``, else a checked path."""

    def __init__(self, path: Path, fd: int | None) -> None:
        self.path, self.fd = path, fd

    @classmethod
    def open_root(cls, path: str | os.PathLike[str]) -> Folder:
        """Open a folder the VM cannot rename. Links in its own path are followed."""
        path = Path(path)
        if not _PINNED:
            if not path.is_dir():
                raise Refused(f"not a folder: {path}")
            return cls(path, None)
        return cls(path, os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)))

    def dup(self) -> Folder:
        return Folder(self.path, None if self.fd is None else os.dup(self.fd))

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> Folder:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _p(self, name: str) -> str:
        return name if self.fd is not None else str(self.path / name)

    def _kw(self) -> dict[str, int]:
        return {} if self.fd is None else {"dir_fd": self.fd}

    def lstat(self, name: str) -> os.stat_result | None:
        try:
            return os.stat(self._p(name), follow_symlinks=False, **self._kw())
        except FileNotFoundError:
            return None

    def child(self, name: str, create: bool = False) -> Folder:
        """The real folder ``name`` in this one; a link or a non-folder is refused."""
        _check_name(name)
        try:
            return self._open_child(name)
        except FileNotFoundError:
            if not create:
                raise
            with contextlib.suppress(FileExistsError):
                os.mkdir(self._p(name), **self._kw())
            return self._open_child(name)

    def _open_child(self, name: str) -> Folder:
        refused = Refused(f"{self.path / name} is a link or not a folder")
        if self.fd is None:
            if not stat.S_ISDIR(os.stat(self._p(name), follow_symlinks=False).st_mode):
                raise refused
            return Folder(self.path / name, None)
        try:
            return Folder(self.path / name, os.open(name, _DIR_FLAGS, dir_fd=self.fd))
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):  # a link, or not a folder
                raise refused from None
            raise

    def open_new(self, name: str) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY
        return os.open(self._p(name), flags, 0o600, **self._kw())

    def open_read(self, name: str) -> int:
        """Open a regular file for reading; a link, FIFO or folder is refused."""
        refused = Refused(f"{self.path / name} is not a regular file")
        st = self.lstat(name)
        if st is None or not stat.S_ISREG(st.st_mode):
            raise refused
        try:
            fd = os.open(self._p(name), os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _BINARY, **self._kw())
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise refused from None
            raise
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # swapped after the lstat
            os.close(fd)
            raise refused
        return fd

    def replace(self, src: str, dst: str) -> None:
        if self.fd is None:
            os.replace(self._p(src), self._p(dst))
        else:
            os.replace(src, dst, src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def unlink(self, name: str) -> None:
        os.unlink(self._p(name), **self._kw())

    def rmdir(self, name: str) -> None:
        os.rmdir(self._p(name), **self._kw())

    def names(self) -> list[str]:
        return os.listdir(self.path if self.fd is None else self.fd)


def walk(base: Folder, rel: str, create: bool = False) -> Folder:
    """Open ``rel`` below ``base`` one folder at a time, refusing any link on the way."""
    cur = base.dup()
    try:
        for name in _parts(rel):
            nxt = cur.child(name, create)
            cur.close()
            cur = nxt
    except BaseException:
        cur.close()
        raise
    return cur


def open_pinned(path: str | os.PathLike[str], levels: int, create: bool = True) -> Folder:
    """Open folder ``path`` with its last ``levels`` components pinned (no link allowed).

    The folders above them are opened by path, links and all, as before.
    """
    parts = Path(os.path.abspath(path)).parts
    levels = max(0, min(levels, len(parts) - 1))
    base = Path(*parts[: len(parts) - levels])
    if create:
        base.mkdir(parents=True, exist_ok=True)
    with Folder.open_root(base) as root:
        return walk(root, "/".join(parts[len(parts) - levels:]), create)


def put_stream(folder: Folder, name: str, src: BinaryIO, mode: int) -> None:
    """Write ``src`` to ``name`` in ``folder``: a random O_EXCL temp file, then a rename."""
    tmp = f".{_check_name(name)}.{secrets.token_hex(6)}.tmp"
    fd = folder.open_new(tmp)
    try:
        with os.fdopen(fd, "wb") as out:
            shutil.copyfileobj(src, out, _CHUNK)
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), mode)
        folder.replace(tmp, name)
    except BaseException:
        with contextlib.suppress(OSError):
            folder.unlink(tmp)
        raise


def put_bytes(path: str | os.PathLike[str], data: bytes, mode: int = 0o644, levels: int = 2) -> None:
    """Write ``data`` to ``path`` with its folder and ``levels - 1`` folders above pinned."""
    path = Path(path)
    with open_pinned(path.parent, levels) as folder:
        put_stream(folder, path.name, io.BytesIO(data), mode)


def remove(folder: Folder, name: str) -> None:
    """Delete ``name``: a file or link is unlinked, a real folder emptied through handles."""
    st = folder.lstat(_check_name(name))
    if st is None:
        return
    if not stat.S_ISDIR(st.st_mode):
        folder.unlink(name)
        return
    with folder.child(name) as sub:
        for entry in sub.names():
            remove(sub, entry)
    folder.rmdir(name)


def _copy_into(src: Path, dst: Folder) -> None:
    for entry in sorted(os.listdir(src)):
        path = src / entry
        try:
            st = os.stat(path)  # follows links, as cp -RL does
        except FileNotFoundError:
            raise Refused(f"dangling symlink in the source: {path}") from None
        if stat.S_ISDIR(st.st_mode):
            if entry != "__pycache__":
                with dst.child(entry, create=True) as sub:
                    _copy_into(path, sub)
        elif stat.S_ISREG(st.st_mode):
            with open(path, "rb") as fh:
                put_stream(dst, entry, fh, stat.S_IMODE(st.st_mode) & 0o755)
        else:
            raise Refused(f"not a regular file or folder: {path}")


def copy_tree(src: str | os.PathLike[str], folder: Folder, name: str) -> None:
    """Replace ``name`` in ``folder`` with a copy of the host folder ``src``."""
    remove(folder, name)
    with folder.child(name, create=True) as dst:
        _copy_into(Path(src), dst)


def promote_tree(folder: Folder, src: str | os.PathLike[str], name: str) -> None:
    """Copy ``src`` in beside ``name``, then swap it in; the old one stays until the swap."""
    token = secrets.token_hex(6)
    stage, backup = f".{name}.stage-{token}", f".{name}.backup-{token}"
    try:
        copy_tree(src, folder, stage)
        moved = folder.lstat(name) is not None
        if moved:
            folder.replace(name, backup)
        try:
            folder.replace(stage, name)
        except OSError:
            if moved:
                folder.replace(backup, name)
            raise
    finally:
        remove(folder, stage)
    remove(folder, backup)


def write_sums(folder: Folder) -> None:
    """Write SHA256SUMS for the known ELF names only, regular files only."""
    lines = []
    for name in SUM_NAMES:
        if folder.lstat(name) is None:
            continue
        digest = hashlib.sha256()
        with os.fdopen(folder.open_read(name), "rb") as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                digest.update(chunk)
        lines.append(f"{digest.hexdigest()}  {name}\n")
    put_stream(folder, "SHA256SUMS", io.BytesIO("".join(lines).encode("ascii")), 0o644)


def _split(rel: str) -> tuple[str, str]:
    head, _, name = rel.replace("\\", "/").rpartition("/")
    return head, _check_name(name)


def _op_mkdirs(folder: Folder, args: list[str]) -> None:
    for rel in args:
        walk(folder, rel, create=True).close()


def _op_put(folder: Folder, args: list[str]) -> None:
    if not args or len(args) % 3:
        raise Refused("put takes SRC DST MODE triples")
    for i in range(0, len(args), 3):
        src, dst, mode = args[i:i + 3]
        head, name = _split(dst)
        with walk(folder, head, create=True) as parent:
            if src == "-":
                put_stream(parent, name, sys.stdin.buffer, int(mode, 8))
            else:
                with open(src, "rb") as fh:
                    put_stream(parent, name, fh, int(mode, 8))


def _op_rm(folder: Folder, args: list[str]) -> None:
    for rel in args:
        head, name = _split(rel)
        try:
            parent = walk(folder, head)
        except FileNotFoundError:
            continue  # nothing there to remove
        with parent:
            remove(parent, name)


def _op_tree(folder: Folder, args: list[str]) -> None:
    src, dst = args
    head, name = _split(dst)
    with walk(folder, head, create=True) as parent:
        copy_tree(src, parent, name)


def _op_sums(folder: Folder, args: list[str]) -> None:
    (rel,) = args
    with walk(folder, rel) as sub:
        write_sums(sub)


_OPS = {"mkdirs": _op_mkdirs, "put": _op_put, "rm": _op_rm, "tree": _op_tree, "sums": _op_sums}


def _relative(root: str, target: str) -> str:
    rel = os.path.relpath(os.path.abspath(target), os.path.abspath(root))
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        raise Refused(f"{target} is not inside {root}")
    return "" if rel == os.curdir else rel


def run(argv: list[str]) -> None:
    """Do one op (see the module docstring); raises on any refusal."""
    if len(argv) < 3 or argv[2] not in _OPS:
        raise Refused("usage: staging_writer ROOT TARGET {" + ",".join(_OPS) + "} ARGS...")
    root, target, op, *args = argv
    with Folder.open_root(root) as base, walk(base, _relative(root, target), create=True) as folder:
        _OPS[op](folder, args)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        run(argv)
    except (OSError, ValueError) as exc:
        where = argv[1] if len(argv) > 1 else "?"
        print(f"[install] REFUSED: staging step {' '.join(argv[2:3])!r} in {where}: {exc}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
