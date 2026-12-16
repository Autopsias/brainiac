"""Which checkout is this machine's engine. A leaf of :mod:`brain.setup`:
provisioning and ``brain update`` both need it, so ``brain.update`` and
``brain.doctor`` re-export the names."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

CLAUDE_HOME_ENV_VAR = "BRAIN_CLAUDE_HOME"


def claude_home_default() -> Path:
    """The Claude Code config dir these verbs write to when no caller names one.

    Honours ``$BRAIN_CLAUDE_HOME`` so a caller that must NOT touch the real
    ``~/.claude`` redirects the BASE once and every site follows. Three sites
    in ``brain.update`` spelled ``Path.home() / ".claude"`` inline, and the
    update-flow tests drove all of them: they monkeypatch every other
    side-effecting step, so ``run_update`` placed real hook scripts into the
    owner's own ``~/.claude`` on every suite run. That looked harmless while
    the only script was one whose content never changed; the moment a SECOND
    hook shipped (2026-09-01) the same tests began depositing an UNTRACKED
    file into a tree ``gearbox deploy`` refuses to deploy over.

    An env var, not a patched function: a fixed call site is one call site,
    and the next one added would leak again.
    """
    override = os.environ.get(CLAUDE_HOME_ENV_VAR, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".claude"


def marketplace_install_location(claude_home: Path, name: str = "brainiac") -> Optional[Path]:
    """The one already-persisted authoritative pointer to the marketplace's
    on-disk checkout (RC1/RC3/RC4). ``~/.claude/plugins/known_marketplaces.json``
    is a FLAT dict keyed by marketplace name (verified on-machine: no
    "marketplaces" wrapper — same read as ``check_stale_name_plugins``), each
    value carrying an ``installLocation``. A directory-source marketplace (this
    machine: ``installLocation`` == the engine checkout) records the REAL path
    there, so reading it fixes three bugs at once: the hardcoded
    ``marketplaces/<name>`` guess that read a directory-source install as "not
    installed" (RC3), the ``__file__``-inference that mislocated ``repo_root``
    on a wheel install (RC1/RC4), and the ``~/brainiac`` engine-src fallback
    (RC1). Returns ``None`` when the file, the key, or the dir is absent —
    every caller keeps its own fallback."""
    try:
        known = json.loads((claude_home / "plugins" / "known_marketplaces.json")
                           .read_text(encoding="utf-8"))
    except Exception:  # fail-open: unreadable JSON reads as absent  # noqa: BLE001 — returns None so every caller keeps its own fallback
        return None
    if not isinstance(known, dict):
        return None
    entry = known.get(name)
    if not isinstance(entry, dict):
        return None
    loc = entry.get("installLocation")
    if not loc:
        return None
    p = Path(str(loc)).expanduser()
    return p if p.is_dir() else None


def _owned_by_current_uid(path: Path) -> bool:
    """True iff ``path`` is owned by the uid this process runs as.

    Windows has no uid model (``os.getuid`` does not exist there) — the
    directory-existence check above is the whole guard on that platform.
    An unreadable/vanished path fails closed (never owned).
    """
    if not hasattr(os, "getuid"):
        return True
    try:
        return os.stat(path).st_uid == os.getuid()
    except OSError:
        return False


def resolve_engine_source(
    *, explicit: Optional[str] = None, repo_root: Optional[Path] = None,
    claude_home: Optional[Path] = None,
) -> Optional[Path]:
    """Resolve the engine checkout to build/refresh against, in order (RC1):

    1. an explicit override (config / CLI flag),
    2. ``$BRAINIAC_ENGINE_SRC`` — only when it resolves to an EXISTING
       directory owned by the current uid (LOW-01 item 3); anything else is
       ignored (falls through to step 3+) rather than trusted blind, since
       this env var otherwise points the rest of ``brain update`` (pip
       install, dist rebuild) straight at whatever directory it names,
    3. an explicit ``repo_root`` (caller-supplied),
    4. the repo root this module ships from — but ONLY when it actually carries
       a ``pyproject.toml`` (a wheel install resolves this inside site-packages,
       which has none — the exact RC1 mis-resolution),
    5. the marketplace's ``installLocation`` (known_marketplaces.json), again
       pyproject-guarded — the one already-persisted pointer to the real
       checkout on a directory-source install,
    6. ``None`` — no checkout resolvable. The downstream gate then honestly
       skips dist-rebuild / workspace re-stage instead of pointing pip at a
       nonexistent ``~/brainiac`` (the deleted last-resort fallback).
    """
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("BRAINIAC_ENGINE_SRC")
    if env:
        candidate = Path(env).expanduser().resolve()
        if candidate.is_dir() and _owned_by_current_uid(candidate):
            print(f"BRAINIAC_ENGINE_SRC honoured: {candidate}", file=sys.stderr)
            return candidate
        # else: not a directory, or owned by someone else — ignore the
        # override rather than trust it, and fall through to the next
        # resolution step below instead of returning None outright.
    if repo_root is not None:
        return repo_root.resolve()
    from .. import __file__ as brain_file  # anchor on the package, not this file's depth

    inferred = Path(brain_file).resolve().parents[2]
    if (inferred / "pyproject.toml").exists():
        return inferred
    claude_home = claude_home or claude_home_default()
    loc = marketplace_install_location(claude_home)
    if loc and (loc / "pyproject.toml").exists():
        return loc
    return None
