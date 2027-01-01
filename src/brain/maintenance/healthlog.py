"""Health-metrics history: append, rotate, sparse metrics, and reads (OBS-01)."""
from __future__ import annotations

import contextlib
import datetime
import fnmatch
import hashlib
import itertools as itertools
import json
import logging as logging
import re as re
import shlex as shlex
from pathlib import Path
from typing import Any
import os
import stat
import time
import uuid


# ---------------------------------------------------------------------------
# OBS-01 — health-metrics history (health-history.jsonl). Every ``maintain``
# run appends ONE record (schema below) so trend questions ("worse than last
# week?") have something to answer from instead of amnesia. HARDENED
# corrections applied throughout (see s02 context bundle):
#   1. time-based (7-CALENDAR-DAY) baseline for high-frequency metrics, never
#      "last 7 records" (that's ~7 hours on an hourly cadence); sparse weekly
#      metrics (golden_score, synthesis_cost_usd) compare against the
#      trailing non-null observation regardless of window.
#   2. ONE final immutable append per run, built from a single run-context
#      object (``results``) that a later branch (s07's golden-eval fold) can
#      still fold into via ``results["golden"] = {...}`` before this append —
#      never a JSONL line rewrite.
#   3. concurrency-safe append+rotation under a DEDICATED short-lived lock
#      (the coarse 2h maintain-lock can legitimately let two runs overlap);
#      monotonically-named archive segments; every record carries a unique
#      ``run_id`` the reader dedups on, tolerating one trailing partial line.
#   4. every new maintain-state marker this session touches is ``_``-prefixed
#      (core.py:1973-1977 treats a bare key as a due-branch name); cost is
#      metered from the structured usage stream only.
#   5. a PER-METRIC daily-bucket reducer (never one generic "representative")
#      so a single-hour blocked/latency spike survives bucketing.
# ---------------------------------------------------------------------------
DEFAULT_HEALTH_HISTORY_MAX_BYTES = 1_000_000
HEALTH_HISTORY_LOCK_STALE_SECONDS = 30.0
# Fix [6]: bound the archive re-read + add retention pruning. 14 days
# comfortably covers health_trend's 7-day trailing baseline plus a weekly
# sparse-metric (golden_score/synthesis_cost_usd) lookback; retention is a
# much longer, separate knob (mirrors scripts/brain-synthesis.sh's
# `find -mtime +N -delete` posture for its own out-json captures).
DEFAULT_HEALTH_HISTORY_READ_WINDOW_DAYS = 14
DEFAULT_HEALTH_ARCHIVE_RETENTION_DAYS = 90


def new_health_run_id() -> str:
    """A short, unique-enough id stamped on every health-history record so a
    reader merging the live file + rotated archives can dedup instead of
    double-counting a record two racing writers might otherwise both see."""

    return f"{int(time.time() * 1000):x}-{uuid.uuid4().hex[:8]}"


def pending_file_state(path: Path, root: Path) -> str | None:
    """The one counting rule for the quarantine, held and duplicate folders.

    ``"pending"`` waits for the owner; ``"resolved"`` is under a ``_resolved*/``
    folder; ``None`` is not content (a folder, a hidden file, a note about a file).
    """
    name = path.name
    if (not path.is_file() or name.startswith(".") or name == "DISPOSITION.md"
            or name.endswith((".reason.txt", ".RESOLVED.txt"))):
        return None
    folders = path.relative_to(root).parts[:-1]
    return "resolved" if any(p.startswith("_resolved") for p in folders) else "pending"


def _count_files(dir_path: Path) -> int:
    """Recursive PENDING file count under ``dir_path``; 0 if it does not exist."""
    if not dir_path.is_dir():
        return 0
    return sum(pending_file_state(p, dir_path) == "pending" for p in dir_path.rglob("*"))


