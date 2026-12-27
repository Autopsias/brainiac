"""Ingest receipt lifecycle, transfer-limit enforcement, and crash reconciliation (RECEIPT-01).

Every authorized file entering the host importer — immediate or scheduled —
receives a private opaque host receipt bound to ``(vault, principal,
destination, operation)``. Receipts stay in ``processing`` until an authorized
read can find the indexed content, keep parent and child container outcomes
independent, preserve specific extraction recovery instructions, and reconcile
crashes against the Ed25519-signed audit chain.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
import stat as _stat
from pathlib import Path
from typing import Any

from .. import classification as cls
from .. import config
from .._support.quarantine_remedy import _QUARANTINE_REMEDY
from .._support.regular_file import read_regular_text
from . import handlers as H
from . import pipeline_files as files
from .receipt_store import (
    RECEIPT_SCHEMA_VERSION,
    RECONCILABLE_STATUSES,
    TransferLimits,
    canonical_vault_key,
    default_host_principal,
    effective_transfer_limits,
    expire_receipts_and_temp,
    find_reusable_receipt,
    format_utc,
    load_all_receipts,
    lookup_receipt,
    mint_receipt_id,
    normalize_principal,
    not_found_response,
    receipt_staging_dir,
    retention_days,
    save_receipt,
    update_receipt,
    utc_now,
)

__all__ = [
    "TransferLimits",
    "build_receipt_record",
    "can_authorized_read_find",
    "default_host_principal",
    "effective_transfer_limits",
    "expire_receipts_and_temp",
    "lookup_receipt",
    "lookup_receipt_with_reconcile",
    "project_receipt_status",
    "reconcile_receipts",
    "recovery_instructions_for",
    "stage_file_for_ingest",
    "validate_destination",
    "verify_media_type",
]

_SPECIFIC_REMEDIES: dict[str, str] = {
    **_QUARANTINE_REMEDY,
    "office_encrypted": (
        "This Office file is password- or rights-protected. Save an unlocked "
        "copy and submit it again, or move the quarantined file to "
        "`inbox/_quarantine/_resolved/`."
    ),
    "file_too_large": (
        "The file exceeds the effective transfer size limit. Split or compress "
        "the document below the limit and submit again."
    ),
    "transfer_limit_exceeded": (
        "The transfer exceeded the smaller of the configured and provider size "
        "limits. Reduce the file size below the effective limit and retry."
    ),
    "decompressed_limit_exceeded": (
        "Archive decompression exceeded the effective decompressed size limit. "
        "Inspect the archive locally and import safe members individually."
    ),
    "zip_bomb_suspected": (
        "Archive expansion triggered the bomb guard. Inspect the archive "
        "locally before importing individual verified files."
    ),
    "ooxml_expansion_suspected": (
        "Office archive expansion exceeded the uncompressed safety ceiling. "
        "Inspect or re-save the document cleanly before retrying."
    ),
    "batch_quota_exceeded": (
        "The batch exceeded the effective item count or total byte quota. "
        "Split the import into smaller batches and retry."
    ),
    "no_handler_for_extension": (
        "Unsupported file extension. Convert to a supported format (PDF, DOCX, "
        "PPTX, XLSX, TXT, MD, CSV, HTML, EML, ZIP, or image) and retry."
    ),
    "archive_collision": (
        "An archived original with the same target name already holds different "
        "bytes. Rename the file and resubmit."
    ),
    "note_id_collision": (
        "A raw note with the same id already holds different content. Rename "
        "the file or supersede the existing note explicitly."
    ),
    "symlink_rejected": (
        "Symlinks are never ingested. Copy the regular file bytes into the "
        "staging source and retry."
    ),
    "irregular_entry": (
        "Only regular files can be ingested. Provide a readable regular file "
        "and retry."
    ),
    "repeated_ingest_failure": (
        "Extraction failed repeatedly. Inspect the `.reason.txt` sidecar in "
        "`inbox/_quarantine/repeated_ingest_failure/`, fix the underlying "
        "issue, and resubmit."
    ),
    "nested_budget_exceeded": (
        "Nested container expansion exceeded the shared item or byte budget. "
        "Extract the needed child files and import them separately."
    ),
    "nested_depth_exceeded": (
        "Nested container depth exceeded the safety limit. Unpack the inner "
        "archive and import its files directly."
    ),
}


def recovery_instructions_for(
    reason: str, warnings: list[str] | None = None,
) -> str:
    """Return specific, actionable recovery instructions for an extraction or limit failure."""
    key = str(reason or "").strip()
    if key.startswith("missing_dependency:"):
        dep = key.split(":", 1)[1].strip() or "required parser"
        base = (
            f"Install the local dependency `{dep}` in the host environment, "
            "move the file back to `inbox/`, and run `brain sync`."
        )
    elif key.startswith("conflict_nested_propagation_failed:"):
        base = (
            "A nested tier-conflict update could not complete. Inspect the "
            "conflict record, resolve the parent/child classification, and retry."
        )
    else:
        base = _SPECIFIC_REMEDIES.get(
            key,
            "Inspect the file and its `.reason.txt` sidecar under "
            f"`inbox/_quarantine/{key or 'unknown'}/`, fix the cause, then "
            "move the file back to `inbox/` and run `brain sync`.",
        )
    clean_warnings = [H.strip_control_chars(str(w)) for w in (warnings or []) if str(w).strip()]
    if clean_warnings:
        return f"{base} Details: {'; '.join(clean_warnings[:3])}"
    return base


_EXT_MIME: dict[str, str] = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".html": "text/html",
    ".htm": "text/html",
    ".eml": "message/rfc822",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
}


def verify_media_type(data: bytes, filename: str) -> str:
    """Verify media type from received bytes and extension (never caller label)."""
    ext = Path(filename).suffix.lower()
    head = data[:16]
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        if ext in (".docx", ".pptx", ".xlsx"):
            return _EXT_MIME[ext]
        return "application/zip"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "application/x-ole-storage"
    try:
        data[:4096].decode("utf-8-sig")
    except UnicodeDecodeError:
        return "application/octet-stream"
    if ext in (".md", ".markdown", ".txt", ".csv", ".html", ".htm", ".eml"):
        return _EXT_MIME[ext]
    return "text/plain"


def validate_destination(destination: str) -> str:
    """Validate that a receipt destination is a safe relative inbox lane."""
    raw = str(destination or "inbox").strip().replace("\\", "/").strip("/")
    if not raw or raw == "inbox":
        return "inbox"
    parts = [p for p in raw.split("/") if p]
    if any(p in (".", "..") or ":" in p or "\0" in p for p in parts):
        raise ValueError(f"unsafe ingest destination: {destination!r}")
    if len(parts) in (2, 3) and parts[0] == "inbox" and parts[1] == "_deliverables":
        return "/".join(parts)
    raise ValueError(f"unsupported ingest destination: {destination!r}")


def _destination_classification(vault: Path, dest_rel: str, requested: str) -> str:
    """Apply deliverable-lane `.classification` floor (default MNPI) when staging into deliverables."""
    tier = (
        requested.strip()
        if isinstance(requested, str) and requested.strip() in cls.RANK
        else cls.DEFAULT_DENY_TIER
    )
    if not (dest_rel == "inbox/_deliverables" or dest_rel.startswith("inbox/_deliverables/")):
        return tier
    dlv_root = Path(vault) / "inbox" / "_deliverables"
    dest_dir = Path(vault) / dest_rel
    lane_tier = cls.DEFAULT_DENY_TIER
    for directory in (dest_dir, dlv_root):
        control = directory / ".classification"
        if control.is_symlink():
            break
        if control.is_file():
            try:
                raw = read_regular_text(control).strip()
            except (OSError, UnicodeDecodeError):
                raw = ""
            lane_tier = raw if raw in cls.RANK else cls.DEFAULT_DENY_TIER
            break
    return lane_tier if cls.rank(lane_tier) > cls.rank(tier) else tier


def safe_origin_name(name: str) -> str:
    """Sanitize a filename/origin so receipts never carry host paths or control chars."""
    base = Path(str(name or "file")).name
    return files.sanitize_archive_name(H.strip_control_chars(base))


def build_receipt_record(
    vault: Path,
    *,
    principal: dict[str, Any],
    destination: str,
    operation: str,
    status: str,
    sha256: str,
    size_bytes: int,
    verified_type: str,
    safe_origin: str,
    source_trust: str = "host_owner",
    classification: str = "Internal",
    warnings: list[str] | None = None,
    recovery_instructions: str = "",
    parent_receipt_id: str | None = None,
    limits: TransferLimits | None = None,
    now: _dt.datetime | None = None,
    receipt_id: str | None = None,
) -> dict[str, Any]:
    """Construct a host receipt record ready for atomic persistence."""
    ts_dt = utc_now(now)
    ts = format_utc(ts_dt)
    exp = format_utc(ts_dt + _dt.timedelta(days=retention_days()))
    tier = (
        classification.strip()
        if isinstance(classification, str) and classification.strip() in cls.RANK
        else cls.DEFAULT_DENY_TIER
    )
    eff_limits = limits or effective_transfer_limits()
    return {
        "receipt_id": receipt_id or mint_receipt_id(),
        "version": RECEIPT_SCHEMA_VERSION,
        "vault": canonical_vault_key(vault),
        "principal": dict(principal),
        "destination": destination,
        "operation": str(operation or "ingest_dropzone"),
        "status": status,
        "stage": status,
        "sha256": sha256,
        "received_at": ts,
        "updated_at": ts,
        "expires_at": exp,
        "size_bytes": int(size_bytes),
        "verified_type": verified_type,
        "safe_origin": safe_origin,
        "source_trust": str(source_trust or "host_owner"),
        "classification": tier,
        "warnings": [H.strip_control_chars(str(w)) for w in (warnings or []) if str(w).strip()],
        "recovery_instructions": recovery_instructions,
        "reason": "",
        "note_id": None,
        "archived_origin": None,
        "signed": False,
        "parent_receipt_id": parent_receipt_id,
        "child_receipt_ids": [],
        "limits_applied": eff_limits.as_dict(),
    }


def _stream_source_to_staging(
    source_path: Path,
    staging_path: Path,
    *,
    max_file_bytes: int,
    remaining_batch_bytes: int,
) -> tuple[str, int, bytes, str | None]:
    """Stream regular file bytes with ``O_NOFOLLOW``, enforcing limits before & during copy.

    Returns ``(sha256, size_bytes, head_sample, error_reason)``.
    """
    if source_path.is_symlink():
        return "", 0, b"", "symlink_rejected"
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(source_path, flags)
    except OSError:
        return "", 0, b"", "irregular_entry"
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            return "", 0, b"", "irregular_entry"
        # Pre-transfer limit checks against fstat size.
        if st.st_size > max_file_bytes:
            return "", int(st.st_size), b"", "transfer_limit_exceeded"
        if st.st_size > remaining_batch_bytes:
            return "", int(st.st_size), b"", "batch_quota_exceeded"

        hasher = hashlib.sha256()
        total = 0
        head = bytearray()
        out_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        out_fd = os.open(staging_path, out_flags, 0o600)
        try:
            with os.fdopen(out_fd, "wb") as handle:
                while True:
                    chunk = os.read(fd, 1 << 16)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_file_bytes:
                        return "", total, bytes(head), "transfer_limit_exceeded"
                    if total > remaining_batch_bytes:
                        return "", total, bytes(head), "batch_quota_exceeded"
                    if len(head) < 4096:
                        head.extend(chunk[: 4096 - len(head)])
                    hasher.update(chunk)
                    handle.write(chunk)
        except Exception:  # noqa: BLE001 — clean partial staging bytes on any write/limit abort
            staging_path.unlink(missing_ok=True)
            raise
    finally:
        os.close(fd)
    return hasher.hexdigest(), total, bytes(head), None


def stage_file_for_ingest(
    vault: Path,
    source_path: str | Path,
    *,
    principal: Any,
    destination: str = "inbox",
    operation: str = "ingest_immediate",
    provider_limits: dict[str, int] | TransferLimits | None = None,
    configured_limits: TransferLimits | None = None,
    batch_state: dict[str, int] | None = None,
    source_trust: str = "host_owner",
    classification: str = "Internal",
    core: Any = None,
    now: _dt.datetime | None = None,
) -> dict[str, Any]:
    """Stage an authorized file into the host importer and issue a private receipt first.

    Enforces the smaller of configured and provider limits before and during
    transfer. Reuses an existing non-expired receipt for retries of the same
    ``(vault, principal, destination, sha256)`` without creating a second copy.
    """
    norm_principal = normalize_principal(principal)
    if norm_principal is None:
        raise PermissionError("caller identity is unavailable; refusing receipt issuance")
    dest_rel = validate_destination(destination)
    eff_classification = _destination_classification(vault, dest_rel, classification)
    eff = effective_transfer_limits(
        provider_limits=provider_limits, configured_limits=configured_limits,
    )
    src = Path(source_path)
    origin_name = safe_origin_name(src.name)
    batch = batch_state if batch_state is not None else {"items": 0, "bytes": 0}

    # Pre-transfer batch item quota check.
    if batch.get("items", 0) + 1 > eff.max_batch_items:
        rec = build_receipt_record(
            vault,
            principal=norm_principal,
            destination=dest_rel,
            operation=operation,
            status="failed",
            sha256="",
            size_bytes=0,
            verified_type="application/octet-stream",
            safe_origin=origin_name,
            source_trust=source_trust,
            classification=eff_classification,
            recovery_instructions=recovery_instructions_for("batch_quota_exceeded"),
            limits=eff,
            now=now,
        )
        rec["reason"] = "batch_quota_exceeded"
        return save_receipt(vault, rec)

    staging_dir = receipt_staging_dir(vault, create=True)
    rid = mint_receipt_id()
    staging_path = staging_dir / f"{rid}.stage"
    remaining_batch_bytes = max(0, eff.max_batch_bytes - int(batch.get("bytes", 0)))
    sha, size_bytes, head_sample, err = _stream_source_to_staging(
        src,
        staging_path,
        max_file_bytes=eff.max_file_bytes,
        remaining_batch_bytes=remaining_batch_bytes,
    )
    if err is not None:
        staging_path.unlink(missing_ok=True)
        rec = build_receipt_record(
            vault,
            principal=norm_principal,
            destination=dest_rel,
            operation=operation,
            status="failed",
            sha256=sha,
            size_bytes=size_bytes,
            verified_type=verify_media_type(head_sample, origin_name)
            if head_sample
            else "application/octet-stream",
            safe_origin=origin_name,
            source_trust=source_trust,
            classification=eff_classification,
            recovery_instructions=recovery_instructions_for(err),
            limits=eff,
            now=now,
            receipt_id=rid,
        )
        rec["reason"] = err
        return save_receipt(vault, rec)

    # Retries reuse one outcome and one receipt (always rechecking live index access).
    existing = find_reusable_receipt(
        vault,
        principal=norm_principal,
        destination=dest_rel,
        sha256=sha,
        now=now,
        check_access=True,
        core=core,
    )
    if existing is not None and existing.get("status") in (
        "received", "processing", "indexed", "duplicate", "awaiting_review",
    ):
        existing_rid = str(existing["receipt_id"])
        if existing.get("status") == "received" and not existing.get("staged_file"):
            dest_dir = Path(vault) / dest_rel
            dest_dir.mkdir(parents=True, exist_ok=True)
            already_staged = _find_existing_staged_copy(dest_dir, sha)
            old_temp = existing.get("temp_path")
            if already_staged is not None:
                staging_path.unlink(missing_ok=True)
                staged_name = already_staged.name
            else:
                target = files.unique_destination(dest_dir, origin_name)
                files.move_path(staging_path, target, levels=2)
                batch["items"] = int(batch.get("items", 0)) + 1
                batch["bytes"] = int(batch.get("bytes", 0)) + size_bytes
                staged_name = target.name
            if isinstance(old_temp, str) and old_temp and old_temp != str(staging_path):
                Path(old_temp).unlink(missing_ok=True)
            updated = update_receipt(
                vault,
                existing_rid,
                {"temp_path": None, "staged_file": staged_name},
                now=now,
            )
            return {k: v for k, v in (updated or existing).items() if k != "temp_path"}
        staging_path.unlink(missing_ok=True)
        return {k: v for k, v in existing.items() if k != "temp_path"}

    # Issue and persist private opaque receipt BEFORE acknowledging a stable copy.
    rec = build_receipt_record(
        vault,
        principal=norm_principal,
        destination=dest_rel,
        operation=operation,
        status="received",
        sha256=sha,
        size_bytes=size_bytes,
        verified_type=verify_media_type(head_sample, origin_name),
        safe_origin=origin_name,
        source_trust=source_trust,
        classification=eff_classification,
        limits=eff,
        now=now,
        receipt_id=rid,
    )
    rec["temp_path"] = str(staging_path)
    save_receipt(vault, rec)

    dest_dir = Path(vault) / dest_rel
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = files.unique_destination(dest_dir, origin_name)
    files.move_path(staging_path, target, levels=2)
    batch["items"] = int(batch.get("items", 0)) + 1
    batch["bytes"] = int(batch.get("bytes", 0)) + size_bytes
    updated = update_receipt(vault, rid, {"temp_path": None, "staged_file": target.name}, now=now)
    return {k: v for k, v in (updated or rec).items() if k != "temp_path"}


def _find_existing_staged_copy(dest_dir: Path, expected_sha: str) -> Path | None:
    """Return a file already in ``dest_dir`` matching ``expected_sha``, if any."""
    if not expected_sha or not dest_dir.is_dir():
        return None
    for entry in sorted(dest_dir.iterdir()):
        if not entry.is_file() or entry.is_symlink() or entry.name.startswith("."):
            continue
        try:
            if files.sha256_bytes(files.read_nofollow(entry)) == expected_sha:
                return entry
        except (files.ReadRefused, OSError):
            continue
    return None


def can_authorized_read_find(core: Any, note_id: str, principal: Any) -> bool:
    """Return True only when an authorized read of the index finds ``note_id``'s content."""
    caller = normalize_principal(principal)
    if caller is None or not note_id or core is None:
        return False
    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if conn is None or not callable(getattr(conn, "execute", None)):
        return False
    try:
        row = conn.execute(
            "SELECT classification, body FROM notes WHERE id=?", (note_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001 — unindexed/unreadable means not yet indexed
        return False
    if row is None:
        return False
    tier = row[0]
    body = row[1]
    if not isinstance(tier, str) or tier.strip() not in cls.RANK:
        return False
    if cls.rank(tier.strip()) > cls.rank(caller["max_tier"]):
        return False
    return bool(str(body or "").strip())


def _verified_signed_raw_notes(vault: Path) -> dict[str, str]:
    """Return ``{raw_relpath: signed_content_sha256}`` from the verified audit chain."""
    from ..audit import AuditChain

    log_path = config.default_audit_log(vault)
    if not log_path.is_file():
        return {}
    chain = AuditChain(log_path, vault=vault)
    try:
        verdict = chain.verify()
    except Exception:  # noqa: BLE001 — fail closed if chain cannot verify
        return {}
    if verdict.get("status") != "ok":
        return {}
    latest = chain.latest_signed_hashes()
    return {
        rel: csha
        for rel, csha in latest.items()
        if rel.startswith("raw/") and rel.endswith(".md") and csha
    }


def _match_signed_note_for_original_sha(
    vault: Path, original_sha: str, signed_raw: dict[str, str],
) -> tuple[str, str, str] | None:
    """Find ``(slug, origin_rel, classification)`` for ``original_sha`` backed by a signed raw note."""
    from .. import frontmatter as fm
    from ..notes import sha256_file

    if not original_sha or not signed_raw:
        return None
    raw_dir = vault / "raw"
    if not raw_dir.is_dir():
        return None
    for rel, signed_csha in signed_raw.items():
        note_path = vault / rel
        if not note_path.is_file():
            continue
        try:
            if sha256_file(note_path) != signed_csha:
                continue
            text = read_regular_text(note_path)
        except (OSError, UnicodeDecodeError):
            continue
        meta, _ = fm.parse_text(text)
        origin = str(meta.get("origin") or "")
        if not origin or origin.startswith("/") or ".." in Path(origin).parts:
            continue
        orig_path = vault / origin
        if not orig_path.is_file() or orig_path.is_symlink():
            continue
        try:
            orig_sha = files.sha256_bytes(files.read_nofollow(orig_path))
        except (files.ReadRefused, OSError):
            continue
        if orig_sha == original_sha:
            tier = str(meta.get("classification") or cls.DEFAULT_DENY_TIER)
            return Path(rel).stem, origin, tier
    return None


def reconcile_receipts(
    core: Any, *, now: _dt.datetime | None = None,
) -> dict[str, Any]:
    """Reconcile interrupted/pending receipts against signed records and authorized reads."""
    vault = Path(core.vault)
    all_receipts = load_all_receipts(vault)
    signed_raw = _verified_signed_raw_notes(vault)
    manifest = files.load_manifest(vault)
    manifest_changed = False
    stats = {"checked": 0, "reconciled_signed": 0, "promoted_indexed": 0}

    for rid, rec in all_receipts.items():
        if rec.get("status") not in RECONCILABLE_STATUSES:
            continue
        stats["checked"] += 1
        note_id = rec.get("note_id")
        sha = str(rec.get("sha256") or "")
        updates: dict[str, Any] = {}

        if not note_id and sha:
            matched = _match_signed_note_for_original_sha(vault, sha, signed_raw)
            if matched is not None:
                slug, origin_rel, tier = matched
                note_id = slug
                existing_tier = str(rec.get("classification") or "").strip()
                kept_tier = (
                    existing_tier
                    if existing_tier in cls.RANK and cls.rank(existing_tier) >= cls.rank(tier)
                    else tier
                )
                updates.update({
                    "note_id": slug,
                    "archived_origin": origin_rel,
                    "classification": kept_tier,
                    "signed": True,
                    "status": "processing",
                    "stage": "written_pending_index",
                })
                stats["reconciled_signed"] += 1

        if note_id and sha and manifest.get(sha) != str(note_id):
            manifest[sha] = str(note_id)
            manifest_changed = True

        if note_id and can_authorized_read_find(core, str(note_id), rec.get("principal")):
            updates.update({
                "note_id": str(note_id),
                "signed": True,
                "status": "indexed",
                "stage": "indexed",
            })
            stats["promoted_indexed"] += 1

        if updates:
            update_receipt(vault, rid, updates, now=now)

    if manifest_changed:
        files.save_manifest(vault, manifest)
    return stats


def _next_action_for_receipt(
    status: str,
    *,
    note_id: str | None,
    reason: str,
    warnings: list[str],
    recovery: str,
) -> str:
    if status == "indexed":
        if note_id:
            return f"Indexed and retrievable as {note_id}. Use get(id={note_id!r}) or search to read it."
        return "Indexed and retrievable. Use search to read it."
    if status == "received":
        return (
            "Received copy is waiting for host ingest. Not yet indexed or retrievable; "
            "recheck receipt_status after host ingest runs."
        )
    if status == "processing":
        return (
            "Host ingest is still processing this file; not yet retrievable. "
            "Recheck receipt_status after indexing finishes."
        )
    if status == "duplicate":
        if note_id:
            return f"Duplicate of existing indexed note {note_id}. Use get(id={note_id!r}) or search to read it."
        return "Duplicate of an already imported file. Search the vault to locate the existing note."
    if status == "quarantined":
        return recovery or recovery_instructions_for(reason, warnings)
    if status == "awaiting_review":
        return (
            "Awaiting owner review (such as a tier conflict). "
            "Check exceptions or resolve the review item on the host."
        )
    if status == "skipped":
        return recovery or "Skipped by host ingest rules. Review the reason before resubmitting an eligible file."
    if status == "failed":
        return recovery or recovery_instructions_for(reason, warnings)
    return "Check receipt_status again after host ingest updates this receipt."


_HOST_PATH_RE = re.compile(
    r"(?:"
    r"\\\\[^\s'\",;)\]]+\\[^\r\n'\",;)\]]*"
    r"|[A-Za-z]:\\[^\r\n'\",;)\]]+"
    r"|(?<![A-Za-z0-9_])/(?:[A-Za-z0-9._ -]+/)+(?:[A-Za-z0-9._-]+(?:\s+[A-Za-z0-9._-]+)*\.[A-Za-z0-9]{1,8}|[A-Za-z0-9._-]+)"
    r")"
)


def _redact_host_paths(text: str) -> str:
    if not text:
        return text
    return _HOST_PATH_RE.sub("[path]", text)


def project_receipt_status(lookup_result: dict[str, Any]) -> dict[str, Any]:
    """Project a host receipt lookup into a safe external status response.

    Strips host-private paths and principal identifiers, distinguishes indexed
    notes from received/processing copies, and returns an identical not-found
    payload for missing, foreign, expired, or revoked receipts.
    """
    rid = str((lookup_result or {}).get("receipt_id") or "")
    if not isinstance(lookup_result, dict) or not lookup_result.get("found"):
        return {
            "found": False,
            "receipt_id": rid,
            "next_action": (
                "No accessible receipt matched that identifier. Verify the opaque "
                "receipt ID or stage a file through your authorized local intake folder."
            ),
        }
    rec = lookup_result.get("receipt")
    if not isinstance(rec, dict):
        return project_receipt_status({"found": False, "receipt_id": rid})
    try:
        destination = validate_destination(str(rec.get("destination") or ""))
    except ValueError:
        return project_receipt_status({"found": False, "receipt_id": rid})

    status = str(rec.get("status") or "")
    note_id = str(rec["note_id"]) if isinstance(rec.get("note_id"), str) and rec.get("note_id") else None
    reason = _redact_host_paths(str(rec.get("reason") or ""))
    warnings = [_redact_host_paths(str(w)) for w in (rec.get("warnings") or []) if str(w).strip()]
    recovery = _redact_host_paths(str(rec.get("recovery_instructions") or ""))
    if status in ("quarantined", "failed") and not recovery:
        recovery = _redact_host_paths(recovery_instructions_for(reason, warnings))

    projected: dict[str, Any] = {
        "receipt_id": str(rec.get("receipt_id") or rid),
        "status": status,
        "stage": str(rec.get("stage") or status),
        "indexed": status == "indexed",
        "retrievable": bool(status == "indexed" or (status == "duplicate" and note_id)),
        "destination": destination,
        "operation": str(rec.get("operation") or ""),
        "safe_origin": str(rec.get("safe_origin") or ""),
        "verified_type": str(rec.get("verified_type") or ""),
        "size_bytes": int(rec.get("size_bytes") or 0),
        "sha256": str(rec.get("sha256") or ""),
        "classification": str(rec.get("classification") or ""),
        "signed": bool(rec.get("signed", False)),
        "note_id": note_id,
        "received_at": str(rec.get("received_at") or ""),
        "updated_at": str(rec.get("updated_at") or ""),
        "expires_at": str(rec.get("expires_at") or ""),
        "reason": reason,
        "warnings": warnings,
        "recovery_instructions": recovery,
        "child_receipt_ids": [str(c) for c in (rec.get("child_receipt_ids") or []) if str(c).strip()],
        "transformed": bool(rec.get("transformed", False)),
        "provenance_verified": bool(rec.get("provenance_verified", False)),
    }
    if isinstance(rec.get("parent_receipt_id"), str) and rec.get("parent_receipt_id"):
        projected["parent_receipt_id"] = rec["parent_receipt_id"]
    if isinstance(rec.get("transformation"), str) and rec.get("transformation"):
        projected["transformation"] = rec["transformation"]
    if isinstance(rec.get("original_sha256"), str) and rec.get("original_sha256"):
        projected["original_sha256"] = rec["original_sha256"]

    return {
        "found": True,
        "receipt_id": projected["receipt_id"],
        "receipt": projected,
        "next_action": _redact_host_paths(
            _next_action_for_receipt(
                status, note_id=note_id, reason=reason, warnings=warnings, recovery=recovery,
            )
        ),
    }


def lookup_receipt_with_reconcile(
    core: Any,
    receipt_id: str,
    principal: Any,
    *,
    now: _dt.datetime | None = None,
) -> dict[str, Any]:
    """Recheck caller access, reconcile if pending, and return receipt or uniform not-found."""
    caller = normalize_principal(principal)
    if caller is None:
        return not_found_response(receipt_id)
    vault = Path(core.vault)
    initial = lookup_receipt(vault, receipt_id, caller, core=core, now=now)
    if not initial.get("found"):
        return initial
    rec = initial["receipt"]
    if rec.get("status") in RECONCILABLE_STATUSES:
        reconcile_receipts(core, now=now)
        return lookup_receipt(vault, receipt_id, caller, core=core, now=now)
    return initial
