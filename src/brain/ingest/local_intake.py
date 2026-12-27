"""Explicit local intake from authorized workspaces and connector downloads (LOCAL-01).

A person selects ONE file from a local workspace or connector download folder
and copies only that completed regular file into a dedicated off-vault intake
folder. The host claims only completed regular files from that intake folder,
issues a private host receipt, routes generated documents through the existing
project deliverables path, and leaves all working files, adjacent downloads,
and unrelated folders untouched.
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import secrets
import stat as _stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..runtime.pathkey import same_path
from . import handlers as H
from . import pipeline
from . import pipeline_common as common
from . import receipt_store
from . import receipts

LOCAL_INTAKE_ENV = "BRAIN_LOCAL_INTAKE_DIR"
AUTHORIZED_VM_INTAKE_DIRS_ENV = "BRAIN_AUTHORIZED_VM_INTAKE_DIRS"
_FORBIDDEN_INTAKE_BASENAMES: frozenset[str] = frozenset({
    "downloads",
    "connector-downloads",
})
_FORBIDDEN_HOME_SUBPATHS: tuple[tuple[str, ...], ...] = (
    ("Downloads",),
    (".claude",),
    (".codex",),
    (".cursor",),
    (".config", "Claude"),
    ("Library", "Caches"),
    ("Library", "Application Support", "Claude"),
)


def _is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def is_forbidden_intake_dir(
    path: str | os.PathLike[str],
    vault: str | os.PathLike[str] | None = None,
) -> str | None:
    """Return a refusal reason if ``path`` cannot serve as a dedicated intake folder."""
    raw = str(path or "").strip()
    if not raw or "\0" in raw:
        return "invalid_intake_dir"
    cand = Path(raw).expanduser()
    if cand.is_symlink():
        return "symlink_rejected"
    try:
        resolved = cand.resolve(strict=False)
    except OSError:
        return "invalid_intake_dir"
    if resolved == resolved.parent:
        return "forbidden_intake_root"
    home = Path.home().resolve(strict=False)
    if resolved == home:
        return "forbidden_intake_root"
    if vault is not None:
        try:
            vroot = Path(vault).expanduser().resolve(strict=False)
        except OSError:
            return "invalid_vault_path"
        if _is_within(resolved, vroot):
            return "intake_inside_vault"
    if resolved.name.lower() in _FORBIDDEN_INTAKE_BASENAMES:
        return "forbidden_downloads_dir"
    for parts in _FORBIDDEN_HOME_SUBPATHS:
        forbidden = home.joinpath(*parts)
        if _is_within(resolved, forbidden):
            return (
                "forbidden_downloads_dir"
                if parts == ("Downloads",)
                else "forbidden_chat_cache"
            )
    return None


def validate_dedicated_intake_dir(
    path: str | os.PathLike[str],
    vault: str | os.PathLike[str] | None = None,
    *,
    create: bool = False,
) -> Path:
    """Validate and return a dedicated off-vault intake directory."""
    reason = is_forbidden_intake_dir(path, vault=vault)
    if reason is not None:
        raise ValueError(f"{reason}: {path}")
    cand = Path(str(path)).expanduser()
    if cand.exists() and not cand.is_dir():
        raise ValueError(f"intake_not_directory: {path}")
    if create and not cand.exists():
        cand.mkdir(parents=True, exist_ok=True)
        try:
            # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions  # noqa: ERA001
            os.chmod(cand, 0o700)  # owner-only directory permissions (stricter than 0o644)
        except OSError:
            pass
    if cand.is_symlink():
        raise ValueError(f"symlink_rejected: {path}")
    return cand


def authorized_vm_intake_dirs() -> list[Path]:
    """Configured intake directories that a VM leg is authorized to stage into."""
    raw = os.environ.get(AUTHORIZED_VM_INTAKE_DIRS_ENV, "").strip()
    if not raw:
        return []
    return [Path(e.strip()).expanduser() for e in raw.split(os.pathsep) if e.strip()]

ACK_DIRNAME = ".brain-acks"
TMP_PREFIX = ".intake-"
PARTIAL_SUFFIXES: frozenset[str] = frozenset({
    ".part",
    ".crdownload",
    ".download",
    ".tmp",
    ".partial",
    ".swp",
    ".inprogress",
})

_RENAME_EXCL_DARWIN = 0x00000004
_RENAME_NOREPLACE_LINUX = 1


class IntakeError(RuntimeError):
    """Raised when a local intake copy or claim violates safety invariants."""

    def __init__(
        self,
        reason: str,
        detail: str = "",
        *,
        manual_copy_instructions: str | None = None,
    ) -> None:
        self.reason = reason
        self.detail = detail or reason
        self.manual_copy_instructions = manual_copy_instructions
        super().__init__(f"{reason}: {self.detail}" if detail else reason)


def _is_partial_filename(name: str) -> bool:
    if not name or name.startswith(".") or name.startswith("~$"):
        return True
    return Path(name).suffix.lower() in PARTIAL_SUFFIXES


def _validate_single_segment(raw: str, *, reason: str, allow_partial: bool = False) -> str:
    text = str(raw or "").strip()
    if (
        not text
        or "\0" in text
        or "/" in text
        or "\\" in text
        or text in (".", "..")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)
    ):
        raise IntakeError(reason, f"unsafe name: {raw!r}")
    if not allow_partial and _is_partial_filename(text):
        raise IntakeError("partial_transfer", f"incomplete or hidden filename rejected: {raw!r}")
    return text


def _validate_project_name(project: str) -> str:
    clean = _validate_single_segment(project, reason="invalid_project_name")
    if clean.startswith("_") or ":" in clean:
        raise IntakeError("invalid_project_name", f"invalid project name: {project!r}")
    return clean


def _pin_dir_nofollow(directory: Path) -> int:
    if not hasattr(os, "O_DIRECTORY"):
        if directory.is_symlink():
            raise IntakeError("symlink_rejected", f"symlinked directory refused: {directory}")
        raise IntakeError("unsupported_platform", "O_DIRECTORY unavailable")
    try:
        return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise IntakeError("symlink_rejected", f"symlinked directory refused: {directory}") from exc
        if exc.errno == errno.ENOENT:
            raise IntakeError("intake_dir_missing", f"directory does not exist: {directory}") from exc
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise IntakeError("intake_not_writable", f"cannot open directory: {directory}") from exc
        raise IntakeError("intake_open_failed", str(exc)) from exc


def _load_noreplace_rename():
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None
    sym, flag = (
        ("renameatx_np", _RENAME_EXCL_DARWIN)
        if sys.platform == "darwin"
        else ("renameat2", _RENAME_NOREPLACE_LINUX)
    )
    fn = getattr(libc, sym, None)
    if fn is None:
        return None
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    return fn, flag


def _atomic_publish_no_clobber(ifd: int, tmp_name: str, target_name: str) -> None:
    """Atomically publish ``tmp_name`` to ``target_name`` without overwriting collisions."""
    noreplace = _load_noreplace_rename()
    if noreplace is not None:
        fn, flag = noreplace
        ctypes.set_errno(0)
        rc = fn(ifd, os.fsencode(tmp_name), ifd, os.fsencode(target_name), flag)
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise IntakeError("intake_collision", f"{target_name!r} already exists in intake")
        if err != errno.ENOTSUP:
            raise IntakeError("intake_publish_failed", os.strerror(err))
    try:
        os.link(tmp_name, target_name, src_dir_fd=ifd, dst_dir_fd=ifd, follow_symlinks=False)
    except FileExistsError as exc:
        raise IntakeError("intake_collision", f"{target_name!r} already exists in intake") from exc
    except OSError as exc:
        raise IntakeError("intake_publish_failed", str(exc)) from exc
    os.unlink(tmp_name, dir_fd=ifd)


def _check_source_traversal_and_roots(
    source_path: str | os.PathLike[str],
    allowed_roots: Sequence[str | os.PathLike[str]] | None,
) -> Path:
    raw = os.fspath(source_path) if source_path is not None else ""
    if not isinstance(raw, str):
        raw = os.fsdecode(raw)
    if not raw or not raw.strip() or "\0" in raw:
        raise IntakeError("traversal_rejected", "empty or NUL source path")
    src = Path(raw).expanduser()
    if ".." in src.parts:
        raise IntakeError("traversal_rejected", f"parent traversal rejected: {source_path!r}")
    if src.is_symlink():
        raise IntakeError("symlink_rejected", f"symlink source rejected: {src.name}")
    if allowed_roots is not None:
        roots = [Path(r).expanduser().resolve(strict=False) for r in allowed_roots]
        if not roots:
            raise IntakeError("workspace_not_authorized", "no authorized workspace roots supplied")
        parent_res = src.parent.resolve(strict=False)
        matched_root: Path | None = None
        for root in roots:
            try:
                rel_parent = parent_res.relative_to(root)
                matched_root = root
                break
            except ValueError:
                continue
        if matched_root is None:
            raise IntakeError(
                "workspace_not_authorized",
                f"source is outside authorized workspaces: {src.name}",
            )
        # Reject any symlinked intermediate component inside the authorized root.
        cur = matched_root
        for part in rel_parent.parts:
            cur = cur / part
            if cur.is_symlink():
                raise IntakeError("symlink_rejected", f"symlinked parent rejected: {cur.name}")
    return src


def _stat_identity(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _manual_copy_hint(filename: str, intake_path: Path) -> str:
    return (
        f"Client cannot write to {intake_path}. Manually copy `{filename}` "
        f"into `{intake_path}` and run `brain ingest --intake-dir {intake_path} --json` on the host."
    )


def _authorize_intake_dir(
    intake_dir: str | os.PathLike[str],
    *,
    vault: str | os.PathLike[str] | None,
    role: str,
    create: bool,
) -> Path:
    try:
        intake_path = validate_dedicated_intake_dir(
            intake_dir, vault=vault, create=create,
        )
    except ValueError as exc:
        msg = str(exc)
        reason = msg.split(":", 1)[0].strip() if ":" in msg else "invalid_intake_dir"
        raise IntakeError(reason, msg) from exc
    if role == "vm":
        allowed_vm = authorized_vm_intake_dirs()
        if not allowed_vm or not any(same_path(intake_path, d) for d in allowed_vm):
            raise IntakeError(
                "vm_intake_not_authorized",
                f"intake directory is not authorized for VM staging: {intake_path}",
            )
        if not intake_path.is_dir():
            raise IntakeError("intake_dir_missing", f"VM staging target missing: {intake_path}")
    return intake_path


def _open_verified_source(src: Path) -> tuple[int, int, os.stat_result]:
    """Open ``src`` via a pinned parent fd, verifying regular non-linked file."""
    pfd = _pin_dir_nofollow(src.parent)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        sfd = os.open(src.name, flags, dir_fd=pfd)
    except FileNotFoundError as exc:
        os.close(pfd)
        raise IntakeError("source_expired", f"selected file is no longer available: {src.name}") from exc
    except OSError as exc:
        os.close(pfd)
        if exc.errno == errno.ELOOP:
            raise IntakeError("symlink_rejected", f"symlink source rejected: {src.name}") from exc
        raise IntakeError("source_unreadable", str(exc)) from exc
    try:
        st0 = os.fstat(sfd)
        if not _stat.S_ISREG(st0.st_mode):
            raise IntakeError("special_file_rejected", f"not a regular file: {src.name}")
        if st0.st_nlink > 1:
            raise IntakeError("hardlink_rejected", f"hardlinked file rejected: {src.name}")
    except BaseException:
        os.close(sfd)
        os.close(pfd)
        raise
    return pfd, sfd, st0


def _stream_and_verify_copy(
    sfd: int,
    pfd: int,
    src_name: str,
    st0: os.stat_result,
    ifd: int,
    tmp_name: str,
    *,
    max_bytes: int,
    intake_path: Path,
) -> tuple[str, int, bytes]:
    """Copy ``sfd`` into an exclusive temp file under ``ifd``, verifying identity throughout."""
    if st0.st_size > max_bytes:
        raise IntakeError("transfer_limit_exceeded", f"file exceeds {max_bytes}-byte limit")
    out_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        ofd = os.open(tmp_name, out_flags, 0o600, dir_fd=ifd)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise IntakeError(
                "intake_not_writable",
                f"cannot write to intake folder: {intake_path}",
                manual_copy_instructions=_manual_copy_hint(src_name, intake_path),
            ) from exc
        raise IntakeError("intake_stage_failed", str(exc)) from exc
    hasher = hashlib.sha256()
    head = bytearray()
    total = 0
    try:
        with os.fdopen(ofd, "wb") as handle:
            while True:
                chunk = os.read(sfd, 1 << 16)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise IntakeError(
                        "transfer_limit_exceeded", f"file exceeded {max_bytes}-byte limit during copy",
                    )
                if len(head) < 4096:
                    head.extend(chunk[: 4096 - len(head)])
                hasher.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        st1 = os.fstat(sfd)
        try:
            st_cur = os.stat(src_name, dir_fd=pfd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise IntakeError("source_expired", f"selected file vanished during copy: {src_name}") from exc
        expected_id = _stat_identity(st0)
        if _stat_identity(st1) != expected_id or _stat_identity(st_cur) != expected_id or total != st0.st_size:
            raise IntakeError("partial_transfer", f"source changed during copy: {src_name}")
    except BaseException:
        try:
            os.unlink(tmp_name, dir_fd=ifd)
        except OSError:
            pass
        raise
    return hasher.hexdigest(), total, bytes(head)


def copy_selected_to_intake(
    source_path: str | os.PathLike[str],
    intake_dir: str | os.PathLike[str],
    *,
    vault: str | os.PathLike[str] | None = None,
    allowed_roots: Sequence[str | os.PathLike[str]] | None = None,
    target_name: str | None = None,
    transformation: str | None = None,
    original_sha256: str | None = None,
    expected_sha256: str | None = None,
    role: str = "host",
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Explicitly copy ONE selected regular file into the dedicated intake folder.

    Uses an exclusive temporary file, verifies source identity before and after
    streaming, preserves the digest of the actual copied bytes, never infers
    verified origin from the path, and publishes atomically without clobbering
    collisions. Leaves the original file and all adjacent files untouched.
    """
    intake_path = _authorize_intake_dir(
        intake_dir, vault=vault, role=role, create=(role == "host"),
    )
    if role == "vm" and not allowed_roots:
        raise IntakeError(
            "workspace_not_authorized", "VM staging requires explicit --allowed-root",
        )
    src = _check_source_traversal_and_roots(source_path, allowed_roots)
    if _is_partial_filename(src.name):
        raise IntakeError("partial_transfer", f"incomplete or hidden file rejected: {src.name}")
    dest_name = _validate_single_segment(target_name or src.name, reason="traversal_rejected")
    limit = max_bytes if max_bytes is not None else common.MAX_INGEST_BYTES

    pfd, sfd, st0 = _open_verified_source(src)
    ifd: int | None = None
    tmp_name = f"{TMP_PREFIX}{secrets.token_hex(8)}.tmp"
    try:
        ifd = _pin_dir_nofollow(intake_path)
        copied_sha, total, head_sample = _stream_and_verify_copy(
            sfd, pfd, src.name, st0, ifd, tmp_name, max_bytes=limit, intake_path=intake_path,
        )
        if expected_sha256 is not None:
            claimed = str(expected_sha256).strip().lower()
            if claimed and claimed != copied_sha:
                try:
                    os.unlink(tmp_name, dir_fd=ifd)
                except OSError:
                    pass
                raise IntakeError(
                    "digest_mismatch",
                    "copied bytes do not match claimed digest; a transformed copy cannot claim the original digest",
                )
        try:
            _atomic_publish_no_clobber(ifd, tmp_name, dest_name)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=ifd)
            except OSError:
                pass
            raise
    finally:
        os.close(sfd)
        os.close(pfd)
        if ifd is not None:
            os.close(ifd)

    orig_sha = str(original_sha256).strip().lower() if original_sha256 else None
    trans_label = H.strip_control_chars(str(transformation).strip()) if transformation else None
    transformed = bool(trans_label or (orig_sha and orig_sha != copied_sha))
    return {
        "staged": True,
        "intake_dir": str(intake_path),
        "intake_file": dest_name,
        "intake_path": str(intake_path / dest_name),
        "sha256": copied_sha,
        "size_bytes": total,
        "verified_type": receipts.verify_media_type(head_sample, dest_name),
        "source_trust": "vm_staged_intake" if role == "vm" else "local_intake",
        "provenance_verified": False,
        "transformed": transformed,
        "transformation": trans_label,
        "original_sha256": orig_sha,
        "host_ingest_required": role == "vm",
    }


