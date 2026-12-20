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

import datetime
import json
import math
import os
import re
import stat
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
# Bounded grace for an actively held host writer lock before treating as stuck.
BUSY_GRACE_SECONDS = BUSY_ALERT_SKIPS * 3600
# Two readings of the boot time from one boot differ by clock adjustments only.
SAME_BOOT_SLACK = 120
# Maximum clock skew allowed when corroborating mounted vs host timestamps.
CLOCK_SKEW_SLACK = 120
# A record from further in the future than this is not a reading of this clock.
FUTURE_SLACK = 300
_WIN_TASK_NOT_FOUND_HRESULTS = frozenset({0x80070002, 0x80070003, 0x8004130B})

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
    known: list[tuple[float, Any]] = [
        (t, s) for t, s in (registered, success) if t is not None
    ]
    if not known:
        return None
    anchor, stamp = max(known, key=lambda r: r[0])
    if awake_seconds_since(anchor, now=now, clocks=clocks, stamp=stamp) >= OVERDUE_AWAKE_SECONDS:
        return "overdue"
    return "ready" if success[0] is not None else "pending-first-run"


def _windows_system_binary(name: str) -> str | None:
    """Resolve a Windows System32 executable without consulting CWD or PATH."""
    sys_root = (os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "").strip()
    if not sys_root or not os.path.isabs(sys_root) or ".." in Path(sys_root).parts:
        return None
    if os.name == "nt" and not re.match(r"^[A-Za-z]:[\\/]", sys_root):
        return None
    root_path = Path(sys_root)
    candidate = root_path / "System32" / name
    try:
        if root_path.is_symlink() or (root_path / "System32").is_symlink():
            return None
        info = os.lstat(candidate)
    except OSError:
        return None
    return str(candidate) if stat.S_ISREG(info.st_mode) else None


def _dir_off_all_mounts(directory: Path, vault: Path, cfg: Any, *, what: str) -> bool:
    """True when ``directory`` is not a symlink and overlaps no registered VM-visible root."""
    try:
        if directory.is_symlink():
            return False
        resolved = cfg.proven_off_all_mounts(directory, vault, what=what)
        return not any(resolved in root.parents for root in cfg.all_registered_vm_visible_roots(vault))
    except (OSError, cfg.HostPathUnsafe):
        return False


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


def _path_present_fail_closed(path: Path) -> bool:
    """True unless lstat proves the path is absent (never hides PermissionError)."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def job_installed(vault: Path) -> bool:
    """Is a scheduled job for this vault on this computer? macOS: its plist
    exists. Linux: its systemd user timer file exists (the name this host
    derives, never one a record chooses). Windows: Task Scheduler lists the
    task the installer recorded. Other systems register no job, so records
    copied with a vault mean nothing."""
    if sys.platform == "darwin":
        from .. import config
        return _path_present_fail_closed(config.nightly_plist_path(vault))
    if sys.platform.startswith("linux"):
        from .. import config
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
        return _path_present_fail_closed(
            base / "systemd" / "user"
            / f"brainiac-nightly-{config.vault_slug8(vault)}.timer")
    if sys.platform != "win32":
        return False
    from .. import config
    reg = _read_json(Path(vault) / ".brain" / REGISTRATION_FILE)
    # Ask only for the name this host derives for this vault, never for a name
    # the record chooses. Resolve schtasks.exe strictly under System32.
    name = "brain-daily-brief-" + config.vault_slug8(vault)
    schtasks_bin = _windows_system_binary("schtasks.exe")
    if (not isinstance(reg, dict) or reg.get("label") != name or not schtasks_bin
            or not _dir_off_all_mounts(Path(schtasks_bin).parent, vault, config, what="System32")):
        return True  # cannot tell: keep the alert (rule: never hide a dead job)
    try:
        probe = subprocess.run([schtasks_bin, "/Query", "/TN", name, "/HRESULT"],
                               capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    if probe.returncode == 0:
        return True
    return (probe.returncode & 0xFFFFFFFF) not in _WIN_TASK_NOT_FOUND_HRESULTS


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


def _parse_iso_epoch(value: Any) -> float | None:
    """Parse an ISO-8601 timestamp string to UTC epoch seconds, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key: {k}")
        out[k] = v
    return out


