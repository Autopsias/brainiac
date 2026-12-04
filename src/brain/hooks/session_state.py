"""The guard's registry location and its per-session state directory.

A leaf: ``session_hook.install`` prunes this state and ``guard_settings`` reports
on it, so it lives below both. Each re-exports the names it already offered.
"""
from __future__ import annotations

import time
from pathlib import Path

from .session_hook_settings import managed_programs
from .session_hook_spec import GUARD_SCRIPT


def registry_path() -> str:
    """The absolute host workspace registry, or ``""``.

    **A LOCATION, NOT AN ANSWER — and that distinction is the whole fix**
    (s06 round 5). Round 4 pinned the resolved VAULT here, which failed twice:

    * the resolver it used, ``config.vault_root()``, reads ``$BRAIN_VAULT``
      first, and committed project settings define a session's environment.
      Measured: ``install()`` under ``BRAIN_VAULT=<attacker dir>`` wrote that
      directory into the pin and reported success. ``brain update`` re-runs the
      installer, so the poisoned pin returned on every update.
    * it pinned ONE vault per machine while the design registers many (four on
      the reference host), so the last install answered for all of them.

    ``~/.brainiac/workspaces.json`` is host-owned, already shipped, and already
    read by :mod:`brain.setup.workspaces` and :mod:`brain.doctor.wiring`. Pinning its
    PATH lets the guard resolve the right vault per invocation, from state no
    repository can write, and asks the environment nothing.

    ``Path.home()`` deliberately, NOT ``$BRAINIAC_HOME``: an env var naming the
    registry would reintroduce exactly the bug this closes. ``$HOME`` remains
    the stated ceiling, shared with :func:`engine_path`.
    """
    return str(Path.home() / ".brainiac" / "workspaces.json")


# How long a session's accumulated vault set is kept. A Claude Code session id
# outlives the session itself only as this one file, so the window is about
# resumed sessions, not about security: an entry older than this cannot belong
# to a conversation anyone is still holding.
SESSION_STATE_TTL_DAYS = 30


def pinned_registry() -> Path | None:
    """The registry the INSTALLED guard actually reads, from its own pin.

    Read the FILE, never recompute the path (s06 round 8). Both the pin writer and
    :func:`registry_path` derive from ``Path.home()``, so comparing them to each
    other compares one expression with itself: a pin written under a different
    home, or edited by hand, passes every check while the guard resolves vaults
    from a registry nobody writes any more. The pin's CONTENT is the only
    statement of what the shell will do.
    """
    for program in managed_programs(None, GUARD_SCRIPT):
        try:
            named = program.with_suffix(".registry").read_text(
                encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if named.startswith(("/", "\\\\")) or (
            len(named) >= 3 and named[0].isalpha() and named[1] == ":" and named[2] in ("\\", "/")
        ):
            return Path(named)
    return None


def session_state_dir() -> Path:
    """Where the guard accumulates one file per session id.

    Derived from the registry pin's CONTENT when there is one, because that is
    what the shell derives it from; :func:`registry_path` is the fallback for a
    host with no guard installed yet.
    """
    pinned = pinned_registry()
    return (pinned or Path(registry_path())).parent / "egress-sessions"


def prune_session_state(ttl_days: int = SESSION_STATE_TTL_DAYS) -> int:
    """Delete session files older than ``ttl_days``. Returns how many went.

    Called from `session_hook.install()`, which is also what `brain update` re-runs, so the
    directory is bounded by the ordinary update cadence and needs no scheduled
    task of its own. Failure is never fatal: this is housekeeping for a control
    that already works, and an unwritable state directory is reported by the
    doctor row in `guard_settings` rather than raised here.
    """
    directory = session_state_dir()
    cutoff = time.time() - ttl_days * 86400
    gone = 0
    try:
        entries = list(directory.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                entry.unlink()
                gone += 1
        except OSError:                              # pragma: no cover - rare
            continue
    return gone
