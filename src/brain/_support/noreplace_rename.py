"""Atomic no-clobber rename relative to open folder handles."""
from __future__ import annotations

import ctypes
import sys

_RENAME_EXCL_DARWIN = 0x00000004  # <sys/stdio.h> RENAME_EXCL
_RENAME_NOREPLACE_LINUX = 1       # <linux/fs.h> RENAME_NOREPLACE


def _load_noreplace_rename():
    """Return ``(fn, flag)`` for atomic no-clobber dir_fd rename, or ``None``."""
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None
    sym, flag = (
        ("renameatx_np", _RENAME_EXCL_DARWIN)
        if sys.platform == "darwin"
        else ("renameat2", _RENAME_NOREPLACE_LINUX)
    )
    fn = getattr(libc, sym, None)
    if fn is None:
        return None
    fn.argtypes = [
        ctypes.c_int, ctypes.c_char_p,
        ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
    ]
    fn.restype = ctypes.c_int
    return fn, flag
