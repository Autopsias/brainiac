"""Configure SQLite index connections."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

from .. import config
from ..retrieval.vectors import SqliteVecBackend
from ..retrieval.reader_scope import file_id

logger = logging.getLogger(__name__)


class IndexNotBuiltError(RuntimeError):
    """Raised when a read command opens a vault whose search index is not built."""

    error_code = "index_not_built"
    next_step = "brain sync"

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else None
        super().__init__(
            "search index is not built for this vault; run `brain sync` (or `brain rebuild`) first"
        )


def _sqlite_ro_uri(path: Path) -> str:
    """Build a percent-encoded SQLite read-only ``file:`` URI for *path*."""
    return path.resolve().as_uri() + "?mode=ro"


def _connect_ro_checked(path: Path) -> sqlite3.Connection:
    """Open *path* read-only and verify it has at least one table.

    Never creates *path* or its parent directory. Missing, 0-byte, or tableless
    files raise ``IndexNotBuiltError``. A file with tables (even if ``notes`` is
    missing) or corrupt bytes returns the read-only connection so the existing
    damaged-index path handles it.
    """
    try:
        st = path.stat()
    except FileNotFoundError:
        raise IndexNotBuiltError(path) from None
    if st.st_size == 0:
        raise IndexNotBuiltError(path)
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True)
    except sqlite3.OperationalError:
        try:
            st = path.stat()
        except FileNotFoundError:
            raise IndexNotBuiltError(path) from None
        if st.st_size == 0:
            raise IndexNotBuiltError(path) from None
        raise
    try:
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    except sqlite3.DatabaseError:
        return conn  # corrupt/unreadable DB keeps the existing damaged-index path
    if not names:
        conn.close()
        raise IndexNotBuiltError(path)
    return conn


def _load_vector_backend(index: Any, conn: sqlite3.Connection) -> None:
    if not isinstance(index.backend, SqliteVecBackend):
        return
    try:
        index.backend.load_into(conn)
    except Exception:  # fail-open: vector extension is optional; search falls back without it  # noqa: BLE001 — logs a warning and leaves search running without vectors
        logger.warning("vector backend failed to load; search runs without it", exc_info=True)
        pass


def _open_read_only(index: Any) -> sqlite3.Connection:
    path = Path(index.db_path)
    if path == Path(":memory:"):
        conn = sqlite3.connect(":memory:")
    elif getattr(index, "_require_built", False):
        conn = _connect_ro_checked(path)
    else:
        # mode=ro means SQLite cannot create the snapshot or a write journal/WAL.
        conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True)
    _load_vector_backend(index, conn)
    try:
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.DatabaseError:
        pass
    return conn


def open_read_only_checked(index: Any) -> sqlite3.Connection:
    """Pin *index* to checked read-only mode and open/verify its connection once."""
    index.read_only = True
    index._require_built = True
    return open_connection(index)


def _secure_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            config.secure_file_permissions(sidecar)


def _configure_writable_connection(
    conn: sqlite3.Connection, *, is_file_backed: bool
) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    # M-6: let a competing writer finish rather than failing immediately.
    conn.execute("PRAGMA busy_timeout=5000")
    # CC-01: rebuild/sync own one explicit BEGIN IMMEDIATE transaction. Driver
    # autocommit prevents an implicit DEFERRED transaction from bypassing the
    # busy handler during a lock upgrade.
    conn.isolation_level = None


def open_connection(index: Any) -> sqlite3.Connection:
    """Open the configured SQLite connection once."""
    if index._conn is not None:
        return index._conn
    if index.read_only:
        opened = file_id(index.db_path)  # first: a swap during the open then counts
        index._conn = _open_read_only(index)
        index._opened_file = opened
        return index._conn
    is_file_backed = index.db_path != Path(":memory:")
    if not is_file_backed:
        index._conn = sqlite3.connect(str(index.db_path))
        _load_vector_backend(index, index._conn)
        _configure_writable_connection(index._conn, is_file_backed=False)
        return index._conn
    from .activation import (
        activation_lock,
        reconcile_interrupted_activation_locked,
    )

    index.db_path.parent.mkdir(parents=True, exist_ok=True)
    with activation_lock(index.db_path):
        reconcile_interrupted_activation_locked(index.db_path)
        index._conn = sqlite3.connect(str(index.db_path))
        index._opened_file = file_id(index.db_path)  # under the lock: no swap between
        if index.db_path.exists():
            # The index contains bodies up to MNPI; filesystem posture is owner-only.
            config.secure_file_permissions(index.db_path)
        _load_vector_backend(index, index._conn)
        _configure_writable_connection(index._conn, is_file_backed=True)
        _secure_sidecars(index.db_path)
    return index._conn
