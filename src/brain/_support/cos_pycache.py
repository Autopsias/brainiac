"""Find orphan ``brain/cos/__pycache__`` directories left behind by pip#11835.

Read-only half of ``update_pycache_cleanup``: ``brain doctor`` reports what it
finds and ``brain update`` prunes it. It sits here, below both, because the
``doctor`` and ``update`` packages (ADR-0016) would otherwise import each
other (ADR-0016 prep, s12). Stdlib only; ``update_pycache_cleanup`` re-exports
every name.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

_PYCACHE_SUFFIXES = frozenset({".pyc", ".pyo"})


def _site_packages_dirs(brain_bin: Optional[Path]) -> list[Path]:
    """Return existing non-symlink site-packages dirs for ``brain_bin``."""
    if brain_bin is None or not brain_bin.exists():
        return []
    roots = {brain_bin.parent.parent, brain_bin.resolve().parent.parent}
    seen: set[Path] = set()
    out: list[Path] = []
    for root in sorted(roots):
        if not root.exists():
            continue
        candidates = list((root / "lib").glob("*/site-packages"))
        windows = root / "Lib" / "site-packages"
        if windows.is_dir():
            candidates.append(windows)
        for sp in candidates:
            if not sp.is_dir() or sp.is_symlink():
                continue
            resolved = sp.resolve()
            if resolved not in seen:
                seen.add(resolved)
                out.append(resolved)
    return out


def _is_orphan_cos_dir(cos_dir: Path) -> bool:
    """True when ``cos_dir`` holds only bytecode/empty subdirs and no source or symlinks."""
    if not cos_dir.is_dir() or cos_dir.is_symlink():
        return False
    for item in cos_dir.rglob("*"):
        if item.is_symlink():
            return False
        if item.is_dir():
            continue
        if item.parent.name == "__pycache__" and item.suffix in _PYCACHE_SUFFIXES:
            continue
        return False
    return True


def find_orphan_cos_pycache_dirs(brain_bin: Optional[Path]) -> list[Path]:
    """Return orphan ``site-packages/brain/cos`` directories left by pip#11835."""
    found: list[Path] = []
    for sp in _site_packages_dirs(brain_bin):
        cos_dir = sp / "brain" / "cos"
        if _is_orphan_cos_dir(cos_dir):
            found.append(cos_dir)
    return found
