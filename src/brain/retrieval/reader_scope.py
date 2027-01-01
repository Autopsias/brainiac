"""The notes that a limited reader may see, for the search legs to take their places from.

Without a scope a leg ranks every note, and the gate after the search removes the
hidden ones: they have then taken the places. ``limited`` states the permitted
notes, and each leg looks only at these. The gate stays the security boundary.

A limited leg that cannot run raises ``ReaderScopeError``. It never gives hidden
notes, and never an empty list in place of an error.

The permitted notes are a list of one moment. Another process can raise a level or
add a note while the search runs, so each limited leg, and the end of the limit,
looks if the index and the level conflicts are still those of the lists; if not,
it raises too. A read transaction is no way: it keeps the reader on the old file and
does not stop the swap.
"""
from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import sqlite3
from pathlib import Path
from typing import Any, Callable, Collection, Generator, NamedTuple

from .. import classification as cls, config
from .fold_level import folding_for


class ReaderScopeError(RuntimeError):
    """A search leg could not run with the limit of the reader."""


class IndexRebuiltError(ReaderScopeError):
    """Another process swapped the index file; ``reopen`` opens the new one."""


class Scope(NamedTuple):
    """What the reader may see. A text piece has its own rowid, not that of its note."""

    notes: frozenset[int]  # notes.rowid
    pieces: frozenset[int]  # chunks.rowid, which is also the rowid of its vector
    state: tuple[Any, ...]  # of the index and the level conflicts, before the lists were read
    read_state: Callable[[], tuple[Any, ...]]
    index: Any  # the row numbers above mean nothing in another one


_scope: contextvars.ContextVar[Scope | None] = contextvars.ContextVar(
    "brain_reader_scope", default=None
)


def current() -> Scope | None:
    """The active limit, or None: then a leg looks at every note."""
    return _scope.get()


def refuse(exc: sqlite3.OperationalError, leg: str) -> None:
    """In a handler that gives an empty answer: raise instead when a limit is active."""
    if _scope.get() is not None:
        raise ReaderScopeError(f"the reader limit cannot run in {leg}: {exc}") from exc


@contextlib.contextmanager
def guarded(leg: str) -> Generator[None, None, None]:
    """Name the limit in each database error of a limited leg; else let it pass.

    A limited leg also raises when the notes are no longer those of the lists."""
    try:
        yield
        _same_state(leg)
    except sqlite3.OperationalError as exc:
        refuse(exc, leg)
        raise


