"""Resolved-path containment, below every module that checks it.

``core`` checks draft and capture paths with it, and ``interview.note_excerpt``
checks a VM-nominated note path with it before note text goes into a model
prompt (F33). It lived in ``core._shared``; importing ``brain.core`` from
``interview`` would put the whole core graph behind a prompt helper and add an
import cycle (ADR-0016 prep, s12). Stdlib only. ``core._contained_in`` is this
same function.
"""
from __future__ import annotations

from pathlib import Path


def contained_in(target: Path, base: Path) -> bool:
    """True iff RESOLVED ``target`` is strictly inside RESOLVED ``base``.

    Uses Path.relative_to on resolved paths — never string-prefix checks
    (sibling-directory bypass, e.g. ``vault-x`` matching ``vault``). Resolving
    also follows symlinks, so a symlink inside the vault pointing outside it
    fails containment. Path.resolve() is non-strict, so a not-yet-existing
    target (draft-capture writes NEW files) resolves fine.
    """
    target = target.resolve()
    base = base.resolve()
    if target == base:
        return False
    try:
        target.relative_to(base)
    except ValueError:
        return False
    return True