def _acquire_health_history_lock(
    lock_path: Path, *, stale_after: float = HEALTH_HISTORY_LOCK_STALE_SECONDS,
    deadline: float = 2 * HEALTH_HISTORY_LOCK_STALE_SECONDS,
) -> None:
    """Best-effort exclusive lock scoped ONLY to the tiny append+rotate
    critical section (correction 3) — deliberately separate from
    ``BrainCore._acquire_maintain_lock``: that lock's 2h auto-break lets two
    ``maintain`` runs overlap by design, so append/rotation needs its own
    much-shorter-lived lock or two overlapping runs could both decide to
    rotate onto the same archive name. Blocks briefly (busy-wait), self-heals
    a lock older than ``stale_after`` (a crash mid-critical-section), and
    never blocks indefinitely: the VM can write here, so an entry no holder
    makes (dated ahead, a link, a FIFO) is broken at once, and a lock that stays
    fresh past ``deadline`` seconds raises ``TimeoutError`` (an ``OSError``)."""
    from ..ingest.pipeline_files import pinned_parent

    give_up = time.monotonic() + deadline
    with pinned_parent(lock_path, 1) as (ref, dir_fd):
        while True:
            try:
                fd = os.open(ref, os.O_CREAT | os.O_EXCL | os.O_WRONLY, dir_fd=dir_fd)
                os.write(fd, str(time.time()).encode("ascii"))
                os.close(fd)
                return
            except FileExistsError:
                if time.monotonic() > give_up:
                    raise TimeoutError(f"{lock_path.name}: lock still held after {deadline:g}s") from None
                try:
                    st = os.stat(ref, dir_fd=dir_fd, follow_symlinks=False)
                    # One second of slack for clock granularity on a live holder's lock.
                    live = stat.S_ISREG(st.st_mode) and -1.0 <= time.time() - st.st_mtime <= stale_after
                except OSError:
                    live = False
                if not live:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(ref, dir_fd=dir_fd)
                    continue
                time.sleep(0.05)


def _release_health_history_lock(lock_path: Path) -> None:
    from ..ingest.pipeline_files import pinned_parent

    with (contextlib.suppress(FileNotFoundError),
          pinned_parent(lock_path, 1, create=False) as (ref, dir_fd)):
        os.unlink(ref, dir_fd=dir_fd)


def _rotate_health_history(path: Path, archive_dir: Path) -> str:
    """Move the current file to a MONOTONICALLY-NAMED, create-exclusive
    archive segment — never overwrites an existing segment even if two
    rotations somehow land in the same millisecond. A linked archive folder,
    or a linked folder above it, raises ``OSError``."""
    from ..ingest.pipeline_files import pinned_parent

    for attempt in range(1000):
        stamp = f"{int(time.time() * 1000):x}-{attempt:03d}"
        dest = archive_dir / f"health-history-{stamp}.jsonl"
        with pinned_parent(path, 1) as (src, src_fd), pinned_parent(dest, 2) as (ref, dest_fd):
            try:
                os.close(os.open(ref, os.O_CREAT | os.O_EXCL | os.O_WRONLY, dir_fd=dest_fd))
            except FileExistsError:
                continue
            os.replace(src, ref, src_dir_fd=src_fd, dst_dir_fd=dest_fd)
        return str(dest)
    raise RuntimeError("could not allocate a unique health-history archive segment")


def _prune_old_files(dir_path: Path, pattern: str, retention_days: int) -> None:
    """Delete files under ``dir_path`` matching ``pattern`` whose mtime is
    older than ``retention_days``. Best-effort: a file that vanishes mid-scan
    or resists deletion is skipped, never raised, and so is the whole folder when
    it, or the folder above it, is a link (the VM can plant one). Mirrors
    ``scripts/brain-synthesis.sh``'s ``find -mtime +N -delete`` posture. One
    shared implementation for the two near-identical mtime pruners this
    session added — the health-archive and the notify-marker cleanups (review
    finding [8])."""
    from ..ingest.pipeline_files import pinned_parent

    if not dir_path.is_dir():
        return
    cutoff = time.time() - retention_days * 86400.0
    try:
        with pinned_parent(dir_path / pattern, 2, create=False) as (_, dir_fd):
            if dir_fd is None:
                names = os.listdir(dir_path)
            else:  # the pin can be search-only, so list through a readable handle on it
                listing = os.open(".", os.O_RDONLY, dir_fd=dir_fd)
                try:
                    names = os.listdir(listing)
                finally:
                    os.close(listing)
            for name in fnmatch.filter(names, pattern):
                ref = dir_path / name if dir_fd is None else name
                with contextlib.suppress(OSError):
                    if os.stat(ref, dir_fd=dir_fd, follow_symlinks=False).st_mtime < cutoff:
                        os.unlink(ref, dir_fd=dir_fd)
    except OSError as exc:
        _log.warning("[health] %s not pruned: %s", dir_path, exc)


