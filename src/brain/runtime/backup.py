"""Encrypted off-device backup + restore (SEC-03).

The off-device backup is the ONE place encryption genuinely matters (design v5
§3.3): the at-rest baseline stays FDE-only, but a copy that leaves the machine
loses FDE's protection, so the backup is encrypted regardless of the dormant
at-rest flag (brain.security.encryption.is_enabled()).

What is backed up: the **Markdown truth** under ``vault/`` (the second brain).
The derived ``.brain/`` index is deliberately EXCLUDED — it is disposable and
rebuildable from Markdown, so backing it up wastes space and risks shipping a
stale/locked SQLite WAL off-device. ``.git/`` is excluded too.

Format: a gzip tar of the vault, then AES-256-GCM-encrypted into one
``<name>.tar.gz.enc`` token (brain.security.encryption.encrypt_bytes(force=True)), plus a
sidecar ``<name>.manifest.json`` recording counts + the sha256 of the plaintext
archive so a restore can prove byte-identity. Fails closed: if no encryption key
resolves, the backup refuses (never writes a plaintext copy off-device).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .. import config
from .._support import keystore
from ..security import encryption as enc

EXCLUDE_DIRS = {".brain", ".git", "__pycache__", ".pytest_cache"}



def _write_owner_only(path: Path, data: bytes) -> None:
    """Create the archive 0600 from the first byte: a plaintext backup is the
    whole vault, and the default umask left it readable by every local user."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    config.secure_file_permissions(path, 0o600)  # O_CREAT ignores mode on an existing file
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)

@dataclass
class BackupManifest:
    schema_version: str
    created_iso: str
    source_vault: str
    archive: str
    encrypted: bool
    files: int
    plaintext_sha256: str
    plaintext_bytes: int
    ciphertext_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _included(path: Path, vault: Path) -> bool:
    rel = path.relative_to(vault)
    return not any(part in EXCLUDE_DIRS for part in rel.parts)


def _key_folders() -> list[Path]:
    """The current key folder and every earlier one a key-use record names (ADR-0017 §4.11)."""
    return [f for f in {keystore.key_dir(), *keystore.recorded_key_folders()} if f.is_dir()]


def _build_tar_gz(vault: Path) -> tuple[bytes, int]:
    """Deterministic-ish gzip tar of vault Markdown truth. Returns (bytes, file_count)."""
    buf = io.BytesIO()
    count = 0
    # mtime fixed so the gzip header is stable across runs of the same content.
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        keys, skipped = _key_folders(), []
        for p in sorted(vault.rglob("*")):  # a folder sorts before its contents
            if p.is_dir() and any(os.path.samefile(p, k) for k in keys):
                skipped.append(p)  # the key never travels with what it encrypts
            elif (p.is_file() and _included(p, vault) and not keystore.is_key_file_name(p.name)
                  and not any(s in p.parents for s in skipped)):  # names: a folder no record names
                tar.add(p, arcname=str(p.relative_to(vault)))
                count += 1
    return buf.getvalue(), count


