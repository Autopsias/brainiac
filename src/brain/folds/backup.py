"""Scheduled encrypted backup: consent, the maintenance fold, rotation, status (CARE-09).

Nothing runs until the person consents with ``brain backup --schedule``. The
consent names ONE destination folder and the person's word that both key files
have an offline copy (archives never hold a key, ADR-0017). The schedule file
lives in the host-private index folder, never on the vault mount a Cowork VM can
write. The fold rides the existing hourly maintenance job; no operating-system
task is added.

Nothing here ever deletes a backup (owner pick A1, 2026-12-14): every copy stays
on the disk until the person removes it, and ``--status`` shows how much space
the copies use. No manifest field can authorize a deletion because none happens.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import secrets
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import config, maintenance
from .._support.vault_paths import paths_overlap
from ..runtime import backup as _backup
from ..runtime import backup_enrollment as _enroll_state

SCHEDULE_FILE = "backup-schedule.json"
CHECKPOINT_FILE = "backup-checkpoint.json"
SCHEMA = "brain-backup-schedule-v1"
#: Days without a successful copy before "needs you": a laptop whose disk is plugged
#: in weekly is not nagged daily, and a series that stopped is still caught.
GRACE_DAYS = 7
MARKER_FILE = ".brain-backup-destination"  # proves the chosen disk, not an empty mount point
#: Stable ``notify_key`` per backup problem: without one a "needs you" item never
#: reaches ``brain alerts`` (maintenance/notify.py); the notify layer de-duplicates.
KEY_DEST_MISSING = "backup:destination-missing"
KEY_UNVERIFIED = "backup:unverified"
KEY_SCHEDULE_UNREADABLE = "backup:schedule-unreadable"
KEY_UNSAFE_LINK = "backup:unsafe-link"
KEY_LOW_CAPACITY = "backup:low-capacity"


class ConsentRequired(ValueError):
    """The person has not (yet) given the consent a schedule needs."""


def _key_sources() -> tuple[str, str]:
    """Human-readable active source of the encryption key and signing key."""
    return _enroll_state.key_sources()


def explanation() -> str:
    """What the person agrees to, in plain words."""
    return _enroll_state.explanation()


def schedule_path(vault: Path) -> Path:
    return config.index_dir(vault) / SCHEDULE_FILE


def checkpoint_path(vault: Path) -> Path:
    return config.index_dir(vault) / CHECKPOINT_FILE


def _load_checkpoint(vault: Path, vid: str | None) -> dict[str, Any] | None:
    if not vid:
        return None
    try:
        data = json.loads(checkpoint_path(vault).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("vault_id") == vid and isinstance(data.get("history"), dict):
            return data["history"]
    except (OSError, ValueError):
        pass
    return None


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _save_checkpoint(vault: Path, vid: str, history: dict[str, Any]) -> None:
    _write_json_atomic(checkpoint_path(vault), {"vault_id": vid, "history": history})


class ScheduleUnreadable(ValueError):
    """A schedule file exists but cannot be used: backups are NOT running."""


_REQUIRED = ("dest", "dest_id", "vault_id", "generation", "keys_copied_confirmed")


def _schema_problem(data: Any) -> str | None:
    """Why ``data`` is not a complete consent, or None. Every identity a run relies
    on must be present: two missing ids would otherwise compare equal."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return "it is not a backup schedule"
    missing = [k for k in _REQUIRED if not (isinstance(data.get(k), str) and data[k].strip())]
    if missing:
        return "it lacks " + ", ".join(missing)
    if not isinstance(data.get("every_days", 1), int) or data.get("every_days", 1) < 1:
        return "its interval is not a whole number of days"
    return None


def load_schedule(vault: Path, *, strict: bool = False) -> dict[str, Any] | None:
    """The consent, or None when there is none. ``strict`` raises ScheduleUnreadable
    for a file that exists but is damaged or incomplete, so it is reported, never
    read as "off" and never used."""
    path = schedule_path(vault)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        if strict:
            raise ScheduleUnreadable(f"{path} cannot be read: {exc}") from exc
        return None
    problem = _schema_problem(data)
    if problem is None:
        return data
    if strict:
        raise ScheduleUnreadable(f"{path} cannot be used: {problem}")
    return None


