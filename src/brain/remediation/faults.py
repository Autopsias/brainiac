"""CARE-07 — name a routine fault and say what is safe to do next.

The hourly ``maintain`` umbrella catches anything its daily branch raises and
records one ``blocked`` item. Before this module that item always said "re-run
maintain after the underlying error is fixed", whatever the fault was, and a
search index that could no longer return notes was not reported at all.

This module only READS. It never changes a note, a label, the index or a
snapshot, and it never retries anything (owner decision 2026-12-14: report,
do not repair). It does two things:

* :func:`classify` names three faults by their exception (walking the cause
  chain): a damaged index, a missing or broken search model, a full disk.
  Each carries a registered feed key (``fault:*``) and one safe next step.
  Anything else returns ``None`` and keeps the generic item word for word.
* :func:`index_damage` inspects the index FILE through a single read-only
  SQLite transaction and says what is wrong with it: missing tables, missing
  vector backend metadata or unindexed chunk-to-vector associations, missing or
  diverged full-text rows, or failed full-text body/title/id lookups.

A missing or blank index file is NOT reported: the sync's own first-build
path (which predates this module) builds it, as it always did.
"""

from __future__ import annotations

import errno
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

INDEX_DAMAGED = "index-damaged"
MODEL_UNAVAILABLE = "model-unavailable"
DISK_FULL = "disk-full"

KEY_INDEX_DAMAGED = f"fault:{INDEX_DAMAGED}"
KEY_MODEL_UNAVAILABLE = f"fault:{MODEL_UNAVAILABLE}"
KEY_DISK_FULL = f"fault:{DISK_FULL}"

FAULT_KEYS: dict[str, str] = {
    INDEX_DAMAGED: KEY_INDEX_DAMAGED,
    MODEL_UNAVAILABLE: KEY_MODEL_UNAVAILABLE,
    DISK_FULL: KEY_DISK_FULL,
}

#: The one step for a damaged index. ``brain restore-index`` recovers from the
#: last clean snapshot in seconds; ``brain rebuild`` re-reads the notes and
#: writes only the index copy. Both are the person's own choice.
REBUILD_STEP = (
    "run `brain restore-index` (fast, seconds) or `brain rebuild` "
    "(full rebuild, can take hours; keep the computer on). Your notes are "
    "safe: the index is a copy built from them"
)

#: Approved, static owner-facing instructions keyed by registered fault key.
#: Rendered directly by ``brain alerts`` (host and VM) with zero private data.
ALERT_STEPS: dict[str, str] = {
    KEY_INDEX_DAMAGED: "the search index is damaged: " + REBUILD_STEP,
    KEY_MODEL_UNAVAILABLE: (
        "the search model is missing or damaged: run `brain warmup` "
        "to restore the search model"
    ),
    KEY_DISK_FULL: (
        "the disk is full: free some space; the next scheduled run "
        "picks up where this one stopped"
    ),
}

#: SQLite primary error codes (C API constants).
_SQLITE_PERM = 3
_SQLITE_BUSY = 5
_SQLITE_LOCKED = 6
_SQLITE_IOERR = 10
_SQLITE_CORRUPT = 11
_SQLITE_FULL = 13
_SQLITE_CANTOPEN = 14
_SQLITE_NOTADB = 26

_CORRUPT_CODES = frozenset({_SQLITE_CORRUPT, _SQLITE_NOTADB})
_OPERATIONAL_NON_DAMAGE_CODES = frozenset({
    _SQLITE_PERM, _SQLITE_BUSY, _SQLITE_LOCKED,
    _SQLITE_IOERR, _SQLITE_FULL, _SQLITE_CANTOPEN,
})

#: sqlite says these when the FILE is not a usable database. "locked" and
#: "busy" are deliberately absent: another writer is contention, not damage.
_DAMAGE_MARKERS = (
    "file is not a database", "malformed", "no such table",
    "file is encrypted", "database disk image is malformed",
)
_OPERATIONAL_NON_DAMAGE_MARKERS = (
    "locked", "busy", "unable to open", "disk is full",
    "no such module", "disk i/o error", "readonly database",
)
_FULL_MARKERS = ("database or disk is full",)
_FULL_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT})


