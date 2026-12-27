"""Helpers shared by ``brain.alerts`` and its submodules.

A leaf module: the submodules import from here, never from the package.
"""

from __future__ import annotations

import datetime
import json
import os
import stat
from pathlib import Path
from typing import Any

CURRENT_FINDINGS_FILE = "current.json"
MAX_JSON_BYTES = 1 << 20


def _read_json(path: Path) -> Any:
    """The JSON in a plain file of at most 1 MiB, else None. A link is refused
    and a pipe never blocks: a VM can plant either on the mount."""
    try:
        if os.path.islink(path):  # Windows has no O_NOFOLLOW
            return None
        flags = os.O_RDONLY
        for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY", "O_CLOEXEC"):
            flags |= getattr(os, flag, 0)
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            with os.fdopen(fd, "rb", closefd=False) as fh:
                raw = fh.read(MAX_JSON_BYTES + 1)
        finally:
            os.close(fd)
        return None if len(raw) > MAX_JSON_BYTES else json.loads(raw.decode("utf-8"))
    except Exception:  # fail-open: missing or corrupt feed file reads as no data  # noqa: BLE001 — returns None, so the feed file reads as no data
        return None


def _date(value: Any) -> datetime.date | None:
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _alert(key: str, text: str, scope: str = "") -> dict[str, str]:
    return {"key": key, "text": text, "scope": scope}


def _running_version() -> str | None:
    """This engine's version, or None if it cannot be read.

    Kept to the import floor `brain alerts` promises: a module attribute
    read, no index, embedder, network or key."""
    try:
        from .._version import __version__

        return str(__version__) or None
    except Exception:  # noqa: BLE001 — an unreadable stamp must not break alerts
        return None
