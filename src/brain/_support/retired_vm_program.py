"""The compiled Linux program that releases up to 0.28.3 put in ``.brain/bin``.

It needed glibc 2.38; the Cowork VM is Ubuntu 22.04 (glibc 2.35), so it could not
start there. The ``.brain/brain`` launcher runs the staged source with ``python3``.
Only the names that Brainiac wrote are listed: the VM can write in this folder too.
"""
from __future__ import annotations

import contextlib
from pathlib import Path

from . import staging_writer

NAMES = ("brain-linux-aarch64", "brain-linux-aarch64.version",
         "brain-linux-x86_64", "brain-linux-x86_64.version", "SHA256SUMS")


#: ``vault`` and ``.brain``: the folders on the mount that the VM could swap for a link.
_LEVELS = 2


def leftovers(root: Path) -> list[Path]:
    """The old files below one ``.brain`` folder. A linked folder is never entered."""
    try:
        with (staging_writer.open_pinned(root, _LEVELS, create=False) as brain,
              brain.child("bin") as folder):
            return [root / "bin" / name for name in NAMES if folder.lstat(name) is not None]
    except OSError:  # no such folder, or a link (`Refused`)
        return []


def remove(root: Path) -> None:
    """Delete the old files, then the folder if nothing else is in it. What cannot be
    deleted stays, and ``brain doctor`` reports it. Every step goes through an open
    folder handle, so a link that the VM plants in between is not followed."""
    with (contextlib.suppress(OSError),
          staging_writer.open_pinned(root, _LEVELS, create=False) as brain):
        found = False
        with brain.child("bin") as folder:
            for name in NAMES:
                with contextlib.suppress(OSError):
                    folder.unlink(name)
                    found = True
        if found:
            brain.rmdir("bin")