@dataclass(frozen=True)
class Fault:
    cls: str
    detail: str
    #: The plain sentence ``brain alerts`` shows; always a safe step.
    next_action: str

    @property
    def key(self) -> str:
        return FAULT_KEYS[self.cls]


def _chain(exc: BaseException | None):
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _primary_sqlite_code(exc: BaseException) -> int | None:
    code = getattr(exc, "sqlite_errorcode", None)
    return (code & 0xFF) if isinstance(code, int) else None


def _is_full_error(exc: BaseException) -> bool:
    if isinstance(exc, OSError) and exc.errno in _FULL_ERRNOS:
        return True
    if isinstance(exc, sqlite3.DatabaseError):
        if _primary_sqlite_code(exc) == _SQLITE_FULL:
            return True
        if any(m in str(exc).lower() for m in _FULL_MARKERS):
            return True
    return False


def _is_damage_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = _primary_sqlite_code(exc)
    if code in _OPERATIONAL_NON_DAMAGE_CODES:
        return False
    if code in _CORRUPT_CODES:
        return True
    msg = str(exc).lower()
    if any(m in msg for m in _OPERATIONAL_NON_DAMAGE_MARKERS):
        return False
    return any(m in msg for m in _DAMAGE_MARKERS)


def classify(
    exc: BaseException,
    *,
    index_path: str | os.PathLike[str] | None = None,
) -> Fault | None:
    """The named fault behind ``exc``, or ``None``.

    A full disk anywhere in the cause chain wins. When ``index_path`` is
    supplied, an ``index-damaged`` classification is confirmed against that
    file via :func:`index_damage` so errors from unrelated databases or a
    blank first-install DB never trigger a false rebuild warning.
    """
    chain = list(_chain(exc))
    for e in chain:
        if _is_full_error(e):
            return Fault(DISK_FULL, f"{type(e).__name__}: {e}", ALERT_STEPS[KEY_DISK_FULL])
    for e in chain:
        name = type(e).__name__
        if name == "EmbedderUnavailable":
            return Fault(
                MODEL_UNAVAILABLE,
                f"{name}: {e}",
                ALERT_STEPS[KEY_MODEL_UNAVAILABLE],
            )
        if _is_damage_error(e):
            if index_path is not None and index_damage(index_path, deep=True) is None:
                return None
            return Fault(INDEX_DAMAGED, f"{name}: {e}", ALERT_STEPS[KEY_INDEX_DAMAGED])
    return None


def named(
    finding: str,
    exc: BaseException,
    retry_when: str,
    *,
    index_path: str | os.PathLike[str] | None = None,
) -> tuple[str, str]:
    """``(finding, retry_when)`` for a blocked item about ``exc``.

    Preserves the caller's ``retry_when`` so weekly branches never promise an
    hourly re-check.
    """
    fault = classify(exc, index_path=index_path)
    if fault is None:
        return finding, retry_when
    return f"{finding} ({fault.cls}): {fault.next_action}", retry_when


def attach_fault_key(
    item: dict,
    exc: BaseException | None = None,
    *,
    fault_key: str | None = None,
    index_path: str | os.PathLike[str] | None = None,
) -> dict:
    """Attach the registered ``fault_key`` onto a blocked item when known."""
    key = fault_key
    if key is None and exc is not None:
        fault = classify(exc, index_path=index_path)
        key = fault.key if fault is not None else None
    if key is not None:
        item["fault_key"] = key
    return item


def _item_key(item: dict) -> str | None:
    fkey = item.get("fault_key")
    if isinstance(fkey, str) and fkey.startswith("fault:"):
        return fkey
    finding = str(item.get("finding", ""))
    return next((FAULT_KEYS[c] for c in FAULT_KEYS if f"({c})" in finding), None)


def add_once(items: list[dict], item: dict) -> None:
    """Append ``item`` unless an earlier item already names the same fault:
    one fault seen by several branches is told to the person ONCE per run."""
    key = _item_key(item)
    if key and any(_item_key(i) == key for i in items):
        return
    items.append(item)


