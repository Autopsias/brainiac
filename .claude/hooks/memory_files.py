#!/usr/bin/env python3
"""Session-memory file work for the session-start and pre-compact hooks.

The Cowork VM can write <vault>/.brain/ when the vault sits on its mount, so it
can plant a link or a FIFO at any name below it (security finding F7, CWE-59).
A shell `cat >`, `mv`, `mkdir -p`, `wc` or `>>` by path follows such a link: it
writes an owner file on the host, or copies one into the session context. Here
every folder below the vault is opened O_DIRECTORY|O_NOFOLLOW from the one above,
and every file is opened through that folder handle with O_NOFOLLOW|O_NONBLOCK
and used only when it is a regular file.

Standard library only, on purpose: the hooks must keep working when the brain
engine they report on is broken. .codex/hooks/memory_files.py is a link to
this file, as the Codex hooks are to their Claude twins.

  memory_files.py session-start <vault> <copy>  scaffold the files, rotate a handoff
                                                over 8 KB, copy the handoff to <copy>
  memory_files.py pre-compact <vault> <stamp>   keep one checkpoint marker at the
                                                handoff's end
A refusal prints one line on stdout (session-start) or stderr and exits 0.
"""
import errno
import os
import re
import secrets
import stat
import sys
import time

NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
BINARY = getattr(os, "O_BINARY", 0)
PINNED = bool(NOFOLLOW) and os.open in os.supports_dir_fd
DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW

SCAFFOLD = {
    "handoff.md": "<!-- Session handoff — live. Rewritten (not appended) at session end.\n"
                  "     Rotates to archive/ once this file exceeds ~8 KB. See\n"
                  "     docs/session-memory.md. Host-only; never indexed, never read by a VM. -->\n",
    "hot.md": "<!-- Hot queue — judgment calls awaiting the owner. One dated entry per\n"
              "     item; see docs/session-memory.md for the entry format. -->\n",
    "lessons.md": "<!-- Lessons — durable rules learned from experience. One dated entry per\n"
                  "     lesson with Why: / How to apply:. See docs/session-memory.md. -->\n",
}
ROTATE_OVER = 8000


class Refused(OSError):
    """A link, FIFO or plain file where a real folder or regular file belongs."""