def write_owner_ack(
    intake_dir: str | os.PathLike[str],
    receipt: dict[str, Any],
    *,
    vault: str | os.PathLike[str] | None = None,
) -> Path:
    """Write an owner-scoped private acknowledgment (0700 dir / 0600 file) in ``intake_dir``."""
    intake_path = validate_dedicated_intake_dir(intake_dir, vault=vault, create=False)
    ifd = _pin_dir_nofollow(intake_path)
    try:
        try:
            os.mkdir(ACK_DIRNAME, 0o700, dir_fd=ifd)
        except FileExistsError:
            pass
        afd = os.open(ACK_DIRNAME, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                      | getattr(os, "O_NOFOLLOW", 0), dir_fd=ifd)
    except OSError as exc:
        os.close(ifd)
        raise IntakeError("symlink_rejected", f"ack directory unsafe: {exc}") from exc
    try:
        try:
            if hasattr(os, "fchmod"):  # absent on Windows
                # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions  # noqa: ERA001
                os.fchmod(afd, 0o700)  # owner-only directory permissions (stricter than 0o644)
        except OSError:
            pass
        rid = _validate_single_segment(
            str(receipt.get("receipt_id") or ""), reason="invalid_receipt_id",
        )
        ack_payload = {
            "receipt_id": rid,
            "status": receipt.get("status"),
            "stage": receipt.get("stage"),
            "sha256": receipt.get("sha256"),
            "size_bytes": receipt.get("size_bytes"),
            "verified_type": receipt.get("verified_type"),
            "safe_origin": receipt.get("safe_origin"),
            "destination": receipt.get("destination"),
            "updated_at": receipt.get("updated_at"),
            "expires_at": receipt.get("expires_at"),
            "note_id": receipt.get("note_id"),
            "reason": receipt.get("reason") or "",
            "recovery_instructions": receipt.get("recovery_instructions") or "",
            "transformed": bool(receipt.get("transformed", False)),
            "transformation": receipt.get("transformation"),
            "original_sha256": receipt.get("original_sha256"),
            "provenance_verified": False,
        }
        tmp_name = f".ack-{secrets.token_hex(6)}.tmp"
        target_name = f"{rid}.ack.json"
        ofd = os.open(
            tmp_name,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=afd,
        )
        try:
            data = (json.dumps(ack_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
            with os.fdopen(ofd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target_name, src_dir_fd=afd, dst_dir_fd=afd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=afd)
            except OSError:
                pass
            raise
    finally:
        os.close(afd)
        os.close(ifd)
    return intake_path / ACK_DIRNAME / target_name


def _inspect_intake_entry(
    ifd: int,
    name: str,
    *,
    explicit: bool,
    approve_original_email: bool,
) -> str | None:
    """Return a rejection reason for an intake directory entry, or None if claimable."""
    if name == ACK_DIRNAME or name.startswith("."):
        return "partial_transfer" if explicit else "skip_hidden"
    if _is_partial_filename(name):
        return "partial_transfer"
    try:
        st = os.stat(name, dir_fd=ifd, follow_symlinks=False)
    except FileNotFoundError:
        return "source_expired"
    except OSError:
        return "irregular_entry"
    if _stat.S_ISLNK(st.st_mode):
        return "symlink_rejected"
    if not _stat.S_ISREG(st.st_mode):
        return "special_file_rejected"
    if st.st_nlink > 1:
        return "hardlink_rejected"
    if Path(name).suffix.lower() == ".eml" and not approve_original_email:
        return "original_email_approval_required"
    return None


def _stat_changed(orig_st: os.stat_result, cur_st: os.stat_result) -> bool:
    return (
        cur_st.st_dev != orig_st.st_dev
        or cur_st.st_ino != orig_st.st_ino
        or cur_st.st_size != orig_st.st_size
        or cur_st.st_mtime_ns != orig_st.st_mtime_ns
    )


def _unlink_if_unchanged(ifd: int, name: str, orig_st: os.stat_result) -> bool:
    """Unlink ``name`` if its stat still matches ``orig_st``; return False if replaced."""
    try:
        cur_st = os.stat(name, dir_fd=ifd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if _stat_changed(orig_st, cur_st):
        return False
    try:
        os.unlink(name, dir_fd=ifd)
    except FileNotFoundError:
        pass
    return True


def _stage_intake_entries(
    core: Any,
    intake_path: Path,
    ifd: int,
    *,
    selected_files: Sequence[str] | None,
    caller_principal: dict[str, Any],
    destination: str,
    approve_original_email: bool,
    trans_map: dict[str, dict[str, Any]],
    provider_limits: dict[str, int] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Inspect and stage completed regular files from pinned ``ifd`` into host inbox."""
    vault = Path(core.vault)
    claimed: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    staged_receipt_ids: list[str] = []
    batch_state = {"items": 0, "bytes": 0}
    names = [str(n) for n in selected_files] if selected_files is not None else sorted(os.listdir(ifd))
    explicit = selected_files is not None

    for name in names:
        if "/" in name or "\\" in name or name in (".", "..") or "\0" in name:
            rejected.append({"file": name, "reason": "traversal_rejected"})
            continue
        refusal = _inspect_intake_entry(
            ifd, name, explicit=explicit, approve_original_email=approve_original_email,
        )
        if refusal == "skip_hidden":
            continue
        if refusal is not None:
            rejected.append({"file": name, "reason": refusal})
            continue
        try:
            orig_st = os.stat(name, dir_fd=ifd, follow_symlinks=False)
        except FileNotFoundError:
            rejected.append({"file": name, "reason": "source_expired"})
            continue
        except OSError:
            rejected.append({"file": name, "reason": "irregular_entry"})
            continue
        rec = receipts.stage_file_for_ingest(
            vault,
            intake_path / name,
            principal=caller_principal,
            destination=destination,
            operation="local_intake",
            provider_limits=provider_limits,
            batch_state=batch_state,
            source_trust="local_intake",
            core=core,
        )
        rid = str(rec["receipt_id"])
        if tmeta := trans_map.get(name):
            receipt_store.update_receipt(vault, rid, {
                "transformed": bool(tmeta.get("transformed", False)),
                "transformation": tmeta.get("transformation"),
                "original_sha256": tmeta.get("original_sha256"),
                "provenance_verified": False,
            })
        staged_receipt_ids.append(rid)
        if rec.get("status") == "failed":
            rejected.append({"file": name, "reason": rec.get("reason") or "stage_failed", "receipt_id": rid})
            continue
        if not _unlink_if_unchanged(ifd, name, orig_st):
            rejected.append({"file": name, "reason": "entry_replaced_during_stage", "receipt_id": rid})
            continue
        claimed.append({
            "file": name, "receipt_id": rid, "sha256": rec.get("sha256"), "destination": destination,
        })
    return claimed, rejected, staged_receipt_ids


def claim_and_ingest_intake(
    core: Any,
    intake_dir: str | os.PathLike[str],
    *,
    selected_files: Sequence[str] | None = None,
    principal: Any = None,
    project: str | None = None,
    lane: Any = None,
    approve_original_email: bool = True,
    transformation_by_file: dict[str, dict[str, Any]] | None = None,
    provider_limits: dict[str, int] | None = None,
    write_ack: bool = False,
    sync_index: bool = False,
) -> dict[str, Any]:
    """Host-only: claim completed regular files from ``intake_dir``, ingest, and return receipts."""
    core._require_host("claim local intake")
    vault = Path(core.vault)
    intake_path = _authorize_intake_dir(intake_dir, vault=vault, role="host", create=False)
    destination = (
        f"inbox/_deliverables/{_validate_project_name(project)}"
        if project
        else "inbox"
    )
    caller_principal = (
        receipt_store.normalize_principal(principal)
        if principal is not None
        else receipts.default_host_principal(role=getattr(core, "role", None) or "host")
    )
    if caller_principal is None:
        raise PermissionError("caller identity unavailable")

    ifd = _pin_dir_nofollow(intake_path)
    try:
        claimed, rejected, staged_receipt_ids = _stage_intake_entries(
            core,
            intake_path,
            ifd,
            selected_files=selected_files,
            caller_principal=caller_principal,
            destination=destination,
            approve_original_email=approve_original_email,
            trans_map=transformation_by_file or {},
            provider_limits=provider_limits,
        )
    finally:
        os.close(ifd)

    if claimed:
        res = pipeline.run_ingest(
            core,
            dry_run=False,
            lane=lane,
            principal=caller_principal,
            operation="local_intake",
            provider_limits=provider_limits,
        )
        if sync_index:
            core.sync(drain=False)
            receipts.reconcile_receipts(core)
    else:
        res = {
            "processed": [],
            "quarantined": [],
            "duplicates": [],
            "renditions": [],
            "skipped": [],
            "dry_run": False,
        }

    receipt_views: list[dict[str, Any]] = []
    ack_paths: list[str] = []
    for rid in staged_receipt_ids:
        looked = receipts.lookup_receipt_with_reconcile(core, rid, caller_principal)
        if looked.get("found"):
            view = looked["receipt"]
            receipt_views.append(view)
            if write_ack:
                ack_paths.append(str(write_owner_ack(intake_path, view, vault=vault)))

    res["intake_dir"] = str(intake_path)
    res["destination"] = destination
    res["claimed"] = claimed
    res["rejected"] = rejected
    res["staged_receipts"] = staged_receipt_ids
    res["receipts"] = receipt_views
    if write_ack:
        res["ack_paths"] = ack_paths
    return res
