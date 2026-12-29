"""Small file steps of a rollback and of the signed-feed cache. Each one leaves a state that the next run can finish."""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable


def replace_file(src: Path, dst: Path) -> None:
    """Write ``dst`` as a new exclusive temp file and swap it in (Codex H3)."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=dst.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.unlink()
        shutil.copy2(src, tmp, follow_symlinks=False)
        os.replace(tmp, dst)
    finally:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()


def put_in_place(copy: Path, env_dir: Path) -> None:
    """The environment appears at once and complete, also on another disk. There the copy stays until ``discard``."""
    part = env_dir.with_name(env_dir.name + ".restoring")
    shutil.rmtree(part, ignore_errors=True)  # of an earlier try
    try:
        os.replace(copy, env_dir)
    except OSError:
        shutil.copytree(copy, part, symlinks=True)
        os.replace(part, env_dir)


def drop_aside(journal: dict[str, Any], env_dir: Path) -> None:
    """Remove the program that failed: only the folder that the journal names, and only beside the environment."""
    aside = Path(str(journal.get("moving_back") or ""))
    if aside.parent == env_dir.parent and aside.name.startswith(env_dir.name + ".failed-"):
        shutil.rmtree(aside, ignore_errors=True)


def clear_rotated_cache(cache_dir: Path) -> None:
    for name in ("timestamp.json", "snapshot.json", "targets.json"):
        p = cache_dir / name
        if p.is_symlink() or p.exists():
            p.unlink(missing_ok=True)


def finish_pending_root(cache_dir: Path, pending: Any, version: int, write: Callable[[Path, dict[str, Any]], None]) -> None:
    """Write the root files that a crash after the state left out. The chain check verifies them as always."""
    if not isinstance(pending, dict) or not version:
        return
    dest = cache_dir / "root-chain" / f"{version}.root.json"
    if not dest.exists() and not dest.is_symlink():
        write(dest, pending)
    write(cache_dir / "root.json", pending)
