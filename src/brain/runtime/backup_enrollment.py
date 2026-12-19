"""Host-private per-vault backup enrollment state (CONTROL-06).

Leaf module under ``brain.runtime`` so ``brain.folds.backup``,
``brain.setup.init_steps``, and ``brain.cli_cmds`` can read/update per-vault
offer and decline state without creating package cycles.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from .. import config
from .._support import keystore

ENROLLMENT_FILE = "backup-enrollment.json"
ENROLLMENT_SCHEMA = "brain-backup-enrollment-v1"
SCHEDULE_FILE = "backup-schedule.json"
_VALID_STATUSES = frozenset({"offered", "declined", "scheduled", "unscheduled"})


def key_sources() -> tuple[str, str]:
    """Human-readable active source of the encryption key and signing key."""
    if not config.is_managed():
        if os.environ.get("BRAIN_ENCRYPTION_KEY"):
            enc_src = "environment variable BRAIN_ENCRYPTION_KEY (copy its value)"
        elif os.environ.get("BRAIN_ENCRYPTION_KEY_CMD"):
            enc_src = "command in BRAIN_ENCRYPTION_KEY_CMD (keep its key offline)"
        else:
            enc_src = str(keystore.key_path("encryption"))
        if os.environ.get("BRAIN_AUDIT_KEY_PEM"):
            sig_src = "environment variable BRAIN_AUDIT_KEY_PEM (copy its value)"
        elif os.environ.get("BRAIN_AUDIT_KEY_CMD"):
            sig_src = "command in BRAIN_AUDIT_KEY_CMD (keep its key offline)"
        else:
            sig_src = str(keystore.key_path("signing"))
        return enc_src, sig_src
    return str(keystore.key_path("encryption")), str(keystore.key_path("signing"))


def explanation() -> str:
    """Plain explanation of off-device backups and both recovery keys."""
    enc_src, sig_src = key_sources()
    return (
        "Backups go to ONE folder you choose. Pick a separate disk (an external drive "
        "or a network share): a copy on the same disk as your notes is lost together "
        "with them when that disk fails or the computer is lost or stolen.\n"
        "Backups are encrypted and never contain your keys. To restore on a new "
        "computer you need offline copies of BOTH keys:\n"
        f"  encryption key: {enc_src}\n"
        f"  signing key:    {sig_src}\n"
        "Copy both to a safe place away from this computer (for example a USB stick "
        "in a drawer) before you turn backups on. Brainiac never copies keys on your "
        "behalf. Without them no one, including you, can open the backups.\n"
        "Brainiac never deletes a backup: each daily copy stays on that disk until you "
        "remove it, so the disk fills over time. `brain backup --status` shows the space "
        "the copies use."
    )


def enrollment_path(vault: Path) -> Path:
    return config.index_dir(vault) / ENROLLMENT_FILE


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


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


def _owned_schedule(vault: Path) -> dict[str, Any] | None:
    """Return the vault's schedule dict if present and owned by this vault."""
    try:
        data = json.loads((config.index_dir(vault) / SCHEDULE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    vid = config.vault_id(vault)
    if (
        isinstance(data, dict)
        and data.get("schema") == "brain-backup-schedule-v1"
        and bool(vid)
        and data.get("vault_id") == vid
    ):
        return data
    return None


def load_enrollment(vault: Path) -> dict[str, Any] | None:
    """Return this vault's enrollment record, or None if absent or owned by another vault."""
    try:
        data = json.loads(enrollment_path(vault).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != ENROLLMENT_SCHEMA:
        return None
    if data.get("status") not in _VALID_STATUSES:
        return None
    vid = config.vault_id(vault)
    if not vid or data.get("vault_id") != vid:
        return None
    return data


def _save_enrollment(vault: Path, status: str, **extra: Any) -> dict[str, Any]:
    vid = config.vault_id(vault, create=True)
    path = enrollment_path(vault)
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = None
    if (
        isinstance(existing, dict)
        and existing.get("schema") == ENROLLMENT_SCHEMA
        and existing.get("vault_id")
        and existing.get("vault_id") != vid
    ):
        raise ValueError(
            f"backup enrollment belongs to another vault ({existing.get('vault')}); refusing to overwrite"
        )
    now = _now_iso()
    prev = load_enrollment(vault) or {}
    rec: dict[str, Any] = {
        "schema": ENROLLMENT_SCHEMA,
        "vault_id": vid,
        "vault": str(Path(vault).resolve()),
        "status": status,
        "updated_at": now,
    }
    for key in ("offered_at", "declined_at", "scheduled_at", "unscheduled_at"):
        if prev.get(key):
            rec[key] = prev[key]
    rec.update(extra)
    _write_json_atomic(path, rec)
    return rec


def enrollment_state(vault: Path) -> dict[str, Any]:
    """Current enrollment state for one vault; ``prompt_again`` is True only once."""
    sched = _owned_schedule(vault)
    if sched is not None:
        return {"state": "scheduled", "prompt_again": False, "dest": sched.get("dest")}
    rec = load_enrollment(vault)
    if rec is None:
        return {"state": "unoffered", "prompt_again": True}
    st = rec["status"]
    out: dict[str, Any] = {"state": st, "prompt_again": False}
    for key in ("offered_at", "declined_at", "unscheduled_at"):
        if rec.get(key):
            out[key] = rec[key]
    return out


def record_offered(vault: Path) -> dict[str, Any]:
    """Mark that encrypted backups were offered once to this vault (idempotent)."""
    from ..lock import vault_writer_lock

    with vault_writer_lock(vault, verb="backup"):
        cur = enrollment_state(vault)
        if cur["state"] in ("scheduled", "declined", "offered", "unscheduled"):
            return cur
        rec = _save_enrollment(vault, "offered", offered_at=_now_iso())
        return {"state": "offered", "prompt_again": False, "offered_at": rec["offered_at"]}


def record_declined(vault: Path) -> dict[str, Any]:
    """Record an explicit owner decline for this vault (refuses if actively scheduled)."""
    from ..lock import vault_writer_lock

    vault = Path(vault)
    with vault_writer_lock(vault, verb="backup"):
        if _owned_schedule(vault) is not None:
            raise ValueError(
                "scheduled backups are currently active for this vault; "
                "run `brain backup --unschedule` first to turn them off"
            )
        now = _now_iso()
        rec = _save_enrollment(vault, "declined", declined_at=now)
        return {
            "state": "declined",
            "prompt_again": False,
            "vault_id": rec["vault_id"],
            "declined_at": now,
        }


def mark_scheduled(vault: Path, dest: str) -> None:
    """Keep the enrollment record aligned when consent is recorded."""
    try:
        _save_enrollment(vault, "scheduled", dest=dest, scheduled_at=_now_iso())
    except (OSError, ValueError):
        pass


def mark_unscheduled(vault: Path) -> None:
    """Keep the enrollment record aligned when consent is removed."""
    try:
        _save_enrollment(vault, "unscheduled", unscheduled_at=_now_iso())
    except (OSError, ValueError):
        pass
