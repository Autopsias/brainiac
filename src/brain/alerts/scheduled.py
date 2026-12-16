"""Has this vault's scheduled maintenance job ever succeeded?

Small records in ``<vault>/.brain/``:

* ``scheduled-registration.json`` — written by the installer
  (``install-brief-mac.sh`` / ``install-brief-windows.ps1``) when it
  registers the job; the setup step adds the awake clock reading;
* ``scheduled-last-success.json`` — written by the job runner
  (``brain-brief.sh`` / the Windows task) only after a run whose indexing
  completed (``results.indexing`` in the engine's JSON). It holds the START
  time of that run and the engine's awake clock reading;
* ``scheduled-last-busy.json`` — written by the runner when the engine
  skipped because another writer held the vault.

Without them a vault whose job never ran stayed silent: no
``maintain-state.json`` reads as "nothing ever ran, nothing to say". This check
is independent of the job itself, so a job that cannot start still shows up at
the next ``brain alerts``.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from ._common import _alert, _read_json

REGISTRATION_FILE = "scheduled-registration.json"
SUCCESS_FILE = "scheduled-last-success.json"
BUSY_FILE = "scheduled-last-busy.json"

# The job fires at load and hourly. Two hours of use with no success means it
# is not running, or every run fails.
OVERDUE_AWAKE_SECONDS = 2 * 3600
# The existing writer-busy alert fires at this many consecutive skips
# (AGENTS.md section 6). Below it, a recent busy skip proves the job is alive.
BUSY_ALERT_SKIPS = 6
BUSY_RECENT_SECONDS = 70 * 60
# Two readings of the boot time from one boot differ by clock adjustments only.
SAME_BOOT_SLACK = 120
# A record from further in the future than this is not a reading of this clock.
FUTURE_SLACK = 300

# (seconds awake since boot, seconds since boot including sleep), or None.
Clocks = Callable[[], "tuple[float, float] | None"]


def _system_clocks() -> tuple[float, float] | None:
    if sys.platform == "darwin":
        awake, total = "CLOCK_UPTIME_RAW", "CLOCK_MONOTONIC_RAW"
    elif sys.platform.startswith("linux"):
        awake, total = "CLOCK_MONOTONIC", "CLOCK_BOOTTIME"
    else:
        return None
    try:
        return (time.clock_gettime(getattr(time, awake)),
                time.clock_gettime(getattr(time, total)))
    except (AttributeError, OSError):
        return None


def clock_stamp(*, now: float | None = None,
                clocks: Clocks | None = None) -> dict[str, float] | None:
    """The boot time and the awake clock now, for a record to compare later.
    None where no awake clock exists (Windows)."""
    now = time.time() if now is None else now
    measured = (clocks or _system_clocks)()
    if measured is None:
        return None
    awake_since_boot, since_boot = measured
    return {"boot_epoch": round(now - since_boot, 3), "awake": round(awake_since_boot, 3)}


def awake_seconds_since(epoch: float, *, now: float | None = None,
                        clocks: Clocks | None = None,
                        stamp: Any = None) -> float:
    """How long this computer was awake since ``epoch``.

    With a ``stamp`` (``clock_stamp()`` taken at ``epoch``) from this boot the
    answer is exact. Otherwise it is a lower bound: time between ``epoch`` and
    boot counts as asleep, and awake time after boot before ``epoch`` is
    subtracted at its maximum. The bound can be late, never early."""
    now = time.time() if now is None else now
    wall = max(0.0, now - epoch)
    measured = (clocks or _system_clocks)()
    if measured is None:
        # shortcut: no awake clock (Windows) counts wall time, so a long sleep
        # can raise the alert; read the Windows idle log if that proves noisy.
        return wall
    awake_since_boot, since_boot = measured
    boot_at = now - since_boot
    if isinstance(stamp, dict):
        boot, awake = _number(stamp.get("boot_epoch")), _number(stamp.get("awake"))
        if (boot is not None and awake is not None
                and abs(boot - boot_at) <= SAME_BOOT_SLACK and 0 <= awake <= awake_since_boot):
            return min(wall, awake_since_boot - awake)
    if epoch <= boot_at:
        return min(wall, awake_since_boot)
    return max(0.0, min(wall, awake_since_boot - (epoch - boot_at)))


def _number(value: Any) -> float | None:
    """A finite number from a record, else None. The records sit in the vault,
    which other writers can reach: a bad one must not stop the alerts."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _record(path: Path, key: str, now: float) -> tuple[float | None, Any]:
    data = _read_json(path)
    data = data if isinstance(data, dict) else {}
    value = _number(data.get(key))
    if value is None or value > now + FUTURE_SLACK:
        return None, None
    return value, data.get("awake_clock")