def _prune_health_archive(archive_dir: Path, retention_days: int) -> None:
    """Delete rotated ``health-history-*.jsonl`` segments older than
    ``retention_days`` (fix [6] retention companion)."""
    _prune_old_files(archive_dir, "health-history-*.jsonl", retention_days)


def append_health_record(
    vault: Path, record: dict[str, Any], *, max_bytes: int | None = None,
    archive_retention_days: int | None = None,
) -> dict[str, Any]:
    """Append ONE JSONL record under the dedicated health-history lock,
    rotating to an archive segment first if the live file would cross
    ``max_bytes`` (~1MB default, env-overridable). Never raises past a
    caller — a health-history write failure is reported by the caller as a
    ``blocked`` item, never allowed to fail the whole maintain run.

    Also prunes archive segments past ``archive_retention_days`` (default
    90 — fix [6]) every call: cheap (a small glob under the
    lock already held) and keeps the archive dir from growing forever."""

    from .. import config as _config

    limit = max_bytes if max_bytes is not None else DEFAULT_HEALTH_HISTORY_MAX_BYTES
    retention = (archive_retention_days if archive_retention_days is not None
                 else DEFAULT_HEALTH_ARCHIVE_RETENTION_DAYS)
    path = _config.health_history_path(vault)
    archive_dir = _config.health_archive_dir(vault)
    lock_path = _config.health_history_lock_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)

    _acquire_health_history_lock(lock_path)
    try:
        line = json.dumps(record, sort_keys=True)
        rotated = None
        if path.is_file() and path.stat().st_size + len(line) + 1 > limit:
            rotated = _rotate_health_history(path, archive_dir)
        _append_line(path, line)
        _append_sparse_metrics(_config.health_sparse_path(vault), record)
        _prune_health_archive(archive_dir, retention)
        return {"appended": True, "rotated": rotated}
    finally:
        _release_health_history_lock(lock_path)


# The sidecar mirrors ONLY the GENUINELY sparse metric — ``golden_score``,
# which is null on every record until the (quarterly-cadence) golden-eval
# branch produces one. ``synthesis_cost_usd`` is deliberately NOT here: it is
# the PERSISTED last metered cost (``latest_synthesis_cost``), non-null on
# every hourly record once synthesis has run once — mirroring it would grow
# the never-rotated sidecar unbounded (review finding [0]), and nothing
# trend-compares it anyway (only ``golden_score`` has a sparse check).
# WAT-01 adds `invariant_unreachable_gold` for exactly the same reason: it is
# read from a reachability artifact produced on a monthly-ish cadence, so it
# is null on ~every hourly record and would fall out of the 14-day read
# window between measurements.
#
# SPD-01 adds `remediation_cost_usd` for the same reason again: it is null on
# every hourly run where no model-backed remediation branch spent anything
# (every mechanical run, and most `synthesis_retry` runs — it only ever
# reports a nonzero figure on the run that observes its OWN re-fire), so it
# needs the same last-non-null sparse comparison `golden_score` gets, not the
# 7-day trailing window the high-frequency metrics use.
SPARSE_METRICS = ("golden_score", "invariant_unreachable_gold", "remediation_cost_usd")


def _read_log(path: Path) -> str:
    """Text of a log on the VM-writable mount, or ``OSError``: a planted link or
    FIFO is refused, never followed or blocked on."""
    from ..ingest.pipeline_files import ReadRefused, read_nofollow

    try:
        return read_nofollow(path).decode("utf-8")
    except ReadRefused as exc:
        raise OSError(str(exc)) from None


def _append_line(path: Path, line: str) -> None:
    """Append one line to a log on the VM-writable mount, or raise ``OSError``.

    The folder is pinned and the name opened ``O_NOFOLLOW | O_NONBLOCK``, so a
    planted link is refused, not followed, and a planted FIFO never blocks.
    """
    from ..ingest.pipeline_files import pinned_parent

    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, name, 0)
    with pinned_parent(path, 1) as (ref, dir_fd):
        if dir_fd is None and ref.is_symlink():  # Windows has no O_NOFOLLOW
            raise OSError(f"{path.name} is a symlink — refused")
        fd = os.open(ref, flags, 0o666, dir_fd=dir_fd)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"{path.name} is not a regular file — refused")
            fh.write(line + "\n")