#: Every plain table ``index/_schema.py`` creates.
REQUIRED_TABLES = frozenset({"notes", "aliases", "notes_fts", "chunks", "meta"})
#: ``meta.vector_backend`` -> the table that backend stores vectors in
#: (``retrieval/vectors.py``); a sqlite-vec ``vec0`` table keeps its rows in
#: the ``_rowids`` shadow table, readable without loading the extension.
_VECTOR_TABLES = {
    "sqlite-vec": ("vec_index", "vec_index_rowids"),
    "brute-force": ("vec_blob", "vec_blob"),
}
#: Notes probed through the full-text index itself, spread over the rowids.
PROBE_NOTES = 5
_WORD_RE = re.compile(r"[0-9A-Za-zÀ-ÿ]{3,}")


def _fts_phrase(text: str) -> str:
    return '"' + text.replace('"', '""') + '"'


def _sample_term(title: str | None, body: str | None) -> str | None:
    for text in (body or "", title or ""):
        m = _WORD_RE.search(text)
        if m:
            return m.group(0)
    return None


def _check_vectors(conn: sqlite3.Connection, names: set[str]) -> str | None:
    chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    row = conn.execute("SELECT v FROM meta WHERE k='vector_backend'").fetchone()
    backend = row[0] if row and row[0] else ""
    if not backend:
        return "vector backend metadata is missing" if chunks > 0 else None
    tables = _VECTOR_TABLES.get(backend)
    if tables is None:
        return None
    if tables[0] not in names or tables[1] not in names:
        return f"the vector index ({tables[0]}) is missing"
    # Check per-chunk rowid association (not just aggregate counts).
    missing_vecs = conn.execute(
        f"SELECT count(*) FROM chunks c LEFT JOIN {tables[1]} v "  # nosec B608 — fixed names above
        "ON v.rowid = c.rowid WHERE v.rowid IS NULL"
    ).fetchone()[0]
    if missing_vecs:
        return f"{missing_vecs} passage(s) have no vector"
    return None


