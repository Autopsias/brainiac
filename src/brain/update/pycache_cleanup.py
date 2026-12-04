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

from .._support.cos_pycache import (  # noqa: F401  (re-export: the finder doctor reads too)
    _PYCACHE_SUFFIXES as _PYCACHE_SUFFIXES, _is_orphan_cos_dir as _is_orphan_cos_dir,
    _site_packages_dirs as _site_packages_dirs,
    find_orphan_cos_pycache_dirs as find_orphan_cos_pycache_dirs,
)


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