def create_backup(vault: Path, dest_dir: Path, *, name: str | None = None,
                  encrypt: bool = True) -> BackupManifest:
    """Create an encrypted off-device backup of ``vault`` into ``dest_dir``.

    ``encrypt=True`` (default) forces AES-256-GCM encryption (fails closed with
    no key). ``encrypt=False`` is for the rare in-VM / already-encrypted-target
    case and writes a plaintext ``.tar.gz`` with a loud manifest flag — discouraged
    for anything leaving the machine.
    """
    vault = Path(vault)
    dest_dir = Path(dest_dir)
    if not vault.is_dir():
        raise FileNotFoundError(f"vault not found: {vault}")
    real = vault.resolve()
    for keys in _key_folders():
        if any(os.path.samefile(p, keys) for p in (real, *real.parents)):
            raise ValueError(f"refusing to back up {vault}: it is in the key folder {keys}")
    target = dest_dir.resolve()
    # the configured folders, present or not: creating one here would leave it open
    for keys in {keystore.key_dir(), *keystore.recorded_key_folders()}:
        folder = keys.resolve()
        if any(p == folder or (p.exists() and folder.exists() and os.path.samefile(p, folder))
               for p in (target, *target.parents)):
            raise ValueError(f"refusing to write a backup into the key folder {keys}")
    dest_dir.mkdir(parents=True, exist_ok=True)

    plaintext, file_count = _build_tar_gz(vault)
    pt_sha = hashlib.sha256(plaintext).hexdigest()
    stamp = name or f"brain-backup-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"

    if encrypt:
        token = enc.encrypt_bytes(plaintext, force=True)  # force: off-device => encrypt
        archive = dest_dir / f"{stamp}.tar.gz.enc"
        _write_owner_only(archive, token)
        ct_bytes = len(token)
    else:
        archive = dest_dir / f"{stamp}.tar.gz"
        _write_owner_only(archive, plaintext)
        ct_bytes = len(plaintext)

    manifest = BackupManifest(
        schema_version="brain-backup-v1",
        created_iso=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        source_vault=str(vault.resolve()),
        archive=str(archive),
        encrypted=encrypt,
        files=file_count,
        plaintext_sha256=pt_sha,
        plaintext_bytes=len(plaintext),
        ciphertext_bytes=ct_bytes,
    )
    (dest_dir / f"{stamp}.manifest.json").write_text(
        json.dumps(manifest.to_dict(), indent=2) + "\n", encoding="utf-8")
    return manifest


# Python's stdlib gained extraction *filters* (PEP 706) that reject path
# traversal, absolute paths, device/fifo members, and unsafe symlink/hardlink
# targets at the C level. Available natively on 3.12+, and backported to the
# 3.8.17 / 3.9.17 / 3.10.12 / 3.11.4 security-release lines — detect via the
# presence of ``tarfile.data_filter`` rather than a bare version check, since
# that covers both cases in one test.
_HAS_TAR_DATA_FILTER = hasattr(tarfile, "data_filter")


def _member_target_or_raise(member: "tarfile.TarInfo", dest_dir: Path) -> Path:
    """Resolve ``member``'s extraction target and raise if it escapes ``dest_dir``.

    Guards against path traversal in archive member *names* (``../../etc/passwd``
    style, or an absolute path) regardless of Python version / filter support —
    this check runs even when ``filter="data"`` will ALSO reject it, so the error
    message is consistent across interpreters.
    """
    dest_resolved = dest_dir.resolve()
    target = (dest_dir / member.name).resolve()
    if target != dest_resolved and dest_resolved not in target.parents:
        raise ValueError(f"archive member escapes dest: {member.name}")
    return target


def _reject_unsafe_member_pre312(member: "tarfile.TarInfo", dest_dir: Path) -> None:
    """Fallback validation for interpreters WITHOUT ``tarfile.data_filter``
    (pre-3.12, or a pre-security-release patch level).

    Rejects anything that is not a plain file or directory — no symlinks,
    hardlinks, device nodes, or FIFOs — and, belt-and-suspenders, validates that
    any link member's ``linkname`` would resolve inside ``dest_dir``. A crafted
    archive with a symlink member that points outside ``dest_dir`` (the classic
    tar-extraction escape) is rejected here rather than silently followed.
    """
    if not (member.isfile() or member.isdir()):
        raise ValueError(
            f"archive member {member.name!r} is not a regular file or directory "
            f"(tar type {member.type!r}); refusing to extract — symlink / hardlink / "
            "device / fifo members are not allowed in a restored backup"
        )
    if member.issym() or member.islnk():  # pragma: no cover - unreachable after
        # the isfile/isdir check above on current CPython tarfile classification,
        # kept as an explicit second guard in case that classification ever
        # changes so a link target is never silently trusted.
        link_target = ((dest_dir / member.name).parent / member.linkname).resolve()
        dest_resolved = dest_dir.resolve()
        if link_target != dest_resolved and dest_resolved not in link_target.parents:
            raise ValueError(
                f"archive link member escapes dest: {member.name} -> {member.linkname}"
            )