def _lock(vault: Path):
    """The host-private writer lock: consent, turning off and the fold's own save
    are serialized by it, so no change by the person is lost or undone."""
    from ..lock import vault_writer_lock

    return vault_writer_lock(vault, verb="backup")


def _save(vault: Path, data: dict[str, Any]) -> None:
    _write_json_atomic(schedule_path(vault), data)


def _save_if_current(vault: Path, data: dict[str, Any]) -> bool:
    """Save the fold's result only while the consent it ran under is still the live
    one: a person who turned backups off, or chose another disk, mid-run wins.
    Check and save happen under the same lock that consent and unschedule take."""
    from ..lock import WriterLockBusy

    try:
        with _lock(vault):
            live = load_schedule(vault)
            if live is None or live.get("generation") != data.get("generation"):
                return False
            _save(vault, data)
            return True
    except WriterLockBusy:
        return False


def _marker_id(dest: Path) -> str | None:
    """The id in the destination marker; None unless it is a regular file (never
    a link) holding a plain id."""
    path = dest / MARKER_FILE
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):  # unreadable or not UTF-8: not the chosen disk
        return None
    return text if text.isalnum() and len(text) <= 64 else None


def _marker_ok(dest: Path, sched: dict[str, Any]) -> bool:
    want = sched.get("dest_id")
    return bool(want) and _marker_id(dest) == want


def _destination_state(vault: Path, dest: Path, sched: dict[str, Any]) -> tuple[bool, str, str]:
    """Validate that ``dest`` is the exact consented backup disk (not missing,
    redirected via symlink, silently fallen back to same-device, wrong disk, or
    carrying a broken marker)."""
    if dest.is_symlink():
        return (False, "redirected-path",
                f"the backup destination {dest} is a symbolic link (redirected path)")
    if not dest.exists() or not dest.is_dir():
        return (False, "missing",
                f"the backup disk {dest} is not connected (folder missing)")
    try:
        resolved = dest.resolve()
        expected = Path(sched["dest"])
    except OSError:
        return (False, "missing", f"the backup destination {dest} cannot be resolved")
    if resolved != expected:
        return (False, "redirected-path",
                f"the backup destination {dest} redirected to {resolved} instead of {expected}")
    if not sched.get("same_device", False):
        try:
            if os.stat(dest).st_dev == os.stat(vault).st_dev:
                return (False, "same-device-fallback",
                        f"the backup destination {dest} is on the same disk as your notes; "
                        "refusing a same-device fallback")
        except OSError:
            return (False, "missing", f"the backup destination {dest} cannot be inspected")
    marker = dest / MARKER_FILE
    if not os.path.lexists(marker):
        return (False, "wrong-disk",
                f"the backup disk {dest} has no backup marker (wrong disk or empty mount point)")
    found = _marker_id(dest)
    if found is None:
        return (False, "broken-marker",
                f"the backup marker in {dest} is damaged or invalid")
    if found != sched.get("dest_id"):
        return (False, "wrong-disk",
                f"the disk at {dest} is not the backup disk you chose (marker id mismatch)")
    return (True, "ok", "")


def _safe_nonneg_int(value: Any) -> int | None:
    """Parse a strict non-negative integer from untrusted manifest data, or None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _point_size_bytes(point: dict[str, Any]) -> int:
    """On-disk archive size from stat, falling back safely to manifest bytes or 0."""
    actual = _safe_nonneg_int(point.get("actual_bytes"))
    if actual is not None:
        return actual
    cipher = _safe_nonneg_int(point.get("ciphertext_bytes"))
    return cipher if cipher is not None else 0


def _manifest_space_need(point: dict[str, Any]) -> int | None:
    """Conservative space estimate from one manifest, or None if fields are damaged."""
    plain = _safe_nonneg_int(point.get("plaintext_bytes"))
    files = _safe_nonneg_int(point.get("files"))
    raw_chain = point.get("audit_chain_bytes")
    chain = 0 if raw_chain is None else _safe_nonneg_int(raw_chain)
    actual = _safe_nonneg_int(point.get("actual_bytes"))
    cipher = _safe_nonneg_int(point.get("ciphertext_bytes"))
    if plain is None or files is None or chain is None or (actual is None and cipher is None):
        return None
    uncompressed = plain + chain + 1024 * (files + 2)
    compressed = actual if actual is not None else (cipher or 0)
    return max(uncompressed, compressed) + _backup.SPACE_MARGIN


def _capacity_status(vault: Path, dest: Path, points: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Free-space readout for ``dest``; ignores damaged manifest metadata."""
    try:
        free = shutil.disk_usage(dest).free
    except OSError:
        return None
    try:
        live_need = _backup.estimate_backup_space(vault)
    except (OSError, ValueError, _backup.UnsafeLink):
        live_need = 0
    prev_need = next((n for p in points if (n := _manifest_space_need(p)) is not None), 0)
    threshold = max(_backup.SPACE_MARGIN * 2, live_need, prev_need)
    return {"free_bytes": free, "threshold_bytes": threshold, "low_capacity": free < threshold}