class Dir:
    """A folder opened without following a link: a handle, or a path on Windows."""

    def __init__(self, path, fd):
        self.path, self.fd = path, fd

    def child(self, name, create):
        path = os.path.join(self.path, name)
        if not PINNED:
            # shortcut: Windows has no O_NOFOLLOW or dir_fd. A link swapped in
            # after this check is still followed (race).
            if os.path.islink(path):
                raise Refused(errno.ELOOP, "a link, not a folder; refused", path)
            if create:
                os.makedirs(path, exist_ok=True)
            return Dir(path, None)
        try:
            return Dir(path, os.open(name, DIR_FLAGS, dir_fd=self.fd))
        except FileNotFoundError:
            if not create:
                raise
        except OSError as exc:  # ELOOP or ENOTDIR: a link or a file at the name
            raise Refused(exc.errno, "not a real folder; refused", path) from None
        try:
            os.mkdir(name, 0o755, dir_fd=self.fd)
        except FileExistsError:
            pass
        try:
            return Dir(path, os.open(name, DIR_FLAGS, dir_fd=self.fd))
        except OSError as exc:
            raise Refused(exc.errno, "not a real folder; refused", path) from None

    def where(self, name):
        return name if self.fd is not None else os.path.join(self.path, name)

    def open_file(self, name, flags):
        """A regular file only; FileNotFoundError when it is missing."""
        path = os.path.join(self.path, name)
        if self.fd is None and os.path.islink(path):
            raise Refused(errno.ELOOP, "a link; refused", path)  # shortcut: same race as above
        try:
            fd = os.open(self.where(name), flags | NOFOLLOW | NONBLOCK | BINARY, 0o644,
                         dir_fd=self.fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise Refused(exc.errno, "a link; refused", path) from None
            raise
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise Refused(errno.EINVAL, "not a regular file; refused", path)
        return fd

    def create(self, name, data):
        """Create ``name``; False when anything (a link too) already holds it."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | BINARY
        try:
            fd = os.open(self.where(name), flags, 0o644, dir_fd=self.fd)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return True

    def read(self, name):
        fd = self.open_file(name, os.O_RDONLY)
        with os.fdopen(fd, "rb") as fh:
            return fh.read()

    def replace(self, name, data):
        tmp = f".{name}.tmp.{secrets.token_hex(6)}"
        if not self.create(tmp, data):
            raise FileExistsError(errno.EEXIST, "temp name taken", tmp)
        os.replace(self.where(tmp), self.where(name), src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)


def memory_dir(vault, create):
    """<vault>/.brain/memory, pinned below the vault (the folder the VM cannot rename)."""
    if create:
        os.makedirs(vault, exist_ok=True)
    root = Dir(vault, os.open(vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)) if PINNED else None)
    try:
        brain = root.child(".brain", create)
    finally:
        root.close()
    try:
        return brain.child("memory", create)
    finally:
        brain.close()


def _rotate(mem, size):
    if size <= ROTATE_OVER:
        return
    ts = time.strftime("%Y-%m-%dT%H%MZ", time.gmtime())
    archive = mem.child("archive", True)
    try:
        os.replace(mem.where("handoff.md"), archive.where(f"handoff-{ts}.md"),
                   src_dir_fd=mem.fd, dst_dir_fd=archive.fd)
    finally:
        archive.close()
    note = f"<!-- Session handoff — live. Rotated from archive/handoff-{ts}.md -->\n"
    mem.create("handoff.md", note.encode("utf-8"))


def session_start(vault, copy_path):
    mem = memory_dir(vault, True)
    try:
        mem.child("archive", True).close()
        for name, text in SCAFFOLD.items():
            mem.create(name, text.encode("utf-8"))
        fd = mem.open_file("handoff.md", os.O_RDONLY)
        try:
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        _rotate(mem, size)
        data = mem.read("handoff.md")
    finally:
        mem.close()
    with open(copy_path, "wb") as fh:  # our own mktemp file in the host temp folder
        fh.write(data)


def strip_checkpoints(data):
    """The awk filter pre-compact.sh used: drop each checkpoint line and the one
    blank line an older version wrote before it."""
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    out, held = [], False
    for line in lines:
        if b"<!-- pre-compact checkpoint " in line:
            held = False
        elif line == b"":
            if held:
                out.append(b"")
            held = True
        else:
            if held:
                out.append(b"")
                held = False
            out.append(line)
    if held:
        out.append(b"")
    return b"".join(x + b"\n" for x in out)


def pre_compact(vault, stamp):
    mem = memory_dir(vault, True)
    try:
        try:
            data = mem.read("handoff.md")
        except FileNotFoundError:
            return
        marker = (f"<!-- pre-compact checkpoint {stamp} - context was compacting; "
                  "in-flight state may be partial -->\n")
        mem.replace("handoff.md", strip_checkpoints(data) + marker.encode("utf-8"))
    finally:
        mem.close()


def one_line(text):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", text)


def main(argv):
    if len(argv) != 4 or argv[1] not in ("session-start", "pre-compact"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if argv[1] == "session-start":
            session_start(argv[2], argv[3])
        else:
            pre_compact(argv[2], argv[3])
    except OSError as exc:
        where = one_line(exc.filename if isinstance(exc.filename, str) else argv[2])
        line = (f"SESSION MEMORY REFUSED: {where}: {one_line(exc.strerror or str(exc))}. "
                "The handoff was not read or written; remove the item on the host.")
        print(line, file=sys.stdout if argv[1] == "session-start" else sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
