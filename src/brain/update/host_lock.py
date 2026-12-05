"""One engine venv per host, so one update at a time: two `pip install` runs into
it at once leave a mixed package that does not import (0.22.3, 2026-12-04)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

from ..lock import WriterLockBusy, writer_lock

UPDATE_LOCK_FILENAME = "update.lock"
#: A full update (install, VM staging, doctor) of the other holder fits in this.
UPDATE_LOCK_WAIT_SECONDS = 1800.0


def run_exclusive(brainiac_home: Path, flow: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run ``flow`` holding the host update lock; wait for another holder.

    Re-entrant, so the hourly auto-update (which already holds it) passes through.
    """
    for wait in (0.0, UPDATE_LOCK_WAIT_SECONDS):
        try:
            with writer_lock(brainiac_home / UPDATE_LOCK_FILENAME, verb="update", timeout=wait):
                return flow()
        except WriterLockBusy as exc:
            if exc.verb != "update":
                raise  # some other lock, taken inside the flow
            holder = exc.holder.get("pid")
            if not wait:
                print(f"brain update: another update is running (pid={holder}) — waiting up to "
                      f"{UPDATE_LOCK_WAIT_SECONDS / 60:.0f} min", file=sys.stderr, flush=True)
    return {
        "ok": False, "steps": {}, "before_after": [], "residual_human_steps": [],
        "notes": f"another update (pid={holder}) still holds the engine — nothing was "
                 "changed; run `brain update` again when it ends.",
    }