def _registration(state_dir: Path, now: float) -> tuple[float | None, Any]:
    """An unusable registration record counts as very old, so a job that never
    succeeded still raises the alert."""
    path = state_dir / REGISTRATION_FILE
    found = _record(path, "registered_epoch", now)
    if found[0] is None and path.exists():
        return 0.0, None
    return found


def counted_success(vault: Path, now: float | None = None) -> tuple[float | None, Any]:
    """The last success, if it counts: it must have started at or after the
    current registration. A success from an earlier install, or copied with
    the vault, is not this job's. The same rule runs in brain-brief.sh, the
    Windows task and register_tasks.care_state."""
    state_dir = Path(vault) / ".brain"
    now = time.time() if now is None else now
    registered, _ = _registration(state_dir, now)
    success = _record(state_dir / SUCCESS_FILE, "started_epoch", now)
    if success[0] is None or (registered is not None and success[0] < registered):
        return None, None
    return success


def scheduled_state(vault: Path, *, now: float | None = None,
                    clocks: Clocks | None = None) -> str | None:
    """``ready``, ``pending-first-run``, ``overdue``, or None (no job registered
    for this vault by an installer that writes the record)."""
    state_dir = Path(vault) / ".brain"
    now = time.time() if now is None else now
    registered = _registration(state_dir, now)
    success = counted_success(vault, now)
    known = [r for r in (registered, success) if r[0] is not None]
    if not known:
        return None
    anchor, stamp = max(known, key=lambda r: r[0])
    if awake_seconds_since(anchor, now=now, clocks=clocks, stamp=stamp) >= OVERDUE_AWAKE_SECONDS:
        return "overdue"
    return "ready" if success[0] is not None else "pending-first-run"


def _busy_but_alive(vault: Path, now: float) -> bool:
    """The last attempt was a recent writer-busy skip, below the count where
    the writer-busy alert takes over. A job that stops running loses this
    within 70 minutes, so it never hides a dead job for long."""
    data = _read_json(Path(vault) / ".brain" / BUSY_FILE)
    if not isinstance(data, dict):
        return False
    at, skips = _number(data.get("epoch")), _number(data.get("consecutive_skips"))
    if at is None or skips is None:
        return False
    success, _ = counted_success(vault, now)
    if success is not None and at <= success:
        return False
    return 0 <= now - at < BUSY_RECENT_SECONDS and 0 < skips < BUSY_ALERT_SKIPS


def job_installed(vault: Path) -> bool:
    """Is a scheduled job for this vault on this computer? macOS: its plist
    exists. Linux: its systemd user timer file exists (the name this host
    derives, never one a record chooses). Windows: Task Scheduler lists the
    task the installer recorded. Other systems register no job, so records
    copied with a vault mean nothing."""
    if sys.platform == "darwin":
        from .. import config
        return config.nightly_plist_path(vault).exists()
    if sys.platform.startswith("linux"):
        from .. import config
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        return (base / "systemd" / "user"
                / f"brainiac-nightly-{config.vault_slug8(vault)}.timer").exists()
    if sys.platform != "win32":
        return False
    from .. import config
    reg = _read_json(Path(vault) / ".brain" / REGISTRATION_FILE)
    # Ask only for the name this host derives for this vault, never for a name
    # the record chooses.
    name = "brain-daily-brief-" + config.vault_slug8(vault)
    if not isinstance(reg, dict) or reg.get("label") != name or not shutil.which("schtasks"):
        return True  # cannot tell: keep the alert (rule: never hide a dead job)
    try:
        probe = subprocess.run(["schtasks", "/Query", "/TN", name],
                               capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    return probe.returncode == 0


def _fix_text() -> str:
    logs = r"%USERPROFILE%\.brain\logs" if sys.platform == "win32" else "~/.brain/logs"
    return ("To fix it, ask your assistant to re-run Brainiac setup "
            "(`brain init --full --apply`). If it still fails, the newest "
            f"brief-*.log in {logs} says why")


def scheduled_run_alerts(vault: Path, name: str, *, now: float | None = None,
                         clocks: Clocks | None = None,
                         job_installed: bool | Callable[[], bool] = True,
                         ) -> list[dict[str, str]]:
    """One alert when the job has not succeeded in two hours of use since it
    was registered or last succeeded. A job that is not installed (removed on
    purpose) stays quiet; ``job_installed`` may be a callable, asked only when
    the job is overdue."""
    now = time.time() if now is None else now
    if scheduled_state(vault, now=now, clocks=clocks) != "overdue":
        return []
    if _busy_but_alive(vault, now):
        return []
    if not (job_installed() if callable(job_installed) else job_installed):
        return []
    if counted_success(vault, now)[0] is not None:
        return [_alert("maintain:overdue",
                       "background maintenance has not succeeded in over 2 hours "
                       "of use. " + _fix_text(), name)]
    return [_alert("maintain:never-ran",
                   "background maintenance was set up but has never completed a "
                   "run in over 2 hours of use. " + _fix_text(), name)]