def _check_fts(conn: sqlite3.Connection) -> str | None:
    lost = conn.execute(
        "SELECT count(*) FROM notes n LEFT JOIN notes_fts f ON f.rowid = n.rowid "
        "WHERE f.rowid IS NULL OR f.id IS NOT n.id OR f.title IS NOT n.title "
        "OR f.body IS NOT n.body"
    ).fetchone()[0]
    if lost:
        return f"word search cannot find {lost} note(s)"
    total = conn.execute("SELECT count(*) FROM notes").fetchone()[0]
    step = max(1, total // PROBE_NOTES)
    rows = conn.execute(
        "SELECT rowid, id, title, body FROM notes "
        "WHERE id IS NOT NULL AND id != '' ORDER BY rowid"
    ).fetchall()[::step][:PROBE_NOTES]
    missed = 0
    for rowid, nid, title, body in rows:
        id_hit = conn.execute(
            "SELECT 1 FROM notes_fts WHERE notes_fts MATCH ? AND rowid = ?",
            (f"id : {_fts_phrase(str(nid))}", rowid),
        ).fetchone()
        if id_hit is None:
            missed += 1
            continue
        term = _sample_term(title, body)
        if term is not None:
            term_hit = conn.execute(
                "SELECT 1 FROM notes_fts WHERE notes_fts MATCH ? AND rowid = ?",
                (_fts_phrase(term), rowid),
            ).fetchone()
            if term_hit is None:
                missed += 1
    if missed:
        return f"word search cannot find {missed} sampled note(s)"
    return None


def _damage(conn: sqlite3.Connection, deep: bool) -> str | None:
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    if not names:
        return None                     # blank: the sync's first build
    missing = sorted(REQUIRED_TABLES - names)
    if missing:
        return "missing table(s): " + ", ".join(missing)
    vec_issue = _check_vectors(conn, names)
    if vec_issue is not None:
        return vec_issue
    fts_issue = _check_fts(conn)
    if fts_issue is not None:
        return fts_issue
    if deep:
        check = conn.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            return f"quick_check: {check[0] if check else '?'}"
    return None


_CORRUPT_FILE_MARKERS = (
    "file is not a database", "malformed", "database disk image is malformed",
)

_QUICK_CHECK_FILE_CORRUPT_MARKERS = (
    "*** in database",
    "on tree page",
    "tree page",
    "page ",
    "freelist",
    "pointer map",
    "multiple uses for byte",
    "unused bytes",
    "malformed",
    "file is not a database",
    "corrupt",
    "out of range",
    "fragmentation",
    "cell ",
)

_QUICK_CHECK_LOGICAL_MARKERS = (
    "constraint failed",
    "missing from index",
    "wrong # of entries in index",
    "non-unique entry in index",
)


def _quick_check_file_corruption(rows: list[tuple[object, ...]]) -> str | None:
    """Return a reason ONLY when ``PRAGMA quick_check`` reports file/page-level
    corruption, never for logical SQLite constraint or index mismatches."""
    if not rows:
        return "quick_check: empty"
    if len(rows) == 1 and rows[0] and rows[0][0] == "ok":
        return None
    lines = [str(r[0]) for r in rows if r and r[0] is not None]
    for line in lines:
        low = line.lower()
        if any(m in low for m in _QUICK_CHECK_LOGICAL_MARKERS):
            continue
        if any(m in low for m in _QUICK_CHECK_FILE_CORRUPT_MARKERS):
            return f"quick_check: {line}"
    return None


def _is_corrupt_file_error(exc: BaseException) -> bool:
    """True ONLY for I3/I4 file-level SQLite corruption (notadb / malformed)."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = _primary_sqlite_code(exc)
    if code in _OPERATIONAL_NON_DAMAGE_CODES:
        return False
    if code in _CORRUPT_CODES:
        return True
    msg = str(exc).lower()
    if any(m in msg for m in _OPERATIONAL_NON_DAMAGE_MARKERS):
        return False
    return any(m in msg for m in _CORRUPT_FILE_MARKERS)


def is_corrupt_index_file(db_path: str | os.PathLike[str]) -> str | None:
    """Return a reason string ONLY when ``db_path`` has I3/I4 file-level SQLite
    corruption (non-database bytes or malformed/truncated database pages).

    Returns ``None`` for healthy indexes, missing/0-byte files (I1/I2),
    operational errors (locked/busy/full), and logical/schema damage on an
    otherwise valid SQLite file (F1 full-text mismatch, V1 missing vector
    table, missing tables, SQLite constraint violations) so ONLY I3 and I4 are
    eligible for automatic repair.
    """
    path = Path(db_path)
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size == 0:
        return None
    try:
        conn = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro",
            uri=True,
            isolation_level=None,
        )
        try:
            conn.execute("BEGIN DEFERRED")
            try:
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
                checks = conn.execute("PRAGMA quick_check").fetchall()
                return _quick_check_file_corruption(checks)
            finally:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        if _is_corrupt_file_error(e):
            return f"{type(e).__name__}: {e}"
        return None


def index_damage(
    db_path: str | os.PathLike[str],
    *,
    deep: bool = False,
) -> str | None:
    """What is wrong with the index FILE, or ``None`` when nothing is found.

    Read-only inside one SQLite read transaction. ``deep`` adds
    ``PRAGMA quick_check``, which reads every page; the default checks the
    tables, vector backend metadata and chunk-to-vector associations, every
    note's full-text row, and sampled id + body/title full-text lookups.
    """
    path = Path(db_path)
    try:
        st = path.stat()
    except OSError:
        return None                     # first install, race, or unreadable
    if st.st_size == 0:
        return None
    try:
        # as_uri() escapes '#' and '?', so the probe opens THIS file
        conn = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro",
            uri=True,
            isolation_level=None,
        )
        try:
            conn.execute("BEGIN DEFERRED")
            try:
                return _damage(conn, deep)
            finally:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        if _is_damage_error(e):
            return f"{type(e).__name__}: {e}"
        return None