def _claim_marker(dest: Path) -> str:
    """Reuse a valid marker (another vault may back up here) or create one with
    O_EXCL and no link following. Anything else at that name is refused, never
    rewritten."""
    path = dest / MARKER_FILE
    if os.path.lexists(path):
        found = _marker_id(dest)
        if found is None:
            raise ConsentRequired(f"{path} is not a backup marker this program wrote (a link, "
                                  "a folder or unexpected content); remove it or choose "
                                  "another folder")
        return found
    dest_id = secrets.token_hex(8)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(dest_id + "\n")
    return dest_id


def _require_keys_present() -> None:
    """Verify both encryption and signing keys resolve without importing legacy stores."""
    from .. import audit as _audit
    from ..security import encryption as enc

    try:
        enc.resolve_encryption_key(allow_legacy_import=False)
    except Exception as exc:  # noqa: BLE001 — surface plain setup step
        raise ConsentRequired(
            f"no encryption key is set up ({exc}); create one first (or set "
            "BRAIN_ENCRYPTION_KEY) and copy it offline before turning backups on"
        ) from exc
    try:
        _audit.public_key_pem(allow_legacy_import=False)
    except Exception as exc:  # noqa: BLE001 — surface plain setup step
        raise ConsentRequired(
            f"no signing key is set up ({exc}); run `brain audit-key` and copy "
            "the key file offline before turning backups on"
        ) from exc


def _validate_consent_inputs(
    vault: Path, dest: Path, *, keys_copied: bool, accept_same_device: bool,
) -> tuple[Path, bool]:
    """Validate destination path, keys, overlap, and device rules before locking."""
    if not keys_copied:
        raise ConsentRequired("backups stay off until you confirm offline copies of both "
                              "key files (--keys-copied).\n" + explanation())
    _require_keys_present()
    if dest.is_symlink():
        raise ConsentRequired(f"the destination {dest} is a symbolic link (redirected path); "
                              "choose a real folder on your backup disk")
    if not dest.is_dir():
        raise ConsentRequired(f"the destination {dest} does not exist; plug in the disk "
                              "or create the folder, then run this again")
    resolved = dest.resolve()
    if paths_overlap(resolved, vault):
        raise ConsentRequired(f"{resolved} overlaps your notes folder {vault}: each backup would "
                              "hold every earlier one and is lost with the notes. Choose a "
                              "folder outside it.")
    same_device = os.stat(resolved).st_dev == os.stat(vault).st_dev
    if same_device and not accept_same_device:
        raise ConsentRequired(
            f"{resolved} is on the same disk as your notes, so one disk failure loses both. "
            "Choose a folder on another disk, or pass --accept-same-device to accept "
            "that risk.")
    return resolved, same_device


def _resolve_existing_schedule(
    vault: Path, dest: Path, previous: dict[str, Any] | None,
) -> tuple[dict[str, Any], str | None]:
    """Check prior schedule ownership and pin the marker id for same-path re-enrollment.

    Returns ``(previous_dict, pinned_dest_id)``. When ``pinned_dest_id`` is returned,
    callers MUST reuse it without re-reading or claiming a marker on disk.
    """
    if previous:
        if not _vault_owns_schedule(vault, previous):
            raise ConsentRequired(
                f"backup consent belongs to another vault ({previous.get('vault')}); refusing to overwrite"
            )
        if previous.get("dest") == str(dest):
            found = _marker_id(dest)
            if found is None or found != previous.get("dest_id"):
                raise ConsentRequired(
                    f"{dest} is already scheduled for a different backup disk (missing, damaged, "
                    "or mismatched marker). Reconnect the original disk, or run "
                    "`brain backup --unschedule` before scheduling a replacement disk at this path."
                )
            return previous, str(previous["dest_id"])
    marker = dest / MARKER_FILE
    if os.path.lexists(marker) and _marker_id(dest) is None:
        raise ConsentRequired(
            f"{marker} is not a backup marker this program wrote (a link, "
            "a folder or unexpected content); remove it or choose another folder"
        )
    return (previous or {}), None


