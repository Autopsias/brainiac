"""The pure readers behind ``maintain_state_store`` (F104), moved below it.

``exceptions_verify`` checks a signed mount summary against the host-private
maintain state, and ``maintain_state_store`` moves into the ``brain.maintenance``
package (ADR-0016). Importing that package from the verifier would pull the whole
maintenance graph into the signed-state check. So the readers live here and take
the ``brain.config`` module as an argument: this file imports only a
standard-library leaf. ``maintain_state_store`` re-exports every name, and both callers run
the SAME code, so the verifier and the store can never read the state two ways.
"""
from __future__ import annotations

import datetime
import json
import os
import reprlib
from pathlib import Path
from typing import Any

from .regular_file import read_regular_text

# A real streak is a handful of runs; the cap keeps a forged count from bloating
# every notification line it is formatted into.
_MAX_COUNT = 1_000_000


def parse_day(value: Any) -> datetime.date | None:
    """``value`` as a date (an ISO string or a ``date``), or ``None``. Never raises."""
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def parse_count(value: Any) -> int | None:
    """``value`` as a streak counter in ``0.._MAX_COUNT``, or ``None``. Never raises."""
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):  # NaN is ValueError, inf OverflowError
        return None
    return count if 0 <= count <= _MAX_COUNT else None


def _show(value: Any) -> str:
    """A bounded, escaped one-line sketch of ``value`` for a defect line."""
    return reprlib.repr(value)[:40]


_FIELD_PARSERS = {
    "last_run": parse_day, "writer_busy_since": parse_day,
    "consecutive_failures": parse_count, "consecutive_skips": parse_count,
}


def sanitize(state: dict[str, Any], defects: list[str] | None = None) -> dict[str, Any]:
    """``state`` with every malformed branch field removed, so each reads as never-run /
    0 / absent and the other fields and branches stay as they were.

    A ``_``-prefixed key is a marker its own readers shape-check, left alone. A branch
    row that is not an object is dropped, except a bare ISO date (the old per-branch
    shape). Each drop adds one line to ``defects``: where, the value's type, and a
    bounded escaped repr of it, never the raw value (it came from a file a VM can write)."""
    defects = [] if defects is None else defects
    clean: dict[str, Any] = {}
    for branch, entry in state.items():
        where = _show(str(branch))
        if str(branch).startswith("_") or (
                not isinstance(entry, dict) and parse_day(entry) is not None):
            clean[branch] = entry
        elif not isinstance(entry, dict):
            defects.append(f"{where}: {type(entry).__name__} {_show(entry)}")
        else:
            clean[branch] = row = dict(entry)
            for field, parse in _FIELD_PARSERS.items():
                if field in row and parse(row[field]) is None:
                    value = row.pop(field)
                    defects.append(f"{where}.{field}: {type(value).__name__} {_show(value)}")
    return clean


def load(vault: str | os.PathLike[str] | None, cfg: Any,
         defects: list[str] | None = None) -> dict[str, Any]:
    """``maintain_state_store.load``, with ``cfg`` the ``brain.config`` module."""
    defects = [] if defects is None else defects
    try:
        path = cfg.maintain_state_private_path(vault)
    except cfg.HostPathUnsafe:
        return {}
    if not path.exists():
        path = cfg.maintain_state_path(vault)  # one-time carry-forward, see maintain_state_store
    try:
        state = json.loads(read_regular_text(path))
    except OSError:
        return {}
    except (ValueError, RecursionError):  # RecursionError: a forged, deeply nested file
        defects.append("the file: not valid JSON")
        return {}
    if not isinstance(state, dict):
        defects.append(f"the file: {type(state).__name__}, not a JSON object")
        return {}
    return sanitize(state, defects)


def parse_stamp(value: Any) -> datetime.datetime | None:
    """An ISO timestamp as an aware UTC datetime (a naive or date-only value
    reads as UTC), or ``None`` when it is missing or unparseable."""
    try:
        at = datetime.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)


def maintain_lock_holder_is_dead(existing: dict[str, Any]) -> bool:
    """True only when THIS host wrote the maintain lock and that pid is gone."""
    import socket as _socket

    pid = existing.get("pid")
    host = existing.get("host")
    if not isinstance(pid, int) or pid <= 0:
        return False  # pre-2026-08-18 lock, or malformed — let the timer rule
    if host != _socket.gethostname():
        return False  # another machine's pid number is not ours to interpret
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False  # alive, owned by another user
    except OSError:
        return False
    return False


def freshness_path(vault: str | os.PathLike[str] | None, cfg: Any) -> Path:
    p = cfg.maintain_state_private_path(vault)
    return p.with_name(p.name.replace("maintain-state-", "signed-freshness-", 1))


def freshness_record(vault: str | os.PathLike[str] | None, cfg: Any) -> dict[str, Any]:
    try:
        data = json.loads(freshness_path(vault, cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError, cfg.HostPathUnsafe):
        return {}
    return data if isinstance(data, dict) else {}


def last_signed_at(vault: str | os.PathLike[str] | None, kind: str,
                   cfg: Any) -> datetime.datetime | None:
    """``maintain_state_store.last_signed_at``, with ``cfg`` the ``brain.config`` module."""
    return parse_stamp(freshness_record(vault, cfg).get(kind))
