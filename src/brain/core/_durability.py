"""Durable file primitives for the supersession transaction facade.

They live in ``brain.supersession.durability`` (below ``brain.core``); this
module keeps the old import path.
"""
from __future__ import annotations

from ..supersession.durability import (
    SupersedeNotDurable as SupersedeNotDurable,
    _fsync_dir_strict as _fsync_dir_strict,
    _mkdir_durable as _mkdir_durable,
    _open_dir_at as _open_dir_at,
    _open_dir_pinned as _open_dir_pinned,
    _require_durable_replace as _require_durable_replace,
    _write_atomic_durable as _write_atomic_durable,
    _write_note_durable as _write_note_durable,
)