def validate_consent_target(
    vault: Path, dest: Path, *, keys_copied: bool, accept_same_device: bool = False,
) -> tuple[Path, bool, dict[str, Any], str | None]:
    """Dry-run and live single validation path for backup enrollment consent."""
    vault, dest = Path(vault), Path(dest).expanduser()
    resolved, same_device = _validate_consent_inputs(
        vault, dest, keys_copied=keys_copied, accept_same_device=accept_same_device,
    )
    previous, pinned_dest_id = _resolve_existing_schedule(vault, resolved, load_schedule(vault))
    return resolved, same_device, previous, pinned_dest_id


def consent(vault: Path, dest: Path, *, keys_copied: bool,
            accept_same_device: bool = False) -> dict[str, Any]:
    """Record the person's consent; refuses without both key copies confirmed."""
    vault, dest = Path(vault), Path(dest).expanduser()
    resolved, same_device = _validate_consent_inputs(
        vault, dest, keys_copied=keys_copied, accept_same_device=accept_same_device,
    )
    with _lock(vault):
        previous, pinned_dest_id = _resolve_existing_schedule(vault, resolved, load_schedule(vault))
        vid = config.vault_id(vault, create=True)
        persisted_history = _load_checkpoint(vault, vid)
        prev_history = (
            previous.get("history") if previous.get("vault_id") == vid else None
        ) or persisted_history
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if pinned_dest_id is not None:
            # Same consented disk: pin the verified dest_id (never re-claim) and keep drill/history state.
            data = {
                **previous,
                "schema": SCHEMA,
                "dest": str(resolved),
                "dest_id": pinned_dest_id,
                "vault": str(Path(vault).resolve()),
                "vault_id": vid,
                "generation": secrets.token_hex(8),
                "every_days": previous.get("every_days", 1),
                "same_device": same_device,
                "keys_copied_confirmed": now,
                "history": prev_history,
            }
        else:
            data = {
                "schema": SCHEMA,
                "dest": str(resolved),
                "dest_id": _claim_marker(resolved),
                "vault": str(Path(vault).resolve()),
                "vault_id": vid,
                "generation": secrets.token_hex(8),
                "every_days": 1,
                "same_device": same_device,
                "keys_copied_confirmed": now,
                "last_success": None,
                "last_verified": None,
                "history": prev_history,
            }
        _save(vault, data)
        _enroll_state.mark_scheduled(vault, str(resolved))
    return data


def _vault_owns_schedule(vault: Path, sched: dict[str, Any]) -> bool:
    vid = config.vault_id(vault)
    return bool(vid) and sched.get("vault_id") == vid


def unschedule(vault: Path) -> bool:
    with _lock(vault):
        sched = load_schedule(vault)
        if sched is None:
            return False
        if not _vault_owns_schedule(vault, sched):
            raise ConsentRequired(
                f"backup consent belongs to another vault ({sched.get('vault')}); refusing to unschedule"
            )
        try:
            schedule_path(vault).unlink()
        except FileNotFoundError:
            return False
        from ..runtime import backup_enrollment as _enroll
        _enroll.mark_unscheduled(vault)
        return True


def _summary(point: dict[str, Any] | None) -> dict[str, Any] | None:
    if point is None:
        return None
    return {k: point.get(k) for k in ("created_iso", "archive", "manifest", "files", "notes",
                                      "audit_chain_records", "ciphertext_bytes",
                                      "engine_version", "archive_format")}


def _days_since(stamp: Any, today: dt.date) -> int | None:
    try:
        return (today - dt.date.fromisoformat(str(stamp)[:10])).days
    except (TypeError, ValueError):
        return None