def leg(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """``guarded`` for a method of an index service, on the index of the lists only."""
    def wrap(method: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(method)
        def run(service: Any, *args: Any, **kwargs: Any) -> Any:
            scope = _scope.get()
            if scope is not None and scope.index is not service._host:
                raise ReaderScopeError(f"the reader limit cannot run in {name}: it was made for another index")
            with guarded(name):
                return method(service, *args, **kwargs)
        return run
    return wrap


def still_holds(scope: Scope | None) -> bool:
    """Are the notes and their levels still those of the lists of ``scope``?"""
    if scope is None:  # the top level: nothing was hidden
        return True
    try:
        return scope.read_state() == scope.state
    except (ReaderScopeError, sqlite3.Error, OSError):
        return False


def _same_state(leg: str) -> None:
    scope = _scope.get()
    if scope is not None and scope.read_state() != scope.state:
        raise ReaderScopeError(
            f"the reader limit cannot run: the notes or their levels changed during {leg}")


def note_clause(column: str) -> tuple[str, tuple[str, ...]]:
    """``(SQL, parameters)`` that keep ``column`` inside the limit; empty without one.

    The plus stops SQLite from asking the word index once for each permitted note:
    3.9 s without it and 0.04 s with it, on the main vault."""
    scope = _scope.get()
    if scope is None:
        return "", ()
    return f"AND +{column} IN (SELECT value FROM json_each(?)) ", (json.dumps(list(scope.notes)),)


def permitted(rowids: Collection[int]) -> list[int]:
    """The note ``rowids`` inside the limit, in their order; all of them without one."""
    scope = _scope.get()
    return [rid for rid in rowids if scope is None or rid in scope.notes]


def file_id(path: Path) -> tuple[int, int] | None:
    """Which file ``path`` names now; a rebuild swaps it for another one."""
    try:
        found = path.stat()
    except FileNotFoundError:
        return None
    return found.st_dev, found.st_ino


def _conflict_files(core: Any) -> tuple[Any, ...]:
    """The files of the level conflicts; their place takes 17 ms to find, a look 0.01 ms."""
    if getattr(core, "role", config.ROLE_HOST) != config.ROLE_HOST:
        return ()  # as in _host_conflict_policy: only the host holds conflicts
    from ..runtime.tier_conflicts import conflict_journal_path, conflict_ledger_path

    return conflict_ledger_path(core.vault), conflict_journal_path(core.vault)


def _stamp(path: Any) -> tuple[int, ...] | None:
    try:
        found = path.stat()
    except FileNotFoundError:
        return None
    return found.st_ino, found.st_mtime_ns, found.st_size


def _scope_for(core: Any, max_tier: str) -> Scope | None:
    allowed = cls.ClassificationFilter(max_tier=max_tier)
    if max_tier == cls.TIERS[-1]:
        return None
    files = _conflict_files(core)

    def read_state() -> tuple[Any, ...]:
        conn = core.index.conn
        if conn.in_transaction:
            raise ReaderScopeError("the reader limit cannot run inside an unfinished write")
        # data_version counts the commits of others, total_changes our own writes.
        # A rebuild by another process swaps the file, which neither of them sees.
        # An earlier rebuild leaves this connection on the old file, lists and all.
        if getattr(core.index, "_opened_file", None) != file_id(core.index.db_path):
            raise IndexRebuiltError("the reader limit cannot run: the index was rebuilt")
        return (conn, conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0],
                *map(_stamp, files))

    try:
        state = read_state()  # before the lists: a change while they are read counts too
        conn = core.index.conn
        # Also a note that a level conflict raises and the index still calls visible.
        raised = set(core._core_retrieval_svc._floored_ids(max_tier))
        notes = frozenset(
            int(rowid) for rowid, note_id, level in conn.execute(
                "SELECT rowid, id, classification FROM notes")
            if allowed.allows(level) and note_id not in raised
        )
        pieces = frozenset(
            int(rowid) for rowid, note in conn.execute("SELECT rowid, note_rowid FROM chunks")
            if note in notes
        )
    except sqlite3.OperationalError as exc:
        raise ReaderScopeError(f"the reader limit cannot be made: {exc}") from exc
    return Scope(notes, pieces, state, read_state, core.index)


#: What the index remembers of names and texts, with the empty value of each.
_MEMORY: dict[str, Callable[[], Any]] = {
    "_identity_owner_cache": dict, "_title_phrase_match_cache": dict,
    "_literal_text_cache": dict, "_title_phrase_records_cache": lambda: None,
}


def rebuilt(index: Any) -> bool:
    """Did a rebuild replace the file that the open connection reads?"""
    try:
        return getattr(index, "_opened_file", None) != file_id(index.db_path)
    except OSError:
        return False


def forget(index: Any) -> None:
    """Drop what the index remembers of the notes: it can be older than another process's sync."""
    vars(index).update({name: empty() for name, empty in _MEMORY.items()},
                       _link_graph=None)


def reopen(index: Any) -> bool:
    """Open the file that a rebuild put in place, without what the old one gave.

    False while there is no such file: the old connection then still answers."""
    if file_id(index.db_path) is None:
        return False
    index.close()
    forget(index)
    return True


def refresh(index: Any) -> None:
    """Before a read: open a rebuilt index, and forget the names that a commit made old.

    A server keeps one index for its life, so others can change it at any time. Nothing
    happens inside a limited search, which checks its own state, or inside our own write."""
    conn = index._conn
    if _scope.get() is not None or (conn is not None and conn.in_transaction):
        return
    if conn is not None and rebuilt(index) and reopen(index):
        conn = None
    # data_version counts the commits of others, total_changes our own writes.
    seen = None if conn is None else (
        conn, conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0])
    if seen is None or getattr(index, "_seen_state", None) != seen:
        forget(index)
        index._seen_state = seen


def fresh(method: Callable[..., Any]) -> Callable[..., Any]:
    """``refresh`` the index of an index service before this read of it."""
    @functools.wraps(method)
    def run(service: Any, *args: Any, **kwargs: Any) -> Any:
        refresh(service._host)
        return method(service, *args, **kwargs)
    return run


@contextlib.contextmanager
def _own_memory(index: Any, scope: Scope | None) -> Generator[None, None, None]:
    """Let a limited search remember names of its own state only.

    The memory of the index can be older than the lists: another process may have
    given the row of a hidden note to a permitted one. It comes back unchanged after
    the limit. The next limited search keeps what this one read, if nothing changed."""
    if scope is None:
        yield
        return
    outside = {name: getattr(index, name) for name in _MEMORY}
    state, kept = getattr(index, "_limited_memory", (None, {}))
    if state != scope.state:
        kept = {name: empty() for name, empty in _MEMORY.items()}
    vars(index).update(kept)
    try:
        yield
    finally:
        index._limited_memory = (scope.state, {name: getattr(index, name) for name in _MEMORY})
        conn, writes = scope.state[:2]
        if index._conn is not conn or conn.total_changes != writes:
            # A sync of our own cleared the wrong memory: forget the old one too.
            outside = {name: empty() for name, empty in _MEMORY.items()}
        vars(index).update(outside)


@contextlib.contextmanager
def limited(core: Any, max_tier: str) -> Generator[None, None, None]:
    """Search as a reader limited to ``max_tier``; the top level has no limit.

    It states the level for the duplicate fold too, so there is one statement of it."""
    scope = _scope_for(core, max_tier)
    token = _scope.set(scope)
    try:
        with folding_for(max_tier), _own_memory(core.index, scope):
            yield
            with guarded("the search"):
                pass  # the text of the hits is read after the last leg: look once more
    finally:
        _scope.reset(token)
