"""Compatible snapshot verification and irreversible data-migration barrier guards (RELEASE-11).

Leaf module inside ``brain.update`` so both ``rollback.py`` and ``transaction.py``
share one canonical implementation with zero circular imports.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any

from ..atomic_temp import write_text_atomic
from ._tuf_core import TufVerificationError, format_utc, is_exact_int, parse_strict_json, utc_now

MIGRATION_BARRIER_FILENAME = "migration-barrier.json"


def _hash_snapshot_tree(copy_dir: Path) -> str | None:
    """Compute a deterministic SHA-256 over regular files and links inside ``copy_dir``."""
    if not copy_dir.is_dir() or copy_dir.is_symlink():
        return None
    h = hashlib.sha256()
    count = 0
    for dirpath, dirnames, filenames in os.walk(copy_dir, followlinks=False):
        dp = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")) or name == ".DS_Store":
                continue
            p = dp / name
            rel = p.relative_to(copy_dir).as_posix()
            if p.is_symlink():
                target = os.readlink(p)
                h.update(f"link\0{rel}\0{target}\0".encode("utf-8"))
                count += 1
            elif p.is_file():
                data = p.read_bytes()
                h.update(f"file\0{rel}\0{len(data)}\0".encode("utf-8") + data)
                count += 1
    return h.hexdigest() if count > 0 else None


def read_migration_barrier(brainiac_home: Path) -> dict[str, Any] | None:
    path = brainiac_home / MIGRATION_BARRIER_FILENAME
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink():
        return {"corrupt": True, "reason": "symlinked migration barrier"}
    try:
        return parse_strict_json(path.read_bytes())
    except TufVerificationError:
        return {"corrupt": True, "reason": "unreadable migration barrier"}


def record_irreversible_migration(
    brainiac_home: Path,
    *,
    from_version: str,
    to_version: str,
    migration_id: str,
    data_schema_version: int,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Durably record an irreversible data migration boundary in host-private storage."""
    if not is_exact_int(data_schema_version) or data_schema_version < 1:
        raise ValueError("data_schema_version must be an integer >= 1")
    prior = read_migration_barrier(brainiac_home)
    raw_seq = (prior or {}).get("barrier_seq") if isinstance(prior, dict) and not prior.get("corrupt") else 0
    seq = (raw_seq if is_exact_int(raw_seq) and raw_seq >= 0 else 0) + 1
    record = {
        "schema_version": 1,
        "barrier_seq": seq,
        "from_version": str(from_version),
        "to_version": str(to_version),
        "migration_id": str(migration_id),
        "data_schema_version": data_schema_version,
        "irreversible": True,
        "recorded_at": format_utc(utc_now(now)),
    }
    path = brainiac_home / MIGRATION_BARRIER_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(record, sort_keys=True, indent=2) + "\n")
    return record


def snapshot_compatibility_fields(
    copy_dir: Path, baseline: dict[str, Any], brainiac_home: Path,
) -> dict[str, Any]:
    """Metadata attached to a rollback journal at snapshot creation time."""
    barrier = read_migration_barrier(brainiac_home)
    valid_barrier = isinstance(barrier, dict) and not barrier.get("corrupt")
    raw_schema = barrier.get("data_schema_version", 1) if valid_barrier else 1
    raw_seq = barrier.get("barrier_seq", 0) if valid_barrier else 0
    schema_ver = raw_schema if is_exact_int(raw_schema) and raw_schema >= 1 else 1
    barrier_seq = raw_seq if is_exact_int(raw_seq) and raw_seq >= 0 else 0
    base = baseline if isinstance(baseline, dict) else {}
    verified = base.get("ok") is True
    return {
        "snapshot_verified": verified,
        "baseline_read_ok": verified,
        "snapshot_digest": _hash_snapshot_tree(copy_dir),
        "data_schema_version": schema_ver,
        "migration_barrier_seq": barrier_seq,
        "irreversible_migration_crossed": False,
    }


def _opt_nonneg_int(mapping: dict[str, Any], key: str, default: int) -> int | None:
    val = mapping.get(key)
    if val is None:
        return default
    return val if is_exact_int(val) and val >= 0 else None