def _append_sparse_metrics(sparse_path: Path, record: dict[str, Any]) -> None:
    """Mirror a record's non-null sparse metrics into the never-rotated
    sidecar (review finding [7]). No-op when the record carries none — so the
    sidecar only ever gains a line on the golden-eval (quarterly) cadence.
    Called under the same append lock as the main history write; BEST-EFFORT
    (review finding [2]): a sidecar write failure must NOT propagate and fail
    the main history append that already succeeded — the golden point also
    lives in the main record, and ``health_trend`` unions the two sources."""
    sparse = {k: record.get(k) for k in SPARSE_METRICS if record.get(k) is not None}
    if not sparse:
        return
    sparse["ts"] = record.get("ts")
    sparse["run_id"] = record.get("run_id")
    try:
        _append_line(sparse_path, json.dumps(sparse, sort_keys=True))
    except OSError:
        _log.warning("[health] sparse sidecar append failed (main record kept): %s",
                     sparse_path)


def read_sparse_history(vault: Path) -> list[dict[str, Any]]:
    """Full (never-windowed) sparse-metric history from the sidecar — tiny by
    construction (review finding [7]). De-duplicated by ``run_id`` and sorted
    by ``ts``; tolerant of a trailing partial line. Empty list when the
    sidecar does not exist yet."""
    from .. import config as _config

    path = _config.health_sparse_path(vault)
    try:
        text = _read_log(path)
    except OSError:
        return []
    records: dict[str, dict[str, Any]] = {}
    for rec in parse_recommendation_lines(text):
        key = rec.get("run_id") or f"__no_run_id__{rec.get('ts')}"
        records[key] = rec
    return sorted(records.values(), key=lambda r: str(r.get("ts") or ""))


def _archive_cutoff_epoch(
    window_days: int | None,
    start_date: datetime.date | None,
    end_date: datetime.date | None,
) -> float:
    if window_days is not None:
        win = window_days
    elif start_date is not None and end_date is not None:
        win = max(DEFAULT_HEALTH_HISTORY_READ_WINDOW_DAYS, (end_date - start_date).days + 2)
    else:
        win = DEFAULT_HEALTH_HISTORY_READ_WINDOW_DAYS
    ref_epoch = time.time()
    if end_date is not None:
        end_epoch = datetime.datetime.combine(
            end_date, datetime.time(23, 59, 59), tzinfo=datetime.timezone.utc,
        ).timestamp()
        ref_epoch = min(ref_epoch, end_epoch)
    return ref_epoch - win * 86400.0


def _filter_records_by_date(
    ordered: list[dict[str, Any]],
    start_date: datetime.date | None,
    end_date: datetime.date | None,
) -> list[dict[str, Any]]:
    if start_date is None and end_date is None:
        return ordered
    out: list[dict[str, Any]] = []
    for rec in ordered:
        rec_day = _record_date(rec)
        if rec_day is None:
            continue
        if start_date is not None and rec_day < start_date:
            continue
        if end_date is not None and rec_day > end_date:
            continue
        out.append(rec)
    return out


def read_health_history(
    vault: Path, *, window_days: int | None = None,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
) -> list[dict[str, Any]]:
    """Merge the live ``health-history.jsonl`` with RECENT rotated archive
    segments — bounded to the last ``window_days`` by file mtime (default
    14; fix
    [6] — re-reading and re-parsing EVERY archive segment on every hourly
    run does not scale as segments accumulate). De-duplicated by ``run_id``
    and sorted by ``ts``. Read-only — safe to call from ``health_trend`` on
    every run without touching state. The live file is always included
    regardless of age (it is small until it next rotates).

    When ``start_date`` and ``end_date`` are given, the archive mtime window
    expands to cover the full requested range (including segments rotated more
    than 14 days ago) and returned records are filtered to ``[start_date,
    end_date]`` inclusive."""
    from .. import config as _config

    cutoff = _archive_cutoff_epoch(window_days, start_date, end_date)
    records: dict[str, dict[str, Any]] = {}
    paths: list[Path] = []
    archive_dir = _config.health_archive_dir(vault)
    if archive_dir.is_dir():
        for p in sorted(archive_dir.glob("health-history-*.jsonl")):
            try:
                if p.stat().st_mtime >= cutoff:
                    paths.append(p)
            except OSError:
                continue
    live = _config.health_history_path(vault)
    if live.is_file():
        paths.append(live)
    for p in paths:
        try:
            text = _read_log(p)
        except OSError:
            continue
        for rec in parse_recommendation_lines(text):
            key = rec.get("run_id") or f"__no_run_id__{p}__{rec.get('ts')}"
            records[key] = rec
    ordered = sorted(records.values(), key=lambda r: str(r.get("ts") or ""))
    return _filter_records_by_date(ordered, start_date, end_date)