def _reject_json_const(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _read_plain_json(path: Path, max_bytes: int = 65536) -> dict[str, Any] | None:
    """Read a small regular JSON object via a single no-follow non-blocking open."""
    try:
        if path.is_symlink():
            return None
    except OSError:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)
    try:
        data = json.loads(raw, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_json_const)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _pid_is_alive(pid: int) -> bool | None:
    """True if POSIX pid is alive, False if dead, None on Windows/unknown."""
    if sys.platform == "win32" or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _flock_is_held(path: Path) -> bool | None:
    """Non-blocking POSIX flock probe: True if another process holds the lock."""
    if sys.platform == "win32":
        return None
    import fcntl
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def writer_lock_pid_alive(
    vault: Path, *, now: float | None = None,
) -> tuple[bool, int | None, str]:
    """Verify host-private writer lock by PID liveness and flock, not bare existence.

    Returns ``(active_within_grace, pid, status_code)``.
    """
    from .. import config

    now = time.time() if now is None else now
    try:
        lock_path = config.writer_lock_path(vault)
    except config.HostPathUnsafe:
        return False, None, "unsafe_lock_path"
    if not _dir_off_all_mounts(lock_path.parent, vault, config, what="host lock dir"):
        return False, None, "unsafe_lock_path"
    if not lock_path.exists():
        return False, None, "absent"
    data = _read_plain_json(lock_path)
    if data is None:
        return False, None, "malformed"
    raw_pid = data.get("pid")
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 0:
        return False, None, "missing_pid"
    alive = _pid_is_alive(raw_pid)
    if alive is not True:
        return False, raw_pid, "dead_pid"
    held = _flock_is_held(lock_path)
    if held is not True:
        return False, raw_pid, "unlocked_stale"
    started = _number(data.get("started")) or _parse_iso_epoch(data.get("started_at"))
    if started is None or started <= 0:
        return False, raw_pid, "missing_timestamp"
    if started > now + FUTURE_SLACK:
        return False, raw_pid, "future_timestamp"
    if now - started >= BUSY_GRACE_SECONDS:
        return False, raw_pid, "grace_exceeded"
    return True, raw_pid, "active"


def _valid_epoch(value: Any, now: float, label: str, anomalies: list[str]) -> float | None:
    epoch = _number(value) if not isinstance(value, str) else _parse_iso_epoch(value)
    if epoch is None or epoch <= 0:
        anomalies.append(f"{label}_missing")
        return None
    if epoch > now + FUTURE_SLACK:
        anomalies.append(f"{label}_future")
        return None
    return epoch


def _collect_care_completion(
    vault: Path, slug: str, now: float, cfg: Any, anomalies: list[str],
) -> list[tuple[float, Any, str]]:
    care_dir = cfg.app_data_base() / "autonomous-care"
    if not _dir_off_all_mounts(care_dir, vault, cfg, what="autonomous-care dir"):
        anomalies.append("host_app_data_overlaps_vault")
        return []
    care_comp = care_dir / f"completion-{slug}.json"
    if not care_comp.exists():
        return []
    doc = _read_plain_json(care_comp)
    if doc is None:
        anomalies.append("host_completion_malformed")
        return []
    st = doc.get("status")
    rc = doc.get("exit_code")
    failed = (isinstance(st, str) and st.strip().lower() in ("failed", "error")) or (
        isinstance(rc, int) and not isinstance(rc, bool) and rc != 0
    )
    if failed:
        if "last_completed_epoch" not in doc:
            return []
        ep = _valid_epoch(doc.get("last_completed_epoch"), now, "host_completion", anomalies)
        return [(ep, doc.get("last_completed_awake_clock"), "host_care_completion")] if ep is not None else []
    raw = doc.get("finished_epoch") if "finished_epoch" in doc else doc.get("started_epoch")
    ep = _valid_epoch(raw, now, "host_completion", anomalies)
    return [(ep, doc.get("awake_clock"), "host_care_completion")] if ep is not None else []


