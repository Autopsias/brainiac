"""One elapsed-time deadline per search call (owner decision 2026-11-27).

WHY. The desktop host cuts every MCP call at 60 s and the caller then gets
"Request timed out" with no results. A search with V variants runs V+1 rerank
passes one after another, and under machine load those passes, or the wait for
a model slot, pushed searches past 60 s (39 of 57 timeouts, count of
2026-11-17).

WHAT. ``started()`` opens a deadline (default 50 s, ``$BRAIN_SEARCH_DEADLINE_S``,
``0`` turns it off) for the search verb that wraps it. Past the deadline a rerank
pass is skipped, a running pass is waited for only until the deadline, and a
model-slot wait gives up and runs unguarded. The search then returns the order
it already has, marked not reranked, and ``hit()`` reports that it happened.
Outside ``started()`` nothing changes: maintenance and eval searches keep the
old behaviour.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import time
from typing import Generator

DEFAULT_SECONDS = 50.0


class _State:
    __slots__ = ("ends", "hit")

    def __init__(self, ends: float) -> None:
        self.ends = ends
        self.hit = False


_current: contextvars.ContextVar[_State | None] = contextvars.ContextVar(
    "brain_search_deadline", default=None
)


def configured_seconds() -> float:
    raw = os.environ.get("BRAIN_SEARCH_DEADLINE_S", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_SECONDS
    except ValueError:
        return DEFAULT_SECONDS
    return value if value >= 0 else DEFAULT_SECONDS


@contextlib.contextmanager
def started(seconds: float | None = None) -> Generator[_State | None, None, None]:
    total = configured_seconds() if seconds is None else seconds
    if total <= 0:
        yield None
        return
    state = _State(time.monotonic() + total)
    token = _current.set(state)
    try:
        yield state
    finally:
        _current.reset(token)


def remaining() -> float | None:
    """Seconds left, or None when no deadline is open in this context."""
    state = _current.get()
    return None if state is None else state.ends - time.monotonic()


def expired() -> bool:
    left = remaining()
    return left is not None and left <= 0


def mark_hit() -> None:
    state = _current.get()
    if state is not None:
        state.hit = True


def hit_report(state: _State | None) -> dict | None:
    """The output block for a search whose deadline fired, else None."""
    if state is None or not state.hit:
        return None
    return {
        "seconds": int(configured_seconds()),
        "hit": True,
        "note": (
            "the search ran past its deadline, so some or all of the "
            "re-ordering was skipped; the order is less sorted than usual"
        ),
    }