def _health(sched: dict[str, Any], today: dt.date) -> dict[str, Any]:
    """Whether backups really run: days since the last success (or since consent
    when none yet), and ``stale`` once that reaches GRACE_DAYS."""
    since = sched.get("last_success") or sched.get("keys_copied_confirmed")
    days = _days_since(since, today)
    return {"last_success": sched.get("last_success"), "last_attempt": sched.get("last_attempt"),
            "days_without_success": days,
            # a date ahead of today came from a wrong clock: nothing proves a recent copy
            "stale": days is None or days < 0 or days >= GRACE_DAYS}


def status(
    vault: Path,
    today: dt.date | None = None,
    *,
    verify: bool = False,
    audit_log: Path | None = None,
) -> dict[str, Any]:
    """The schedule, whether it really runs, the last verified recovery point
    (re-verified on disk when ``verify=True``), and the space copies use."""
    from .. import audit as _audit
    from ..security import encryption as enc

    sched = load_schedule(vault, strict=True)
    out: dict[str, Any] = {"scheduled": sched is not None, "schedule": sched,
                           "enrollment": _enroll_state.enrollment_state(vault),
                           "last_verified": None, "last_restore_drill": None,
                           "destination_present": None, "destination_reason": None,
                           "not_included": list(_backup.NOT_INCLUDED)}
    if sched is None:
        return out
    if not _vault_owns_schedule(vault, sched):
        out["scheduled"] = False
        out["ownership_error"] = f"backup consent belongs to another vault ({sched.get('vault')})"
        return out
    out["health"] = _health(sched, today or dt.date.today())
    out["last_restore_drill"] = sched.get("last_restore_drill")
    dest = Path(sched["dest"])
    dest_ok, dest_reason, dest_detail = _destination_state(vault, dest, sched)
    out["destination_present"] = dest_ok
    out["destination_reason"] = dest_reason
    if dest_detail:
        out["destination_detail"] = dest_detail
    stored = ({**sched["last_verified"], "unchecked": True}
              if sched.get("last_verified") else None)
    if not out["destination_present"]:  # cannot re-check now: show the last one seen
        out["last_verified"] = stored
        return out
    points = _backup.recovery_points(dest, vault)
    out["copies"] = {
        "count": len(points),
        "bytes": sum(_point_size_bytes(p) for p in points),
        "unfinished": len(list(dest.glob("brain-backup-*" + _backup.PARTIAL_SUFFIX))),
    }
    cap = _capacity_status(vault, dest, points)
    if cap is not None:
        out["capacity"] = cap
    if not verify:
        out["last_verified"] = stored
        return out
    checkpoint = sched.get("history") or _load_checkpoint(vault, sched.get("vault_id"))
    skip = set(sched.get("failed_manifests") or [])
    log_path = Path(audit_log) if audit_log is not None else config.default_audit_log(vault)
    live_chain = log_path.read_bytes() if log_path.is_file() else None
    try:
        out["last_verified"] = _summary(_backup.last_verified(
            dest,
            enc.resolve_encryption_key(allow_legacy_import=False)[0],
            vault,
            _audit.public_key_pem(allow_legacy_import=False),
            history_checkpoint=checkpoint,
            skip_manifests=skip,
            live_chain=live_chain,
        ))
    except Exception as exc:  # noqa: BLE001 — a missing key is a status fact, not a refusal
        out["last_verified"] = stored
        out["check_error"] = f"not re-checked: {type(exc).__name__}: {exc}"
    return out


def _due(sched: dict[str, Any], today: dt.date) -> bool:
    if sched.get("last_failed_date") == today.isoformat():
        return False  # retry failed proof at most once per day (never 24 copies/day)
    last = sched.get("last_success")
    if last is None:
        return True
    try:
        age = (today - dt.date.fromisoformat(str(last))).days
        # a date ahead of today came from a wrong clock: due, or no backup (and no
        # missing-disk alert) runs until the real date catches up
        return age < 0 or age >= int(sched.get("every_days", 1))
    except (TypeError, ValueError):
        return True


def _needs_you(run: Any, key: str, finding: str, impact: str, action: str, where: str) -> None:
    """Every backup "needs you" item carries its notify_key and is raised on every run:
    ``brain alerts`` reads the latest run only, and the notify layer de-duplicates."""
    item = maintenance.action_required_item(finding, impact, action, where)
    item["notify_key"] = key
    run.action_required.append(item)