def check_rollback_compatibility(brainiac_home: Path, journal: dict[str, Any]) -> dict[str, Any]:
    """Verify a snapshot is previously verified, intact, and crosses no irreversible migration."""
    if journal.get("snapshot_verified") is not True:
        return {
            "compatible": False,
            "reason_code": "unverified_snapshot_refused",
            "reason": "kept program snapshot was not verified before switch; refusing unsafe restore",
        }
    if journal.get("irreversible_migration_crossed") is True:
        return {
            "compatible": False,
            "reason_code": "incompatible_rollback_held",
            "reason": "activated version crossed an irreversible data migration; holding safely without downgrading",
        }
    barrier = read_migration_barrier(brainiac_home)
    if isinstance(barrier, dict):
        if barrier.get("corrupt"):
            return {
                "compatible": False,
                "reason_code": "incompatible_rollback_held",
                "reason": "migration barrier record is unreadable; holding safely without automatic downgrade",
            }
        snap_schema = _opt_nonneg_int(journal, "data_schema_version", 1)
        snap_seq = _opt_nonneg_int(journal, "migration_barrier_seq", 0)
        cur_schema = _opt_nonneg_int(barrier, "data_schema_version", 1)
        cur_seq = _opt_nonneg_int(barrier, "barrier_seq", 0)
        if type(barrier.get("irreversible")) is not bool or None in (snap_schema, snap_seq, cur_schema, cur_seq):
            return {
                "compatible": False,
                "reason_code": "incompatible_rollback_held",
                "reason": "migration barrier version fields are malformed; holding safely without automatic downgrade",
            }
        assert snap_schema is not None and snap_seq is not None and cur_schema is not None and cur_seq is not None
        if barrier.get("irreversible") is True and (cur_schema > snap_schema or cur_seq > snap_seq):
            return {
                "compatible": False,
                "reason_code": "incompatible_rollback_held",
                "reason": (
                    f"irreversible migration {barrier.get('migration_id')!r} "
                    f"(schema {snap_schema}->{cur_schema}) blocks automatic downgrade"
                ),
            }
    expected_digest = journal.get("snapshot_digest")
    if not isinstance(expected_digest, str) or not expected_digest:
        return {
            "compatible": False,
            "reason_code": "snapshot_digest_mismatch",
            "reason": "kept program snapshot is missing integrity digest",
        }
    copy_raw = journal.get("copy")
    if not isinstance(copy_raw, str) or not copy_raw.strip():
        return {
            "compatible": False,
            "reason_code": "snapshot_digest_mismatch",
            "reason": "kept program snapshot path is missing",
        }
    actual = _hash_snapshot_tree(Path(copy_raw))
    if actual is None or not hmac.compare_digest(actual, expected_digest):
        return {
            "compatible": False,
            "reason_code": "snapshot_digest_mismatch",
            "reason": "kept program snapshot failed integrity digest verification",
        }
    return {"compatible": True, "reason_code": "ok_compatible", "reason": ""}


def env_is_restored(journal: dict[str, Any]) -> bool:
    """True when the kept environment is back in its place, also when a crash came before the journal said so:
    then the journal names the move that had started, and the environment has the digest of the kept copy."""
    if journal.get("phase") == "env_restored" or journal.get("env_restored") is True:
        return True
    if not isinstance(journal.get("moving_back"), str):
        return False
    env_dir, digest = journal.get("env_dir"), journal.get("snapshot_digest")
    if not all(isinstance(v, str) and v for v in (env_dir, digest)):
        return False
    actual = _hash_snapshot_tree(Path(str(env_dir)))
    return actual is not None and hmac.compare_digest(actual, str(digest))


def pre_full_rollback_hold(brainiac_home: Path, journal: dict[str, Any]) -> dict[str, Any] | None:
    """Block workspace+engine rollback before any workspace mutation when snapshot is incompatible."""
    if env_is_restored(journal):
        return None
    compat = check_rollback_compatibility(brainiac_home, journal)
    if compat.get("compatible") is True:
        return None
    return {
        "restored": False,
        "held": True,
        "interrupted": True,
        "recovered": False,
        "reason_code": compat["reason_code"],
        "reason": compat["reason"],
        "action": "rollback held",
    }


def pre_pending_rollback_hold(
    brainiac_home: Path, journal: dict[str, Any] | None, *, present: bool,
) -> dict[str, Any] | None:
    """Block pending multi-component rollback before workspace mutation when engine restore cannot run."""
    if not present:
        return None
    if journal is None:
        reason = "the switch journal cannot be read; holding rollback before modifying workspace"
        code = "corrupt_journal_held"
    elif env_is_restored(journal):
        return None
    else:
        compat = check_rollback_compatibility(brainiac_home, journal)
        if compat.get("compatible") is True:
            return None
        reason, code = compat["reason"], compat["reason_code"]
    return {
        "ok": False,
        "restored": False,
        "held": True,
        "reason_code": code,
        "workspace": {"ok": False, "skipped": True, "reason": reason},
        "engine": {"restored": False, "held": True, "reason_code": code, "reason": reason},
        "jobs": {"restored": False, "skipped": {}, "reason": reason},
        "reason": reason,
    }
