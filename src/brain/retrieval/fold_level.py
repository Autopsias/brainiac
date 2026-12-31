"""The level of the reader for whom a search folds duplicate copies.

The ranker folds before the egress gate and takes no level. A reader who may not
see one copy must not get the two as one, so ``gated_read`` states the level here.
"""
from __future__ import annotations

import contextlib
import contextvars
from typing import Generator

_level: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "brain_fold_level", default=None
)


@contextlib.contextmanager
def folding_for(max_tier: str | None) -> Generator[None, None, None]:
    """Fold duplicates for a reader limited to ``max_tier``."""
    token = _level.set(max_tier)
    try:
        yield
    finally:
        _level.reset(token)


def current() -> str | None:
    """The stated level, or None: then the levels in the index decide alone."""
    return _level.get()
