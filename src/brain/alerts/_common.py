"""Helpers shared by ``brain.alerts`` and its submodules.

A leaf module: the submodules import from here, never from the package.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

CURRENT_FINDINGS_FILE = "current.json"


def _read_json(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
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
