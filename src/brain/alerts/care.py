"""One warning, shown only when the background job is KNOWN to have stopped.

Checked when someone looks (``brain status``, ``brain exceptions``, search and
dossier), never stored: the job itself writes the attention page, so a job
that stopped leaves an old page that still reads healthy.

Only positive evidence counts. Anything missing, unreadable or unknown is
silent, so no warning does NOT prove the job runs. ``brain alerts`` keeps the
wider checks.
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any

from . import scheduled

WARNING = ("Background care has stopped, so files added since then may not be "
           "searchable yet. Search still works on what was already indexed. "
           "To fix it, ask your assistant to re-run Brainiac setup.")


def stopped_warning(vault: str | Path | None, *, role: str = "host") -> str | None:
    """``WARNING`` when the job is known to have stopped, else None. Never
    raises: a failing check must leave the caller's reply unchanged."""
    try:
        if vault and role == "host" and _known_stopped(Path(vault)):
            return WARNING
    except Exception:  # noqa: BLE001 — a broken check must never break a search
        pass
    return None


def _clock_jump_conflict(record: dict[str, Any] | None, measured: tuple[float, float]) -> bool:
    """True when a saved ``awake_clock.awake`` shows <2h of real awake time on
    this boot (e.g. wall clock jumped forward), or is negative/malformed.
    A restart resets ``awake_now`` below ``saved_awake`` and is NOT a conflict:
    post-restart overdue checks rely on ``awake_now``."""
    stamp = (record or {}).get("awake_clock")
    if not isinstance(stamp, dict):
        return False
    saved_awake = scheduled._number(stamp.get("awake"))
    if saved_awake is None:
        return False
    if saved_awake < 0:
        return True
    awake_now, _ = measured
    return awake_now >= saved_awake and (awake_now - saved_awake) < scheduled.OVERDUE_AWAKE_SECONDS


def _known_stopped(vault: Path) -> bool:
    measured = scheduled._system_clocks()
    if measured is None:  # no awake clock (Windows): sleep looks like a stop
        return False
    now, state = time.time(), vault / ".brain"
    registered = _load(state / scheduled.REGISTRATION_FILE)
    success = _load(state / scheduled.SUCCESS_FILE)
    if registered is None or not _usable(registered["registered_epoch"], now):
        return False
    if success is not None and not _usable(success["started_epoch"], now):
        return False
    if _clock_jump_conflict(registered, measured) or _clock_jump_conflict(success, measured):
        return False
    if not scheduled.scheduled_run_alerts(
            vault, "", now=now, clocks=lambda: measured,
            job_installed=lambda: scheduled.job_installed(vault)):
        return False
    # Lock before feed/busy: a run writes its records, then drops its lock.
    if _running_now(vault):
        return False
    from .._support.maintain_state_read import parse_stamp
    from . import CURRENT_FINDINGS_FILE

    # Re-read busy/success after the lock check so a run that finished during
    # the check is observed, not missed.
    busy = _load(state / scheduled.BUSY_FILE) or {}
    success_after = _load(state / scheduled.SUCCESS_FILE) or success
    if _clock_jump_conflict(success_after, measured):
        return False
    # Nor may a run have ENDED in the last 2 hours of use. The success record
    # counts from the START, so a long run looks overdue the moment it ends.
    # The feed covers a run started by hand, the busy record a run that found
    # another writer at work.
    feed = _load(state / "notify-sent" / CURRENT_FINDINGS_FILE) or {}
    stamps = [parse_stamp((success_after or {}).get("finished_at")),
              parse_stamp(feed.get("generated_at"))]
    ended = [s.timestamp() if s else None for s in stamps]
    ended.append(scheduled._number(busy.get("epoch")))
    return all(scheduled.awake_seconds_since(at, now=now, clocks=lambda: measured)
               >= scheduled.OVERDUE_AWAKE_SECONDS for at in ended if at is not None)


def _load(path: Path) -> dict[str, Any] | None:
    """The JSON object in ``path``, or None when the file is truly absent.
    Raises on anything else: an unreadable record proves nothing. Only a plain
    file is opened, so a pipe in its place cannot block a search."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"{path.name} is not a plain file")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return data


def _usable(value: Any, now: float) -> bool:
    at = scheduled._number(value)
    return at is not None and 0 < at <= now + scheduled.FUTURE_SLACK


def _running_now(vault: Path) -> bool:
    """A run holds ``maintain.lock`` from start to end (a first index can take
    hours). Only a lock whose process is proven dead counts as not running."""
    from .. import config
    from .._support.maintain_state_read import maintain_lock_holder_is_dead

    held = _load(config.maintain_lock_path(vault))
    return held is not None and not maintain_lock_holder_is_dead(held)