def _continues(chain: bytes, checkpoint: dict[str, Any] | None) -> bool:
    """The archived history starts with every byte of the last proven one."""
    return _backup.history_continues(chain, checkpoint)


def _make_and_prove(core: Any, vault: Path, dest: Path, sched: dict[str, Any]):
    """One backup. The writer lock is held only while the history is checked and
    the file list and history are taken (create_backup refuses a file that changes
    afterwards), so a large vault does not block other writers for the whole copy."""
    from .. import audit as _audit
    from ..lock import vault_writer_lock
    from ..security import encryption as enc

    checked: dict[str, Any] = {}

    @contextmanager
    def snapshot():
        with vault_writer_lock(vault, verb="backup"):
            history = core.verify_audit()  # signatures, and notes against what was signed
            checked["history_status"] = str(history.get("status") or "unknown")
            checked["drift"] = int(history.get("content_drift_unexplained") or 0)
            yield

    dest_still_valid = lambda: _destination_state(vault, dest, sched)[0]  # noqa: E731
    history_ok_before = True
    manifest = _backup.create_backup(
        vault, dest, audit_log=core.audit.log_path,
        require_dest=True, scheduled=False, snapshot_lock=snapshot,
        dest_check=dest_still_valid,
    )
    history_ok_before = checked.get("history_status") in ("ok", "content_drift")
    key = enc.resolve_encryption_key(allow_legacy_import=False)[0]
    pub = _audit.public_key_pem(allow_legacy_import=False)
    fresh = Path(manifest.archive).with_name(
        Path(manifest.archive).name.removesuffix(".tar.gz.enc") + _backup.MANIFEST_SUFFIX)
    checkpoint = sched.get("history") or _load_checkpoint(vault, sched.get("vault_id"))
    # read back what was just written: decrypts, digests and signed history verify
    chain = _backup.proven_history(fresh, key, pub) if history_ok_before else None
    fresh_ok = (
        history_ok_before
        and chain is not None
        and len(chain.strip()) > 0
        and _continues(chain, checkpoint)
    )
    if fresh_ok and chain is not None:
        new_cp = {
            "bytes": len(chain),
            "sha256": hashlib.sha256(chain).hexdigest(),
            "records": manifest.audit_chain_records,
        }
        sched["history"] = new_cp
        _save_checkpoint(vault, str(sched["vault_id"]), new_cp)
        # Reuse this single read-back proof directly instead of re-decrypting again.
        verified = {**manifest.to_dict(), "manifest": str(fresh)}
        return manifest, True, checked.get("drift", 0), verified, checked.get("history_status", "ok")
    failed = list(sched.get("failed_manifests") or [])
    if fresh.name not in failed:
        failed.append(fresh.name)
    sched["failed_manifests"] = failed[-50:]
    older = _backup.last_verified(
        dest, key, vault, pub,
        history_checkpoint=checkpoint,
        skip_manifests=set(sched["failed_manifests"]),
    )
    return manifest, False, checked.get("drift", 0), older, checked.get("history_status", "unknown")


