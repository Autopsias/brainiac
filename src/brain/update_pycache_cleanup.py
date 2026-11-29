"""Remove orphan ``brain/cos/__pycache__`` directories left behind by pip#11835.

Upgrading an older COS-bearing ``brainiac-cli`` install to a COS-free build
removes tracked ``*.py`` files from site-packages while leaving compiled
``__pycache__`` directories on disk. Python treats a directory containing
only ``__pycache__`` as a namespace package, so ``find_spec("brain.cos")``
stays non-None until those leftover directories are pruned.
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


def prune_orphan_cos_pycache(brain_bin: Optional[Path]) -> list[str]:
    """Delete orphan ``site-packages/brain/cos/__pycache__`` leftovers safely."""
    removed: list[str] = []
    for cos_dir in find_orphan_cos_pycache_dirs(brain_bin):
        for item in sorted(cos_dir.rglob("*"), reverse=True):
            if item.is_symlink():
                continue
            if item.is_file() and item.parent.name == "__pycache__" and item.suffix in _PYCACHE_SUFFIXES:
                item.unlink(missing_ok=True)
            elif item.is_dir():
                try:
                    item.rmdir()
                except OSError:
                    pass
        try:
            cos_dir.rmdir()
            removed.append(str(cos_dir))
        except OSError:
            pass
    return removed
