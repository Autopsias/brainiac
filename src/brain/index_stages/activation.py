"""Durable activation journal and crash reconciliation for index replacement.

Kept under ``brain.index_stages`` so ``connection.open_connection`` can
reconcile interrupted activations before opening SQLite without introducing a
cycle with ``brain.remediation``.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import secrets
import shutil
from pathlib import Path
from typing import Any, Generator

from ..atomic_temp import _fsync_dir, write_text_atomic
from ..lock import advisory_file_lock
from .floors import classification_floors_ledger_path

ACTIVATION_JOURNAL_SCHEMA = "index-repair-activation/2"


def fsync_file(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def discard_stage_files(stage_path: Path, *, include_db: bool = True) -> None:
    targets = [
        Path(str(stage_path) + "-wal"),
        Path(str(stage_path) + "-shm"),
        Path(str(stage_path) + ".manifest.json"),
        classification_floors_ledger_path(stage_path),
        activation_lock_path(stage_path),
    ]
    if include_db:
        targets.insert(0, stage_path)
    for p in targets:
        p.unlink(missing_ok=True)


def activation_journal_path(db_path: Path) -> Path:
    """Durable host-private journal for the index-repair activation window."""
    p = db_path if isinstance(db_path, Path) else Path(db_path)
    return p.with_name(f"{p.name}.repair-activation.json")


def activation_lock_path(db_path: Path) -> Path:
    """Host-private advisory lock serializing activation and reconciliation."""
    p = db_path if isinstance(db_path, Path) else Path(db_path)
    return p.with_name(f"{p.name}.repair-activation.lock")


@contextlib.contextmanager
def activation_lock(
    db_path: Path, *, timeout_s: float = 30.0,
) -> Generator[None, None, None]:
    """Serialize index activation and crash reconciliation across processes."""
    with advisory_file_lock(activation_lock_path(db_path), timeout_s=timeout_s):
        yield


def write_activation_journal(
    db_path: Path,
    stage_path: Path,
    stage_sha256: str,
    backup: Path,
    preserved_sidecars: list[str],
) -> Path:
    backup_sha256 = file_sha256(backup)
    sidecar_map: dict[str, dict[str, str]] = {}
    for side_bak in preserved_sidecars:
        for suf in ("-wal", "-shm"):
            if side_bak.endswith(suf):
                sidecar_map[suf] = {
                    "path": side_bak,
                    "sha256": file_sha256(Path(side_bak)),
                }
    payload = {
        "schema": ACTIVATION_JOURNAL_SCHEMA,
        "db_path": str(db_path),
        "stage_path": str(stage_path),
        "stage_sha256": stage_sha256,
        "backup_path": str(backup),
        "backup_sha256": backup_sha256,
        "required_sidecars": sorted(sidecar_map.keys()),
        "backup_sidecars": sidecar_map,
    }
    jpath = activation_journal_path(db_path)
    write_text_atomic(jpath, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    _fsync_dir(db_path.parent)
    return jpath


def _restore_file_from_backup(src_bak: Path, dst: Path) -> None:
    """Atomically restore ``dst`` from ``src_bak`` without modifying ``src_bak``."""
    tmp = dst.with_name(f"{dst.name}.restore.{secrets.token_hex(6)}.tmp")
    try:
        shutil.copy2(src_bak, tmp)
        fsync_file(tmp)
        os.replace(tmp, dst)
        _fsync_dir(dst.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _restore_and_verify(src_bak: Path, dst: Path, expected_sha: str, label: str) -> None:
    """Ensure ``dst`` exists and matches ``expected_sha``, restoring from ``src_bak``
    if needed. Raises RuntimeError on any missing backup or hash mismatch without
    clearing the activation journal."""
    if not expected_sha:
        raise RuntimeError(f"cannot verify {label}: missing expected backup hash")
    if dst.is_file() and file_sha256(dst) == expected_sha:
        return
    if not src_bak.is_file():
        raise RuntimeError(f"cannot restore {label}: backup {src_bak} is missing")
    if file_sha256(src_bak) != expected_sha:
        raise RuntimeError(f"cannot restore {label}: backup {src_bak} hash mismatch")
    _restore_file_from_backup(src_bak, dst)
    if not dst.is_file() or file_sha256(dst) != expected_sha:
        raise RuntimeError(f"restored {label} at {dst} failed hash verification")


def _extract_sidecar_spec(raw_entry: Any, suf: str) -> tuple[Path, str]:
    if not isinstance(raw_entry, dict):
        raise RuntimeError(f"malformed backup sidecar entry for {suf} in activation journal")
    bak_str = str(raw_entry.get("path") or "")
    bak_sha = str(raw_entry.get("sha256") or "")
    if not bak_str or not bak_sha:
        raise RuntimeError(f"incomplete backup sidecar entry for {suf} in activation journal")
    return Path(bak_str), bak_sha


def _load_and_validate_journal(
    db_path: Path, jpath: Path,
) -> tuple[Path, str, Path, str, list[Any], dict[str, Any]]:
    try:
        raw = json.loads(jpath.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"unreadable index-repair activation journal {jpath}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema") != ACTIVATION_JOURNAL_SCHEMA:
        raise RuntimeError(f"malformed index-repair activation journal {jpath}")
    stage_raw = str(raw.get("stage_path") or "").strip()
    backup_raw = str(raw.get("backup_path") or "").strip()
    if not stage_raw or not backup_raw:
        raise RuntimeError(f"missing stage_path or backup_path in activation journal {jpath}")
    stage_path, backup_path = Path(stage_raw), Path(backup_raw)
    db_res, stage_res, backup_res = db_path.resolve(), stage_path.resolve(), backup_path.resolve()
    if len({db_res, stage_res, backup_res}) != 3 or stage_res.parent != db_res.parent:
        raise RuntimeError(
            f"malformed activation journal paths in {jpath}: "
            f"db={db_res}, stage={stage_res}, backup={backup_res}"
        )
    required_sidecars = raw.get("required_sidecars")
    backup_sidecars = raw.get("backup_sidecars")
    if not isinstance(required_sidecars, list) or not isinstance(backup_sidecars, dict):
        raise RuntimeError(f"malformed sidecar metadata in activation journal {jpath}")
    return (
        stage_path,
        str(raw.get("stage_sha256") or ""),
        backup_path,
        str(raw.get("backup_sha256") or ""),
        required_sidecars,
        backup_sidecars,
    )


def reconcile_interrupted_activation_locked(db_path: Path) -> str | None:
    """Reconcile an activation journal while the caller ALREADY holds ``activation_lock``.

    Returns ``"completed"`` if ``os.replace`` already installed the verified
    replacement, ``"restored"`` if the original DB and every required sidecar
    were restored and verified against their recorded backup hashes, or ``None``
    if no journal exists. Preserves the journal and raises ``RuntimeError`` on
    any missing backup, hash mismatch, or malformed journal.
    """
    db_path = Path(db_path)
    if db_path == Path(":memory:"):
        return None
    jpath = activation_journal_path(db_path)
    if not jpath.exists():
        return None
    stage_path, stage_sha, backup_path, backup_sha, required_sidecars, backup_sidecars = (
        _load_and_validate_journal(db_path, jpath)
    )

    if bool(stage_sha) and db_path.is_file() and file_sha256(db_path) == stage_sha:
        if stage_path.name:
            discard_stage_files(stage_path, include_db=True)
        jpath.unlink(missing_ok=True)
        _fsync_dir(db_path.parent)
        return "completed"

    _restore_and_verify(backup_path, db_path, backup_sha, "original database")
    all_sidecars = sorted({str(s) for s in required_sidecars} | {str(k) for k in backup_sidecars})
    for suf in all_sidecars:
        if suf not in ("-wal", "-shm"):
            raise RuntimeError(f"unexpected sidecar {suf!r} in activation journal {jpath}")
        side_bak, side_sha = _extract_sidecar_spec(backup_sidecars.get(suf), suf)
        _restore_and_verify(side_bak, Path(str(db_path) + suf), side_sha, f"required sidecar {suf}")

    if stage_path.name:
        discard_stage_files(stage_path, include_db=True)
    jpath.unlink(missing_ok=True)
    _fsync_dir(db_path.parent)
    return "restored"


def reconcile_interrupted_activation(db_path: Path) -> str | None:
    """Serialize with any in-flight activation, recheck the journal, and reconcile."""
    db_path = Path(db_path)
    if db_path == Path(":memory:"):
        return None
    jpath = activation_journal_path(db_path)
    if not jpath.exists():
        return None
    with activation_lock(db_path):
        return reconcile_interrupted_activation_locked(db_path)
