"""Where a claimed deliverable waits, and where one that cannot be imported is kept (SEC-07).

One rule: a claimed deliverable leaves a machine-owned folder only when its
import succeeds, and its level and project are read only from the path of that
folder::

    inbox/_processing/_deliverables/<fresh>/<level>/<project or .none>/<name>
    inbox/_held/<level>/<project or _none>/<fresh>/<name>

``pipeline_files`` makes every move, each one into a fresh ``mkdtemp`` folder, so
it can never replace a file. A claim waits for the next run while its modification
time is zero (``release``); a claim with another time belongs to a run that works
on it, or that was killed. No automatic step reads ``_held``.
"""
from __future__ import annotations

import contextlib
import os
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from .. import classification as CLS
from . import pipeline_common as common

CLAIMS_DIRNAME = "_deliverables"
HELD_DIRNAME = "_held"
#: Never a real project: the drop lane and the absorb driver skip dot names.
_NO_PROJECT = ".none"
#: The fresh folder of an archive member. Its archive's depth, budget and parent are
#: not on disk, so no later run may retry it: an interrupted one is held.
MEMBER_PREFIX = "member-"
#: The fresh folder of a new try of a scan. Its level is computed, not declared by the owner.
RETRY_PREFIX = "retry-"


class Origin(NamedTuple):
    level: str
    project: str | None


def claims_root(inbox: Path) -> Path:
    return inbox / common.PROCESSING_DIRNAME / CLAIMS_DIRNAME


def claim_folder(fresh: Path, level: str, project: str | None) -> Path:
    return fresh / CLS.normalize(level) / (project or _NO_PROJECT)


def origin_of(path: Path) -> Origin | None:
    """The level and project in the path of a claim, or ``None`` for any other file."""
    parts = path.parts[-6:-1]
    if (len(parts) == 5 and parts[:2] == (common.PROCESSING_DIRNAME, CLAIMS_DIRNAME)
            and parts[3] in CLS.TIERS):
        return Origin(parts[3], None if parts[4] == _NO_PROJECT else parts[4])
    return None


def is_member(path: Path) -> bool:
    return origin_of(path) is not None and path.parts[-4].startswith(MEMBER_PREFIX)


def is_retry(path: Path) -> bool:
    return origin_of(path) is not None and path.parts[-4].startswith(RETRY_PREFIX)


def claim_fields(path: Path) -> dict[str, str]:
    """Which claim a run report entry is about: the name of its fresh folder."""
    return {"claim": path.parts[-4]} if origin_of(path) is not None else {}


def release(claimed: Path) -> None:
    """Let the next run try this claim again from its own folder."""
    set_time(claimed, 0)


def set_time(path: Path, when: float) -> None:
    with contextlib.suppress(OSError):  # then the 15-minute sweep releases it
        os.utime(path, (when, when), follow_symlinks=os.utime not in os.supports_follow_symlinks)


def is_released(path: Path, st: os.stat_result) -> bool:
    return st.st_mtime == 0 and origin_of(path) is not None


def held_fields(claimed: Path, held: Path | None) -> dict[str, str]:
    """What a run report says about a held file; nothing for any other file."""
    origin = origin_of(claimed)
    if held is None or origin is None:
        return {}
    kept = "/".join(("inbox", *held.parts[-5:]))
    drop = "/".join(("inbox/_deliverables", *([origin.project] if origin.project else [])))
    remedy = (
        f"The file is kept at `{kept}`, and nothing retries it. Fix the cause. The file had "
        f"level {origin.level}. Before you drop it, check the `.classification` file that applies "
        f"in `{drop}/` (its own, else the one in `inbox/_deliverables/`). If it says less than "
        f"{origin.level}, raise it to {origin.level}. Never change one to a lower level. No such "
        f"file means MNPI, which is safe. Then drop the file again into `{drop}/`.")
    if is_member(claimed):
        remedy += (" This file came from inside an archive, and the files after it may not be "
                   "imported: drop the same archive again too (an unchanged archive imports "
                   "all its files).")
    return {"held": kept, "remedy": remedy}


def _real_dirs(folder: Path) -> list[Path]:
    try:
        return sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:  # gone since it was listed, or never made
        return []


def _fresh_dirs(inbox: Path) -> list[Path]:
    root = claims_root(inbox)
    return [] if any(p.is_symlink() for p in (root, *root.parents[:2])) else _real_dirs(root)


def folders(inbox: Path) -> Iterator[Path]:
    """Every folder that can hold a claim."""
    for fresh in _fresh_dirs(inbox):
        for level in _real_dirs(fresh):
            if level.name in CLS.TIERS:
                yield from _real_dirs(level)


def waiting(inbox: Path) -> dict[Path, str | None]:
    """The released claims, each mapped to its project, as ``drop_lane.scan`` maps a drop."""
    found: dict[Path, str | None] = {}
    for folder in folders(inbox):
        with contextlib.suppress(OSError):  # another run took it since it was listed
            for path in folder.iterdir():
                st = path.lstat()
                origin = origin_of(path)
                if origin and stat.S_ISREG(st.st_mode) and is_released(path, st):
                    found[path] = origin.project
    return found


def tidy(inbox: Path) -> None:
    """Remove the empty folders that finished claims left. ``rmdir`` keeps any with a file."""
    for fresh in _fresh_dirs(inbox):
        with contextlib.suppress(OSError):
            if time.time() - fresh.lstat().st_mtime < common.STALE_PROCESSING_SECONDS:
                continue
            levels = _real_dirs(fresh)
            for folder in (*(p for level in levels for p in _real_dirs(level)), *levels, fresh):
                folder.rmdir()