def _collect_private_maintain_evidence(
    priv_state: Path, now: float, anomalies: list[str],
) -> list[tuple[float, Any, str]]:
    candidates: list[tuple[float, Any, str]] = []
    fresh_path = priv_state.with_name(
        priv_state.name.replace("maintain-state-", "signed-freshness-", 1))
    if fresh_path.exists():
        fdoc = _read_plain_json(fresh_path)
        if fdoc is None:
            anomalies.append("host_freshness_malformed")
        else:
            for val in fdoc.values():
                ep = _valid_epoch(val, now, "host_freshness", anomalies)
                if ep is not None:
                    candidates.append((ep, None, "host_signed_freshness"))
    if not priv_state.exists():
        return candidates
    sdoc = _read_plain_json(priv_state)
    if sdoc is None:
        anomalies.append("host_maintain_state_malformed")
        return candidates
    raw_ep = _parse_iso_epoch(sdoc.get("updated_at")) or _number(sdoc.get("finished_epoch"))
    if raw_ep is not None:
        ep = _valid_epoch(raw_ep, now, "host_maintain_state", anomalies)
        if ep is not None:
            candidates.append((ep, None, "host_maintain_state"))
    elif any(isinstance(v, dict) and v.get("last_run") for v in sdoc.values()):
        try:
            ep = _valid_epoch(os.lstat(priv_state).st_mtime, now, "host_maintain_state", anomalies)
            if ep is not None:
                candidates.append((ep, None, "host_maintain_state_mtime"))
        except OSError:
            pass
    return candidates


def host_completion_evidence(
    vault: Path, *, now: float | None = None,
) -> tuple[float | None, Any, str | None, list[str]]:
    """Read host-owned completion timestamps off-mount; never trust mounted files.

    Returns ``(best_epoch, awake_clock, source_name, anomalies)``.
    """
    from .. import config

    now = time.time() if now is None else now
    slug = config.vault_slug8(vault)
    anomalies: list[str] = []
    candidates = _collect_care_completion(vault, slug, now, config, anomalies)
    try:
        priv_state = config.maintain_state_private_path(vault)
    except config.HostPathUnsafe:
        priv_state = None
    if priv_state is not None:
        if _dir_off_all_mounts(priv_state.parent, vault, config, what="maintain state store"):
            candidates.extend(_collect_private_maintain_evidence(priv_state, now, anomalies))
        else:
            anomalies.append("host_private_base_unsafe")
    if not candidates:
        return None, None, None, anomalies
    best = max(candidates, key=lambda item: item[0])
    return best[0], best[1], best[2], anomalies


def mounted_timestamp_anomalies(
    vault: Path, *, now: float | None = None, host_epoch: float | None = None,
) -> list[str]:
    """Inspect mounted scheduler files as untrusted observations for anomalies."""
    now = time.time() if now is None else now
    state_dir = Path(vault) / ".brain"
    anomalies: list[str] = []

    reg_path = state_dir / REGISTRATION_FILE
    if reg_path.exists():
        reg = _read_plain_json(reg_path)
        if reg is None:
            anomalies.append("mounted_registration_malformed")
        else:
            _valid_epoch(reg.get("registered_epoch"), now, "mounted_registration", anomalies)

    succ_path = state_dir / SUCCESS_FILE
    if succ_path.exists():
        succ = _read_plain_json(succ_path)
        if succ is None:
            anomalies.append("mounted_success_malformed")
        else:
            ep = _valid_epoch(succ.get("started_epoch"), now, "mounted_success", anomalies)
            if ep is not None and (host_epoch is None or ep > host_epoch + CLOCK_SKEW_SLACK):
                anomalies.append("mounted_success_uncorroborated")

    busy_path = state_dir / BUSY_FILE
    if busy_path.exists():
        busy = _read_plain_json(busy_path)
        if busy is None:
            anomalies.append("mounted_busy_malformed")
        else:
            _valid_epoch(busy.get("epoch"), now, "mounted_busy", anomalies)
    return anomalies