# ---------------------------------------------------------------------------
# FIELD-17 — local count-only logs (interventions, alert outcomes, filter counts).
# Strict privacy boundary: NEVER store note contents, names, paths, prompts,
# identifiers, or answers. Only command classes, static alert keys, dates, and
# integer counts.
# ---------------------------------------------------------------------------
INTERVENTION_COMMAND_CLASSES = frozenset({
    "rebuild", "update", "restore", "maintain", "repair",
})
FILTER_COUNT_METRICS = frozenset({
    "held_back_reviews", "unconfirmed_decisions", "user_decisions",
})
CRITICAL_FAULT_PREFIXES = ("fault:", "branch-escalate:")
CRITICAL_FAULT_KEYS = frozenset({
    "blocked",
    "synthesis-watchdog",
    "maintain:never-ran",
    "maintain:overdue",
    "backup:destination-missing",
})
_SAFE_ALERT_KEY_RE = re.compile(r"^[A-Za-z0-9:_-]{1,80}$")


def is_critical_alert_key(key: str) -> bool:
    """True when ``key`` names a critical fault that must reach at least one alert channel."""
    k = str(key or "").strip()
    return k in CRITICAL_FAULT_KEYS or any(k.startswith(p) for p in CRITICAL_FAULT_PREFIXES)


_DYNAMIC_KEY_PREFIXES = (
    "quarantine:", "cos-attachment-", "cos-unreadable-threads:",
    "cos-night-stopped:", "cos-night-died:", "branch-escalate:",
    "trend:", "invariant:",
)


def sanitize_alert_key(key: str | None) -> str | None:
    """Return a static alert-key token or ``None`` if empty or unsafe.

    Replaces dynamic suffixes after ``:`` on parameterized key prefixes with a
    short non-reversible digest so distinct keys never collide while no hash,
    slug, or identifier enters local count logs.
    """
    if not key:
        return None
    cleaned = str(key).strip()
    if not _SAFE_ALERT_KEY_RE.match(cleaned):
        return None
    if ":" in cleaned and any(cleaned.startswith(p) for p in _DYNAMIC_KEY_PREFIXES):
        prefix = cleaned.split(":", 1)[0]
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
        return f"{prefix}:{digest}"
    return cleaned


def _local_log_dir(vault: Path) -> Path:
    from .. import config as _config

    return _config.health_history_path(vault).parent


def _append_local_jsonl(path: Path, record: dict[str, Any]) -> bool:
    """Best-effort JSONL append for local count-only logs."""
    try:
        _append_line(path, json.dumps(record, sort_keys=True))
        return True
    except OSError:
        return False


def _read_local_jsonl(
    path: Path,
    *,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
) -> list[dict[str, Any]]:
    try:
        text = _read_log(path)
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for rec in parse_recommendation_lines(text):
        day_str = str(rec.get("day") or rec.get("ts") or "")[:10]
        try:
            rec_day = datetime.date.fromisoformat(day_str)
        except ValueError:
            continue
        if start_date is not None and rec_day < start_date:
            continue
        if end_date is not None and rec_day > end_date:
            continue
        out.append(rec)
    return out


def record_intervention(
    vault: Path,
    command_class: str,
    *,
    day: datetime.date | None = None,
) -> bool:
    """Record ONE non-scheduled, non-dry-run rescue intervention (command class + day only)."""
    if command_class not in INTERVENTION_COMMAND_CLASSES:
        return False
    rec = {
        "command_class": command_class,
        "day": (day or datetime.date.today()).isoformat(),
    }
    return _append_local_jsonl(_local_log_dir(vault) / "interventions.jsonl", rec)


def read_interventions(
    vault: Path,
    *,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
) -> list[dict[str, Any]]:
    """Read local intervention records (command_class + day only) in ``[start_date, end_date]``."""
    return [
        r for r in _read_local_jsonl(
            _local_log_dir(vault) / "interventions.jsonl",
            start_date=start_date,
            end_date=end_date,
        )
        if r.get("command_class") in INTERVENTION_COMMAND_CLASSES
    ]