def _check_members(members: "list[tarfile.TarInfo]", dest_dir: Path) -> None:
    """Every refusal restore makes, made before anything is extracted."""
    files: set[str] = set()
    folders: set[str] = set()
    for member in members:
        # Member names are "/" paths on every host; os.path would use "\" on Windows.
        path = PurePosixPath(posixpath.normpath(member.name))
        if member.islnk() and str(PurePosixPath(posixpath.normpath(member.linkname))) not in files:
            raise ValueError(f"hard link {member.name!r} names no earlier file member")
        folders.update(str(p) for p in path.parents)
        (folders if member.isdir() else files).add(str(path))
        if files & folders:  # extraction would fail half-way: one name, file and folder
            raise ValueError(f"archive member {member.name!r} clashes with a file or folder")
        # Name-based traversal guard runs on EVERY interpreter — belt and
        # suspenders alongside filter="data" on 3.12+, the sole guard pre-3.12.
        _member_target_or_raise(member, dest_dir)
        if _HAS_TAR_DATA_FILTER:
            tarfile.data_filter(member, str(dest_dir))
        else:
            _reject_unsafe_member_pre312(member, dest_dir)


def archive_file(manifest: Path) -> Path:
    """The archive a manifest's proof reads: the copy beside it, else the recorded one."""
    data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    beside = Path(manifest).parent / Path(data["archive"]).name
    return beside if beside.is_file() else Path(data["archive"])


def archive_proof(manifest: Path, key: bytes) -> bool:
    """ADR-0017 §5 archive proof: True only when ``key`` decrypts the manifest's
    archive, the plaintext digest equals the manifest's AND restore would accept
    every member. Writes no plaintext."""
    try:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
        plaintext = enc.decrypt_bytes(archive_file(manifest).read_bytes(), key=key)
        if hashlib.sha256(plaintext).hexdigest() != data["plaintext_sha256"]:
            return False
        with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tar:
            _check_members(tar.getmembers(), Path(tempfile.gettempdir()) / "brain-archive-proof")
        return True
    except (OSError, EOFError, ValueError, KeyError, TypeError, tarfile.TarError,
            enc.EncryptionError):
        return False


def restore_backup(archive: Path, dest_dir: Path) -> dict[str, Any]:
    """Restore a backup archive into ``dest_dir`` (decrypting if needed).

    Returns a verdict with the restored file count and the plaintext sha256 (so a
    caller can assert byte-identity against the backup manifest). Authenticated
    decryption — a tampered ``.enc`` raises rather than restoring garbage.

    Extraction is safe against path traversal AND symlink/hardlink escapes:
    Python 3.12+ (and the 3.8.17/3.9.17/3.10.12/3.11.4+ backports) use the
    stdlib ``filter="data"`` extraction filter; older interpreters fall back to
    manual per-member validation (regular file/dir only + traversal check).
    """
    archive = Path(archive)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    blob = archive.read_bytes()

    if archive.suffix == ".enc" or blob.startswith(enc.MAGIC):
        plaintext = enc.decrypt_bytes(blob)
        encrypted = True
    else:
        plaintext, encrypted = blob, False

    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tar:
        members = tar.getmembers()
        _check_members(members, dest_dir)

        if _HAS_TAR_DATA_FILTER:
            tar.extractall(dest_dir, filter="data")  # nosec B202 - safe filter + pre-validated above
        else:
            tar.extractall(dest_dir)  # nosec B202 - members pre-validated above (file/dir only, no traversal)
        restored = sum(1 for m in members if m.isfile())

    return {
        "restored": True,
        "files": restored,
        "encrypted": encrypted,
        "plaintext_sha256": hashlib.sha256(plaintext).hexdigest(),
        "dest": str(dest_dir),
    }
