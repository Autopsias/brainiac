"""Per-vault backup enrollment, first-backup verification, and disposable restore drill (CONTROL-06).

Keeps enrollment state host-private under ``config.index_dir(vault)`` (never on
the vault mount a Cowork VM can write). Vault consent stays strictly separate
per ``vault_id``. Never asserts that recovery keys were copied on the owner's
behalf, never deletes any prior backup copy, and clearly separates archive
verification from a completed restore into a disposable destination.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any

from .. import config
from ..runtime import backup as _backup
from ..runtime import backup_enrollment as _state
from . import backup as _sched

ENROLLMENT_FILE = _state.ENROLLMENT_FILE
ENROLLMENT_SCHEMA = _state.ENROLLMENT_SCHEMA
enrollment_path = _state.enrollment_path
load_enrollment = _state.load_enrollment
enrollment_state = _state.enrollment_state
record_offered = _state.record_offered
mark_scheduled = _state.mark_scheduled
mark_unscheduled = _state.mark_unscheduled
_now_iso = _state._now_iso


def decline(vault: Path) -> dict[str, Any]:
    """Record an explicit owner decline for this vault so prompts do not repeat."""
    try:
        return _state.record_declined(Path(vault))
    except ValueError as exc:
        raise _sched.ConsentRequired(str(exc)) from exc


def _validate_consent_dry_run(
    vault: Path, dest: Path, *, keys_copied: bool, accept_same_device: bool
) -> None:
    """Validate consent prerequisites without writing any marker or schedule file."""
    _sched.validate_consent_target(
        vault, dest, keys_copied=keys_copied, accept_same_device=accept_same_device,
    )


def run_first_backup(
    core: Any, vault: Path, sched_data: dict[str, Any], *, today: dt.date | None = None
) -> dict[str, Any]:
    """Run and archive-verify the first encrypted backup after explicit consent."""
    vault = Path(vault)
    today = today or dt.date.today()
    today_iso = today.isoformat()
    dest = Path(sched_data["dest"])
    ok, reason, detail = _sched._destination_state(vault, dest, sched_data)
    if not ok:
        return {"status": "destination-missing", "reason": reason, "detail": detail}
    if sched_data.get("last_success") == today_iso and sched_data.get("last_verified"):
        return {
            "status": "already-current",
            "archive_verification": {
                "kind": "archive_verification",
                "verified": True,
                "reused_today": True,
                "what_it_proves": (
                    "decrypts stream, checks manifest digest, member safety, and signed "
                    "audit history without extracting files"
                ),
                "completed_restore_performed": False,
                "last_verified": sched_data["last_verified"],
            },
            "last_verified": sched_data["last_verified"],
        }
    sched_data["last_attempt"] = today_iso
    manifest, fresh_ok, drift, verified, hist_status = _sched._make_and_prove(
        core, vault, dest, sched_data
    )
    sched_data["last_verified"] = _sched._summary(verified)
    if fresh_ok:
        sched_data["last_success"] = today_iso
        sched_data.pop("last_error", None)
        sched_data.pop("last_failed_date", None)
    else:
        sched_data["last_failed_date"] = today_iso
        sched_data["last_error"] = (
            f"history not verified ({hist_status})"
            if hist_status not in ("ok", "content_drift")
            else "new copy failed its proof"
        )
    _sched._save_if_current(vault, sched_data)
    return {
        "status": "ok" if fresh_ok else "unverified",
        "archive": manifest.archive,
        "history_status": hist_status,
        "content_drift_unexplained": drift,
        "archive_verification": {
            "kind": "archive_verification",
            "verified": fresh_ok,
            "what_it_proves": (
                "decrypts stream, checks manifest digest, member safety, and signed "
                "audit history without extracting files"
            ),
            "completed_restore_performed": False,
            "archive": manifest.archive,
            "last_verified": sched_data["last_verified"],
        },
        "last_verified": sched_data["last_verified"],
    }


def _vault_snapshot(vault: Path, audit_log: Path | None) -> dict[str, str]:
    """SHA-256 snapshot of source vault notes and audit log to prove zero mutation."""
    snap: dict[str, str] = {}
    for zone in ("brain", "raw"):
        root = vault / zone
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.md")):
            if path.is_file() and not path.is_symlink():
                rel = path.relative_to(vault).as_posix()
                snap[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    if audit_log is not None and Path(audit_log).is_file():
        snap["__audit_log__"] = hashlib.sha256(Path(audit_log).read_bytes()).hexdigest()
    return snap


def _select_verified_point(
    dest: Path,
    vault: Path,
    key: bytes,
    pub: bytes,
    checkpoint: dict[str, Any] | None,
    skip: set[str],
    *,
    live_chain: bytes | None = None,
) -> tuple[dict[str, Any], list[str], bool]:
    """Find newest recovery point passing archive proof, recording corrupt skipped ones."""
    skipped_corrupt: list[str] = []
    for point in _backup.recovery_points(dest, vault):
        man_path = Path(point["manifest"])
        if man_path.name in skip:
            skipped_corrupt.append(Path(str(point.get("archive", man_path.name))).name)
            continue
        if not point.get("encrypted"):
            continue
        if _backup._records(point) <= 0:
            skipped_corrupt.append(Path(str(point.get("archive", man_path.name))).name)
            continue
        chain = _backup.proven_history(man_path, key, pub)
        if chain is not None and _backup.chain_trusted_for_recovery(
            chain, checkpoint, public_key_pem=pub, live_chain=live_chain,
        ):
            fell_back = bool(skipped_corrupt) or not _backup.history_continues(chain, checkpoint)
            selected = {
                **point,
                "archive_recorded": point.get("archive"),
                "archive": str(_backup.archive_file(man_path)),
            }
            return selected, skipped_corrupt, fell_back
        skipped_corrupt.append(Path(str(point.get("archive", man_path.name))).name)
    raise ValueError(f"no verified encrypted recovery point found in {dest}")


def _pick_sample_note(restored_dir: Path, sample_relpath: str | None) -> Path:
    if sample_relpath:
        candidate = restored_dir / sample_relpath
        if not candidate.is_file():
            raise FileNotFoundError(
                f"requested sample note {sample_relpath!r} not found in restored archive"
            )
        return candidate
    for pattern in ("brain/**/*.md", "raw/**/*.md", "**/*.md"):
        hits = sorted(p for p in restored_dir.glob(pattern) if p.is_file())
        if hits:
            return hits[0]
    raise FileNotFoundError("restored archive contains no Markdown note to verify")


def verify_restore_drill(
    core: Any,
    vault: Path,
    *,
    dest: Path | None = None,
    archive: Path | None = None,
    restore_dest: Path | None = None,
    sample_relpath: str | None = None,
) -> dict[str, Any]:
    """Run a completed restore into a disposable destination without changing ``vault``.

    Separates ``archive_verification`` (streaming decryption + digest + signed
    history check) from ``completed_restore`` (real filesystem extraction,
    sample note verification, and restored audit-chain verification).
    """
    from .. import audit as _audit
    from ..security import encryption as enc

    vault = Path(vault)
    sched = _sched.load_schedule(vault)
    if sched is not None and not _sched._vault_owns_schedule(vault, sched):
        sched = None
    key = enc.resolve_encryption_key(allow_legacy_import=False)[0]
    pub = _audit.public_key_pem(allow_legacy_import=False)
    checkpoint = (sched.get("history") if sched else None) or _sched._load_checkpoint(
        vault, config.vault_id(vault)
    )
    skip = set((sched.get("failed_manifests") if sched else None) or [])

    live_chain = (
        Path(core.audit.log_path).read_bytes()
        if core.audit is not None and Path(core.audit.log_path).is_file()
        else None
    )
    corrupt_skipped: list[str] = []
    fell_back = False
    if archive is not None:
        arc_path = Path(archive)
        stem = arc_path.name.removesuffix(".tar.gz.enc").removesuffix(".tar.gz")
        man_path = arc_path.parent / (stem + _backup.MANIFEST_SUFFIX)
        if not man_path.is_file() or _backup.proven_history(man_path, key, pub) is None:
            raise ValueError(f"archive {arc_path} failed archive verification")
        selected = {"archive": str(arc_path), "manifest": str(man_path)}
    else:
        backup_dest = Path(dest) if dest is not None else (Path(sched["dest"]) if sched else None)
        if backup_dest is None:
            raise _sched.ConsentRequired(
                "no backup destination configured; pass --dest <folder> or schedule backups first"
            )
        if sched is not None and dest is None:
            ok, reason, detail = _sched._destination_state(vault, backup_dest, sched)
            if not ok:
                raise FileNotFoundError(f"backup destination unavailable ({reason}): {detail}")
        selected, corrupt_skipped, fell_back = _select_verified_point(
            backup_dest, vault, key, pub, checkpoint, skip, live_chain=live_chain
        )

    before = _vault_snapshot(vault, core.audit.log_path)
    tmp_ctx = tempfile.TemporaryDirectory(prefix="brain-restore-drill-")
    try:
        base = Path(tmp_ctx.name)
        drill_log = base / "audit_chain.jsonl"
        drill_dir = (
            base / "vault"
            if restore_dest is None
            else Path(restore_dest).expanduser().resolve()
        )
        restored = _backup.restore_backup(
            Path(selected["archive"]),
            drill_dir,
            audit_log=drill_log,
            source_vault=vault,
            source_audit_log=core.audit.log_path,
            source_index=None,  # drill never opens or rebuilds any index
            public_key_pem=pub,
        )
        sample_file = _pick_sample_note(drill_dir, sample_relpath)
        sample_rel = sample_file.relative_to(drill_dir).as_posix()
        sample_bytes = sample_file.read_bytes()
        sample_bytes.decode("utf-8")
        sample_sha = hashlib.sha256(sample_bytes).hexdigest()
        source_sample = vault / sample_rel
        matches_source = (
            hashlib.sha256(source_sample.read_bytes()).hexdigest() == sample_sha
            if source_sample.is_file()
            else None
        )
        restored_chain = drill_log.read_bytes() if drill_log.is_file() else b""
        audit_ok = bool(restored_chain) and _backup.verify_chain_bytes(restored_chain, pub)
        audit_continues = audit_ok and _backup.chain_trusted_for_recovery(
            restored_chain, checkpoint, public_key_pem=pub, live_chain=live_chain,
        )
    finally:
        tmp_ctx.cleanup()

    after = _vault_snapshot(vault, core.audit.log_path)
    source_unchanged = before == after
    sample_verified = bool(sample_bytes)
    overall_ok = bool(sample_verified and audit_ok and audit_continues and source_unchanged)
    now = _now_iso()
    drill_summary = {
        "verified": overall_ok,
        "verified_at": now,
        "archive": selected["archive"],
        "files_restored": restored["files"],
        "sample_relpath": sample_rel,
        "sample_sha256": sample_sha,
        "sample_verified": sample_verified,
        "matches_source": matches_source,
        "audit_verified": audit_ok,
        "audit_chain_records": restored["audit_chain_records"],
        "audit_continues_checkpoint": audit_continues,
        "fell_back": fell_back,
        "corrupt_skipped": corrupt_skipped,
        "source_vault_unchanged": source_unchanged,
    }
    if sched is not None:
        sched["last_restore_drill"] = drill_summary
        _sched._save_if_current(vault, sched)
    return {
        "ok": overall_ok,
        "archive_verification": {
            "kind": "archive_verification",
            "verified": True,
            "what_it_proves": (
                "decrypts stream, checks manifest digest, member safety, and signed "
                "audit history without extracting files"
            ),
            "archive": selected["archive"],
            "manifest": selected["manifest"],
            "fell_back": fell_back,
            "corrupt_skipped": corrupt_skipped,
        },
        "completed_restore": {
            "kind": "completed_restore",
            "what_it_proves": (
                "extracts encrypted archive into a disposable folder, verifies sample "
                "note bytes on disk and restored signed audit chain without changing "
                "the source vault"
            ),
            "disposable_cleaned_up": restore_dest is None,
            **drill_summary,
        },
    }


def _init_schedule_backup(
    vpath: Path,
    backup_dest: str | os.PathLike[str],
    *,
    apply: bool,
    keys_copied: bool,
    accept_same_device: bool,
) -> dict[str, Any]:
    try:
        if not apply:
            _validate_consent_dry_run(
                vpath, Path(backup_dest), keys_copied=keys_copied,
                accept_same_device=accept_same_device,
            )
            return {
                "status": "would_schedule",
                "ok": True,
                "dest": str(Path(backup_dest).expanduser().resolve()),
                "prompt_again": False,
            }
        sched_data = _sched.consent(
            vpath, Path(backup_dest), keys_copied=keys_copied,
            accept_same_device=accept_same_device,
        )
        return {
            "status": "scheduled",
            "ok": True,
            "dest": sched_data["dest"],
            "schedule": sched_data,
            "prompt_again": False,
        }
    except _sched.ConsentRequired as exc:
        return {
            "status": "refused",
            "ok": False,
            "error": str(exc),
            "explanation": _sched.explanation(),
        }


def offer_for_init(
    vault: Path | None,
    *,
    client: str,
    apply: bool,
    backup_dest: str | os.PathLike[str] | None = None,
    keys_copied: bool = False,
    accept_same_device: bool = False,
    decline_backup: bool = False,
) -> dict[str, Any]:
    """One-time encrypted backup offer / enrollment step for ``brain init --full``."""
    if client != "host":
        if backup_dest or decline_backup:
            return {
                "status": "refused",
                "ok": False,
                "error": "backup consent is host-only (vm role never writes backup consent)",
            }
        return {
            "status": "skipped",
            "ok": True,
            "reason": "backup enrollment is host-only (vm role never writes backup consent)",
        }
    if vault is None:
        return {"status": "skipped", "ok": True, "reason": "no vault path resolved"}
    vpath = Path(vault)
    if backup_dest and decline_backup:
        return {
            "status": "refused",
            "ok": False,
            "error": "--backup-dest and --decline-backup cannot be used together",
        }
    if decline_backup:
        if not apply:
            return {"status": "would_decline", "ok": True, "prompt_again": False}
        try:
            return {"status": "declined", "ok": True, **decline(vpath)}
        except _sched.ConsentRequired as exc:
            return {"status": "refused", "ok": False, "error": str(exc)}
    if backup_dest:
        return _init_schedule_backup(
            vpath, backup_dest, apply=apply,
            keys_copied=keys_copied, accept_same_device=accept_same_device,
        )
    cur = enrollment_state(vpath)
    if cur["state"] in ("scheduled", "declined", "offered", "unscheduled"):
        return {"status": cur["state"], "ok": True, "prompt_again": False, "newly_offered": False, **cur}
    if apply:
        record_offered(vpath)
    return {
        "status": "offered",
        "ok": True,
        "prompt_again": False,
        "newly_offered": True,
        "explanation": _sched.explanation(),
        "enable_command": "brain backup --schedule --dest <off-device-folder> --keys-copied",
        "decline_command": "brain backup --decline",
    }