def record_alert_check(
    vault: Path,
    *,
    day: datetime.date,
    ts: str | None = None,
    pre_router_keys: list[str] | tuple[str, ...],
    shown_keys: list[str] | tuple[str, ...],
    hidden_keys: list[str] | tuple[str, ...],
    alerts_feed_ok: bool,
    desktop_enabled: bool,
    skipped_checks: list[str] | tuple[str, ...] = (),
    critical_keys: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Record one post-evaluation alert check (keys and channel booleans only)."""
    raw_pre = {str(r).strip() for r in pre_router_keys if sanitize_alert_key(r)}
    raw_shown = {str(r).strip() for r in shown_keys if sanitize_alert_key(r)}
    raw_crit = {r for r in raw_pre if is_critical_alert_key(r)}
    if critical_keys is not None:
        raw_crit.update(str(r).strip() for r in critical_keys if sanitize_alert_key(r))
    raw_missed = {r for r in raw_crit if r not in raw_shown}

    pre = sorted({k for r in raw_pre if (k := sanitize_alert_key(r))})
    shown = sorted({k for r in raw_shown if (k := sanitize_alert_key(r))})
    hidden = sorted({k for r in hidden_keys if (k := sanitize_alert_key(r))})
    skipped = sorted({k for r in skipped_checks if (k := sanitize_alert_key(r))})
    crit = sorted({k for r in raw_crit if (k := sanitize_alert_key(r))})
    missed = sorted({k for r in raw_missed if (k := sanitize_alert_key(r))})
    stamp = ts or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {
        "kind": "check",
        "day": day.isoformat(),
        "ts": stamp,
        "pre_router_keys": pre,
        "shown_keys": shown,
        "hidden_keys": hidden,
        "critical_keys": crit,
        "missed_critical_keys": missed,
        "alerts_feed_ok": bool(alerts_feed_ok),
        "desktop_enabled": bool(desktop_enabled),
        "skipped_checks": skipped,
    }
    _append_local_jsonl(_local_log_dir(vault) / "alert-events.jsonl", rec)
    return rec


def record_alert_action(
    vault: Path,
    *,
    command_class: str,
    alert_key: str | None = None,
    day: datetime.date | None = None,
    ts: str | None = None,
) -> bool:
    """Record one action execution for alert outcome attribution (class + optional key only)."""
    if command_class not in INTERVENTION_COMMAND_CLASSES:
        return False
    d = day or datetime.date.today()
    stamp = ts or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {
        "kind": "action",
        "day": d.isoformat(),
        "ts": stamp,
        "command_class": command_class,
        "alert_key": sanitize_alert_key(alert_key),
    }
    return _append_local_jsonl(_local_log_dir(vault) / "alert-events.jsonl", rec)


def read_alert_events(
    vault: Path,
    *,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
) -> list[dict[str, Any]]:
    """Read local alert check/action events in ``[start_date, end_date]``, ordered by ``ts``."""
    rows = _read_local_jsonl(
        _local_log_dir(vault) / "alert-events.jsonl",
        start_date=start_date,
        end_date=end_date,
    )
    return sorted(rows, key=lambda r: (str(r.get("ts") or ""), str(r.get("day") or "")))


def record_filter_count(
    vault: Path,
    *,
    metric: str,
    count: int,
    day: datetime.date | None = None,
) -> bool:
    """Record a daily count-only observation for held-back reviews, unconfirmed decisions, or user decisions."""
    if metric not in FILTER_COUNT_METRICS or int(count) <= 0:
        return False
    rec = {
        "day": (day or datetime.date.today()).isoformat(),
        "metric": metric,
        "count": int(count),
    }
    return _append_local_jsonl(_local_log_dir(vault) / "filter-counts.jsonl", rec)


def read_filter_counts(
    vault: Path,
    *,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
) -> list[dict[str, Any]]:
    """Read local filter/decision counts in ``[start_date, end_date]``."""
    return [
        r for r in _read_local_jsonl(
            _local_log_dir(vault) / "filter-counts.jsonl",
            start_date=start_date,
            end_date=end_date,
        )
        if r.get("metric") in FILTER_COUNT_METRICS
    ]


DEFAULT_LATENCY_REGRESSION_PCT = 0.50
DEFAULT_QUARANTINE_REGRESSION_PCT = 0.25
DEFAULT_GOLDEN_REGRESSION_PCT = 0.05
#: SPD-01 — a week-over-week jump of this MULTIPLE (5x, i.e. current >=
#: 5 * previous) in remediation branch spend is a regression, even though
#: there is no cap on the spend itself (owner ruling: unlimited spend,
#: trend-alerted).
DEFAULT_REMEDIATION_COST_REGRESSION_MULTIPLE = 5.0
#: The grill ruling's absolute floor and first-occurrence channel: a trend
#: check has nothing to compare on the very first night any model-backed
#: branch spends anything, so that night — and any night whose spend crosses
#: this floor — alerts directly rather than waiting for a second data point.
DEFAULT_REMEDIATION_COST_ALERT_USD = 5.0
HEALTH_TREND_MIN_DAYS = 7
HEALTH_TREND_MIN_BASELINE_DAYS = 2
# A median over a PARTIAL day is not a median. The hourly self-test is ONE
# timing sample on a shared laptop (52ms..28s observed on the reference vault),
# so the first one or two runs of a day routinely read as a huge regression
# against a trailing median of whole days. Measured false positive, 2026-08-04:
# at 10:15 the day held 2 samples and fired "+184.3%"; by 16:02 the same day
# held 8 samples and the finding was gone. Median-reduced metrics wait for
# enough of the day to have happened.
HEALTH_TREND_MIN_CURRENT_SAMPLES = 4
# No latency warning while the day's median is under this. A tiny vault's 9.6 ms
# -> 14.7 ms is +53% and nothing anyone can feel: it fired on 9 of 30 days, every
# median at or under 30 ms (measured 2026-12-05).
HEALTH_TREND_LATENCY_FLOOR_MS = 100.0

# Correction 5 — per-metric daily-bucket reducer. A single generic
# "representative" (e.g. always "last") would average/suppress a real
# single-hour spike; each metric family gets the reducer that keeps that
# spike visible after bucketing hourly records into one-per-day.
_DAILY_REDUCERS: dict[str, str] = {
    "notes": "last", "chunks": "last",
    "snapshot_gen": "last", "snapshot_age_s": "last",
    "quarantine": "last", "duplicate": "last", "decision_candidates": "last",
    "selftest_ms": "median",
    "blocked": "max", "action_required": "max",
    "golden_score": "last_non_null", "synthesis_cost_usd": "last_non_null",
    "remediation_cost_usd": "last_non_null",
}


def _record_date(rec: dict[str, Any]) -> datetime.date | None:
    ts = str(rec.get("ts") or "")
    try:
        return datetime.date.fromisoformat(ts[:10])
    except ValueError:
        return None


def _bucket_daily(history: list[dict[str, Any]], metric: str) -> dict[datetime.date, Any]:
    """One representative value per calendar day for ``metric``, per its
    schema reducer (see ``_DAILY_REDUCERS``)."""
    reducer = _DAILY_REDUCERS.get(metric, "last")
    per_day: dict[datetime.date, list[Any]] = {}
    for rec in history:
        d = _record_date(rec)
        if d is None:
            continue
        per_day.setdefault(d, []).append(rec.get(metric))

    out: dict[datetime.date, Any] = {}
    for d, values in per_day.items():
        if reducer == "median":
            nums = sorted(x for x in values if isinstance(x, (int, float)))
            if not nums:
                v = None
            else:
                mid = len(nums) // 2
                v = nums[mid] if len(nums) % 2 else (nums[mid - 1] + nums[mid]) / 2
        elif reducer == "max":
            nums = [x for x in values if isinstance(x, (int, float))]
            v = max(nums) if nums else None
        elif reducer == "last_non_null":
            v = next((x for x in reversed(values) if x is not None), None)
        else:  # "last" — gauge counts (end-of-day snapshot)
            v = values[-1]
        out[d] = v
    return out

# Cross-section binds, deferred past this module's own defs.
from .care_log import (  # noqa: E402
    BOUNDED_REASON_CODES as BOUNDED_REASON_CODES,
    CARE_EVENT_SCOPES as CARE_EVENT_SCOPES,
    CARE_EVENT_TYPES as CARE_EVENT_TYPES,
    host_care_log_path as host_care_log_path,
    read_care_events as read_care_events,
    record_care_event as record_care_event,
    sanitize_event_token as sanitize_event_token,
    sanitize_incident_token as sanitize_incident_token,
    sanitize_reason_code as sanitize_reason_code,
    vault_care_log_path as vault_care_log_path,
)
from .recommendations import parse_recommendation_lines as parse_recommendation_lines  # noqa: E402
_log = logging.getLogger("brain.maintenance")  # the facade's logger, by name: no back-edge to brain.maintenance
