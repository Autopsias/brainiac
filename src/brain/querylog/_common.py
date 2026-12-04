"""Definitions the query-log facade and its replay engine share (a leaf)."""
from __future__ import annotations

from .. import config


VERSION = 1


class ReplayDataError(ValueError):
    """A capture file is not a valid S04 JSONL ledger."""


def _is_vm_role(role: str | None) -> bool:
    return str(role or "").strip().lower() == config.ROLE_VM