def backup_fold(core: Any, run: Any) -> None:
    """Make and verify one scheduled backup when consented and due. Never deletes."""
    from ..lock import WriterLockBusy

    vault = Path(core.vault)
    try:
        sched = load_schedule(vault, strict=True)
    except ScheduleUnreadable as exc:  # consent exists but cannot be used: say so
        _needs_you(
            run, KEY_SCHEDULE_UNREADABLE, f"scheduled backups are NOT running: {exc}",
            "no new recovery point until the schedule is set again",
            "run `brain backup --schedule --dest <folder> --keys-copied` again",
            str(schedule_path(vault)))
        run.results["backup"] = {"status": "schedule-unreadable"}
        return
    if sched is None or not _due(sched, run.date):
        return
    dest = Path(sched["dest"])
    if run.dry_run:
        run.results["backup"] = {"due": True, "dest": str(dest)}
        return
    sched["last_attempt"] = run.date.isoformat()
    if not _vault_owns_schedule(vault, sched):  # missing id OR shared index folder
        run.blocked.append(maintenance.blocked_item(
            f"backup consent belongs to another vault ({sched.get('vault')}); nothing written",
            "backup consent", "run `brain backup --schedule` for this vault"))
        run.results["backup"] = {"status": "consent-for-another-vault"}
        return
    health = _health(sched, run.date)
    dest_ok, dest_reason, dest_detail = _destination_state(vault, dest, sched)
    if not dest_ok:
        sched["last_error"] = dest_reason if dest_reason == "missing" else f"{dest_reason}: {dest_detail}"
        if health["stale"]:  # a disk plugged in weekly is not a daily alarm
            _needs_you(
                run, KEY_DEST_MISSING,
                f"no backup for {health['days_without_success']} days: {dest_detail}",
                "no new recovery point; the older copies stay as they are",
                "reconnect the intended backup disk (or fix the marker); the next maintenance run retries",
                str(dest))
        _save_if_current(vault, sched)
        run.results["backup"] = {"status": "destination-missing", "reason": dest_reason,
                                 "dest": str(dest), "alerted": health["stale"]}
        return
    try:
        manifest, fresh_ok, drift, verified, hist_status = _make_and_prove(core, vault, dest, sched)
    except WriterLockBusy:
        run.results["backup"] = {"status": "skipped-writer-busy"}  # still due: next run
        return
    except _backup.LowCapacityError as exc:
        sched["last_error"] = f"low-capacity: {exc}"
        _save_if_current(vault, sched)
        _needs_you(
            run, KEY_LOW_CAPACITY, f"backup skipped — low capacity on {dest}: {exc}",
            "no new recovery point until space is freed; all older copies stay untouched",
            "free space on the backup disk or choose a larger disk; Brainiac never deletes earlier copies",
            str(dest))
        run.results["backup"] = {"status": "low-capacity", "dest": str(dest), "error": str(exc)}
        return
    except _backup.UnsafeLink as exc:  # the real cause is in the vault, not on the disk
        sched["last_error"] = f"unsafe link: {exc.path}"
        _save_if_current(vault, sched)
        _needs_you(run, KEY_UNSAFE_LINK, f"backup skipped: {exc}",
                   "no new recovery point until the link is fixed; older copies stay",
                   f"replace {exc.path} with the file it points to, or remove it; the next "
                   "maintenance run retries", str(exc.path))
        run.results["backup"] = {"status": "unsafe-link", "path": str(exc.path)}
        return
    except Exception as exc:  # noqa: BLE001 — a failed backup must not stop the maintenance run
        sched["last_error"] = f"{type(exc).__name__}: {exc}"
        _save_if_current(vault, sched)
        run.blocked.append(maintenance.blocked_item(
            f"scheduled backup failed: {type(exc).__name__}: {exc}",
            "backup destination, encryption key or audit history", "next maintenance run"))
        run.results["backup"] = {"status": "failed", "error": str(exc)}
        return
    sched["last_verified"] = _summary(verified)
    if fresh_ok:
        sched["last_success"] = run.date.isoformat()
        sched.pop("last_error", None)
        sched.pop("last_failed_date", None)
        run.auto_fixed.append(maintenance.auto_fixed_item(
            "backup", manifest.archive,
            f"encrypted backup verified ({manifest.files} files, "
            f"{manifest.audit_chain_records} history records)"))
    else:
        sched["last_failed_date"] = run.date.isoformat()
        sched["last_error"] = (
            f"history not verified ({hist_status})"
            if hist_status not in ("ok", "content_drift")
            else "new copy failed its proof"
        )
        older = (f"the last verified copy ({verified['created_iso']}, {verified['archive']}) "
                 "is still restorable" if verified else
                 "there is NO verified copy yet: nothing on that disk can be restored")
        _needs_you(
            run, KEY_UNVERIFIED,
            f"today's backup {manifest.archive} was written but did not pass verification "
            f"({sched['last_error']}; kept on disk, not a recovery point)",
            older,
            "check `brain verify-audit` and the backup disk; retries tomorrow",
            manifest.archive,
        )
    saved = _save_if_current(vault, sched)
    run.results["backup"] = {"status": "ok" if fresh_ok else "unverified",
                             "archive": manifest.archive,
                             "content_drift_unexplained": drift,
                             "history_verified": fresh_ok,
                             "last_verified": sched["last_verified"],
                             "schedule_changed_meanwhile": not saved}
