"""Encrypted off-device backup + restore (SEC-03).

The off-device backup is the ONE place encryption genuinely matters (design v5
§3.3): the at-rest baseline stays FDE-only, but a copy that leaves the machine
loses FDE's protection, so the backup is encrypted regardless of the dormant
at-rest flag (brain.security.encryption.is_enabled()).

What is backed up: the **Markdown truth** under ``vault/`` (the second brain)
plus, when the caller names it, the signed audit chain (it lives in the index
folder outside the vault). It travels as the reserved member
``.brain/audit_chain.jsonl`` and is restored to the NEW vault's own audit log,
never into the vault folder. The whole ``vault/.brain/`` runtime folder is
EXCLUDED, and restore refuses any other member under it: the index is
rebuildable, and ``vault-id`` must be minted fresh so a restore can never pick
up the live vault's index. ``.git/`` is excluded too. Key files never travel
(ADR-0017): a restore on a new device needs the person's own offline copies of
the encryption and signing keys.

NOT included (see ``NOT_INCLUDED``): undrained Cowork drafts in
``vault/.brain/capture-inbox/``, session memory in ``vault/.brain/memory/``, and
the host-private COS state in the index folder (``cos-state.sqlite``,
``cos-approved/``, ``cos-attachment-anchors/``, ``cos-corpus/``). Run
``brain sync`` before a backup to drain drafts into notes.

Format: a gzip tar of the vault, then AES-256-GCM-encrypted into one
``<name>.tar.gz.enc`` token (brain.security.encryption.encrypt_bytes(force=True)), plus a
sidecar ``<name>.manifest.json`` recording counts + the sha256 of the plaintext
archive so a restore can prove byte-identity. Fails closed: if no encryption key
resolves, the backup refuses (never writes a plaintext copy off-device).
"""
from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import posixpath
import secrets
import shutil
import stat
import tarfile
import tempfile
import time
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .. import config
from .._support import keystore
from .._support.vault_paths import paths_overlap
from ..security import encryption as enc
from . import backup_stream as bstream

EXCLUDE_DIRS = {".brain", ".git", "__pycache__", ".pytest_cache"}
_EXCLUDE_DIRS_LOWER = frozenset(d.lower() for d in EXCLUDE_DIRS)
# Reserved name: ``.brain/`` is excluded from vault members, so no note can clash.
AUDIT_MEMBER = ".brain/audit_chain.jsonl"
PARTIAL_SUFFIX = ".partial"
LINEAGE_FILE = "backup-lineage.json"  # host-private: the vault ids a restored vault came from
#: Archives are written in the streamed format; an engine that predates it cannot open
#: them (``brain restore`` there fails with "bad magic header"). Status says so.
ARCHIVE_FORMAT = bstream.STREAM_MAGIC.decode()
SPACE_MARGIN = 1 << 20  # leave 1 MiB so the manifest and the filesystem still fit
NOT_INCLUDED = (
    "vault/.brain/capture-inbox (undrained drafts: run `brain sync` first)",
    "vault/.brain/memory (session memory)",
    "COS state in the index folder (cos-state.sqlite, cos-approved, "
    "cos-attachment-anchors, cos-corpus)",
    "linked folders inside the vault (the link is not followed: back up the real folder "
    "separately)",
)


class UnsafeLink(ValueError):
    """A link in the vault that a restore would refuse: no copy holding it is usable."""

    def __init__(self, path: Path, target: str, why: str) -> None:
        self.path, self.target = path, target
        super().__init__(f"the link {path} -> {target} cannot be restored ({why}); "
                         "replace it with the file itself, or remove it")


class SigningKeyRequired(ValueError):
    """The archive carries a signed history and there is no public key to check it."""


class LowCapacityError(OSError):
    """The target disk does not have enough free space; nothing was written."""

    def __init__(self, folder: Path, need: int, free: int, what: str) -> None:
        self.folder, self.need, self.free, self.what = folder, need, free, what
        super().__init__(
            f"not enough space for the {what} in {folder}: "
            f"needs {need} bytes, {free} free"
        )


def _backup_space_need(files: list[Path], chain_bytes: int) -> int:
    """Upper-bound archive bytes: raw source bytes + audit chain + tar header overhead."""
    return sum(p.stat().st_size for p in files) + chain_bytes + 1024 * (len(files) + 2)


def estimate_backup_space(vault: Path, audit_log: Path | None = None) -> int:
    """Minimum free bytes ``create_backup`` requires for ``vault`` (including margin)."""
    vault = Path(vault)
    files = _vault_files(vault)
    log = Path(audit_log) if audit_log is not None else config.default_audit_log(vault)
    chain_bytes = log.stat().st_size if log.is_file() else 0
    return _backup_space_need(files, chain_bytes) + SPACE_MARGIN


def _require_space(folder: Path, need: int, what: str) -> None:
    """Refuse before writing when ``folder``'s disk cannot hold ``need`` bytes."""
    free = shutil.disk_usage(folder).free
    total_need = need + SPACE_MARGIN
    if free < total_need:
        raise LowCapacityError(folder, total_need, free, what)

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
    notes: int = 0
    audit_chain_records: int = 0
    scheduled: bool = False
    vault_id: str | None = None
    audit_chain_bytes: int = 0
    audit_chain_sha256: str | None = None
    archive_format: str | None = None
    engine_version: str | None = None
    lineage: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _included(path: Path, vault: Path) -> bool:
    rel = path.relative_to(vault)
    return not any(part.lower() in _EXCLUDE_DIRS_LOWER for part in rel.parts)


def _key_folders() -> list[Path]:
    """The current key folder and every earlier one a key-use record names (ADR-0017 §4.11)."""
    return [f for f in {keystore.key_dir(), *keystore.recorded_key_folders()} if f.is_dir()]


def _key_identities(folders: list[Path]) -> set[tuple[int, int]]:
    """(device, inode) of every file in the key folders: a hard link to a key under
    an ordinary name has the key's identity whatever it is called."""
    ids = set()
    for folder in folders:
        for p in folder.rglob("*"):
            try:
                st = p.stat()
            except OSError:
                continue
            if p.is_file():
                ids.add((st.st_dev, st.st_ino))
    return ids


def _raise_walk_error(err: OSError) -> None:
    raise err


def _vault_files(vault: Path) -> list[Path]:
    """The vault files a backup carries: no runtime folders, no key material.

    Uses ``os.walk(..., onerror=...)`` rather than ``rglob`` so an unreadable
    directory fails loud instead of silently producing an incomplete backup.
    """
    files: list[Path] = []
    keys = _key_folders()
    key_ids = _key_identities(keys)
    for root_str, dirs, names in os.walk(vault, onerror=_raise_walk_error, followlinks=False):
        root = Path(root_str)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            dp = root / d
            if d.lower() in _EXCLUDE_DIRS_LOWER:
                continue
            if dp.is_symlink():
                continue  # linked folders are not followed (see NOT_INCLUDED)
            if any(os.path.samefile(dp, k) for k in keys):
                continue  # the key never travels with what it encrypts
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for name in sorted(names):
            p = root / name
            if not _included(p, vault) or keystore.is_key_file_name(p.name):
                continue
            if p.is_symlink():
                _refuse_unrestorable_link(p, vault)
            elif not p.is_file():
                continue
            st = p.stat()
            if (st.st_dev, st.st_ino) in key_ids:
                raise ValueError(f"refusing to back up {p}: it is the same file as a key "
                                 "(a link to it); remove it from the vault")
            files.append(p)
    return files


def _identity(files: list[Path]) -> list[tuple[int, int, int, int]]:
    """What each file is at snapshot time; a change by the end means the copy mixes moments."""
    out = []
    for p in files:
        st = p.stat()
        out.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
    return out


def read_lineage(vault: Path) -> list[str]:
    """The vault ids this vault was restored from (newest first), or []."""
    try:
        data = json.loads((config.index_dir(vault) / LINEAGE_FILE).read_text(encoding="utf-8"))
        return [str(v) for v in data.get("restored_from", []) if v]
    except Exception:  # noqa: BLE001 — no readable lineage (or no index folder): own copies only
        return []


def write_lineage(vault: Path, ids: list[str]) -> None:
    path = config.index_dir(vault) / LINEAGE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"restored_from": ids}, indent=2) + "\n", encoding="utf-8")


def _refuse_unrestorable_link(path: Path, vault: Path) -> None:
    """Run restore's own member check on a link before any byte is written: a link
    restore refuses (absolute, or leaving the vault) would make every copy unusable."""
    info = tarfile.TarInfo(path.relative_to(vault).as_posix())
    info.type, info.linkname = tarfile.SYMTYPE, os.readlink(path)
    try:
        _check_members([info], Path(tempfile.gettempdir()) / "brain-archive-proof")
    except (ValueError, tarfile.TarError) as exc:
        raise UnsafeLink(path, info.linkname, str(exc)) from exc


def vault_tag(vault: Path) -> str:
    """The short vault identity in scheduled file names, so a person can tell
    which vault a copy on a shared disk belongs to."""
    return (_vault_id(vault) or "novault")[:8]


def _vault_id(vault: Path | None, create: bool = False) -> str | None:
    try:
        return config.vault_id(vault, create=create) if vault is not None else None
    except Exception:  # noqa: BLE001 — e.g. a key folder inside the vault: fall back to the path
        return None


def _engine_version() -> str | None:
    try:
        from .. import __version__
        return str(__version__)
    except Exception:  # noqa: BLE001 — a missing version stamp only blanks one manifest field
        return None


def _read_chain(audit_log: Path | None, required: bool = False) -> bytes:
    if audit_log is None or not Path(audit_log).is_file():
        if required:
            raise FileNotFoundError(f"the signed audit history {audit_log} is missing; a "
                                    "backup without it is not a recovery point")
        return b""
    chain = Path(audit_log).read_bytes()  # one read: size and count agree
    return chain[: chain.rfind(b"\n") + 1]  # drop a line still being appended


def _record_count(chain: bytes) -> int:
    """Non-blank records, split on b"\n" as the chain verifier splits them."""
    return sum(1 for line in chain.split(b"\n") if line.strip())


def _write_tar_gz(sink, vault: Path, files: list[Path], chain: bytes) -> None:
    """Stream a gzip tar of ``files`` (+ the audit chain) into ``sink``: no
    whole-archive copy in memory, whatever the vault size."""
    with tarfile.open(fileobj=sink, mode="w|gz") as tar:
        for p in files:
            tar.add(p, arcname=str(p.relative_to(vault)))
        if chain:
            info = tarfile.TarInfo(AUDIT_MEMBER)
            info.size, info.mode, info.mtime = len(chain), 0o600, int(time.time())
            tar.addfile(info, io.BytesIO(chain))


def _check_source_and_destination(vault: Path, dest_dir: Path, require_dest: bool) -> None:
    """Every refusal about where a backup comes from and goes to, before any read."""
    if not vault.is_dir():
        raise FileNotFoundError(f"vault not found: {vault}")
    real = vault.resolve()
    for keys in _key_folders():
        if any(os.path.samefile(p, keys) for p in (real, *real.parents)):
            raise ValueError(f"refusing to back up {vault}: it is in the key folder {keys}")
    target = dest_dir.resolve()
    if paths_overlap(target, real):  # each copy would carry every earlier one
        raise ValueError(f"refusing to write a backup into {dest_dir}: it overlaps the "
                         f"vault {vault}; choose a folder outside it")
    # the configured folders, present or not: creating one here would leave it open
    for keys in {keystore.key_dir(), *keystore.recorded_key_folders()}:
        folder = keys.resolve()
        if any(p == folder or (p.exists() and folder.exists() and os.path.samefile(p, folder))
               for p in (target, *target.parents)):
            raise ValueError(f"refusing to write a backup into the key folder {keys}")
    if require_dest:  # never create it: an empty mount point is not the disk
        if not dest_dir.is_dir():
            raise FileNotFoundError(
                f"backup destination {dest_dir} is missing (disk unplugged or folder moved); "
                "nothing was written")
    else:
        dest_dir.mkdir(parents=True, exist_ok=True)


def _publish_exclusive(src: Path, dst: Path) -> None:
    """Publish ``src`` to ``dst`` without ever replacing an existing file."""
    if os.path.lexists(dst):
        raise FileExistsError(f"refusing to overwrite existing backup file: {dst}")
    try:
        os.link(src, dst)
        src.unlink(missing_ok=True)
    except OSError as exc:
        if exc.errno == errno.EEXIST or os.path.lexists(dst):
            raise FileExistsError(f"refusing to overwrite existing backup file: {dst}") from exc
        # Fallback for filesystems without hard links (e.g. FAT/exFAT/SMB).
        os.rename(src, dst)


def create_backup(vault: Path, dest_dir: Path, *, name: str | None = None,
                  encrypt: bool = True, audit_log: Path | None = None,
                  require_dest: bool = False, scheduled: bool = False,
                  snapshot_lock=None, dest_check=None) -> BackupManifest:
    """Create an encrypted off-device backup of ``vault`` into ``dest_dir``.

    ``encrypt=True`` (default) forces AES-256-GCM encryption (fails closed with
    no key). ``encrypt=False`` is for the rare in-VM / already-encrypted-target
    case and writes a plaintext ``.tar.gz`` with a loud manifest flag — discouraged
    for anything leaving the machine.

    ``audit_log`` adds the signed audit chain. ``require_dest`` (the scheduled
    path) refuses a missing destination instead of creating it, so an unplugged
    disk is reported rather than silently replaced by a local folder. The
    archive is streamed to ``<name>.partial`` and renamed only once complete.

    ``snapshot_lock`` (a callable returning a context manager, normally the vault
    writer lock) is held only while the file list and the history are taken, not
    for the whole stream. A file that changed before it was archived fails the
    backup before the archive is published: notes and history come from one moment.
    """
    vault = Path(vault)
    dest_dir = Path(dest_dir)
    _check_source_and_destination(vault, dest_dir, require_dest)
    with (snapshot_lock() if snapshot_lock else nullcontext()):
        files, chain = _vault_files(vault), _read_chain(audit_log, required=scheduled)
        before = _identity(files)
    if scheduled and not chain.strip():
        raise ValueError(f"the signed audit history {audit_log} is empty; refusing a "
                         "scheduled backup without it")
    # Upper bound: raw bytes + one 512-byte header (and padding) per member.
    _require_space(dest_dir, _backup_space_need(files, len(chain)), "backup")
    # random suffix: two vaults, or a manual and a scheduled run, in one second never collide
    stamp = name or (f"brain-backup-{vault_tag(vault)}-"
                     f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(4)}")
    archive = dest_dir / f"{stamp}.tar.gz{'.enc' if encrypt else ''}"
    man_path = dest_dir / f"{stamp}.manifest.json"
    if os.path.lexists(man_path) or (os.path.lexists(archive) and (encrypt or scheduled or name is None)):
        raise FileExistsError(
            f"backup {stamp!r} already exists in {dest_dir}; refusing to overwrite an earlier copy"
        )
    tmp = archive.with_name(archive.name + PARTIAL_SUFFIX)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    config.secure_file_permissions(tmp, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            sink = bstream.EncryptingWriter(fh) if encrypt else bstream.HashingWriter(fh)
            _write_tar_gz(sink, vault, files, chain)
            sink.finish()  # seals the last frame
            fh.flush()
            os.fsync(fh.fileno())
        # shortcut: size+mtime+inode, not a re-hash; a same-size edit within one mtime tick slips by
        if _identity(files) != before:
            raise ValueError("notes changed while the backup was being written; nothing was "
                             "kept, the next run tries again")
        if dest_check is not None and not dest_check():
            raise FileNotFoundError(
                f"backup destination {dest_dir} changed or disconnected before publication; "
                "nothing was kept"
            )
        if not encrypt and name is not None and os.path.lexists(archive):
            os.replace(tmp, archive)  # manual plaintext overwrite preserves 0600 mode
        else:
            _publish_exclusive(tmp, archive)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    manifest = BackupManifest(
        schema_version="brain-backup-v1",
        created_iso=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        source_vault=str(vault.resolve()),
        archive=str(archive),
        encrypted=encrypt,
        files=len(files),
        plaintext_sha256=sink.sha256.hexdigest(),
        plaintext_bytes=sink.plain_bytes,
        ciphertext_bytes=sink.written,
        notes=sum(1 for p in files if p.suffix == ".md"),
        audit_chain_records=_record_count(chain),
        scheduled=scheduled,
        vault_id=_vault_id(vault, create=True),
        audit_chain_bytes=len(chain),
        audit_chain_sha256=hashlib.sha256(chain).hexdigest() if chain else None,
        archive_format=ARCHIVE_FORMAT if encrypt else "tar.gz",
        engine_version=_engine_version(),
        lineage=read_lineage(vault),
    )
    # Manifest last: an archive without one is never counted as a recovery point.
    man_tmp = man_path.with_name(man_path.name + PARTIAL_SUFFIX)
    man_fd = os.open(man_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(man_fd, "w", encoding="utf-8") as mfh:
            mfh.write(json.dumps(manifest.to_dict(), indent=2) + "\n")
            mfh.flush()
            os.fsync(mfh.fileno())
        _publish_exclusive(man_tmp, man_path)
    except BaseException:  # no manifest: drop ONLY this run's newly created archive
        man_tmp.unlink(missing_ok=True)
        archive.unlink(missing_ok=True)
        raise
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


def _norm_member_path(name: str) -> PurePosixPath:
    """Normalize archive member names portably across both '/' and '\\'."""
    return PurePosixPath(posixpath.normpath(name.replace("\\", "/")))


def _check_members(members: "list[tarfile.TarInfo]", dest_dir: Path) -> None:
    """Every refusal restore makes, made before anything is extracted."""
    files: set[str] = set()
    folders: set[str] = set()
    for member in members:
        path = _norm_member_path(member.name)
        is_exact_audit = (member.name == AUDIT_MEMBER and str(path) == AUDIT_MEMBER)
        if not is_exact_audit and any(part.lower() in _EXCLUDE_DIRS_LOWER for part in path.parts):
            # runtime state (vault-id, index) is never restored: it could point at the live vault
            raise ValueError(f"archive member {member.name!r} is runtime state; refusing")
        if member.islnk() and str(_norm_member_path(member.linkname)) not in files:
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


MANIFEST_SUFFIX = ".manifest.json"


def _paired(manifest: Path, archive_name: str) -> bool:
    """A manifest owns exactly the archive with its own stem, so two manifests can
    never name (and be counted for) one archive."""
    stem = Path(manifest).name.removesuffix(MANIFEST_SUFFIX)
    return archive_name in (f"{stem}.tar.gz.enc", f"{stem}.tar.gz")


def archive_name(data: dict[str, Any]) -> str:
    """The archive's file name, whether the manifest was written on Windows or POSIX
    (PureWindowsPath splits on both separators)."""
    return PureWindowsPath(str(data.get("archive", ""))).name


def archive_file(manifest: Path, *, strict_pair: bool = True) -> Path:
    """The archive beside ``manifest`` that carries its stem.

    When ``strict_pair=False`` (used by ADR-0017 key-migration archive proofs),
    falls back to the manifest's recorded ``archive`` path if the paired archive
    was moved to another directory.
    """
    data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    name = archive_name(data)
    if not _paired(Path(manifest), name):
        raise ValueError(f"{manifest} names an archive that is not its own: {name}")
    beside = Path(manifest).parent / name
    if strict_pair or beside.is_file():
        return beside
    recorded = Path(str(data.get("archive", "")))
    return recorded if recorded.is_file() else beside


def _scan(archive: Path, *, key: bytes | None = None, require_encrypted: bool = False,
          keep: str | None = None) -> tuple[list[tarfile.TarInfo], str, bool, bytes]:
    """One streaming pass, nothing written: (members, plaintext sha256, encrypted,
    bytes of member ``keep``). Authenticates every frame of an encrypted archive."""
    kept = b""
    with open(archive, "rb") as fh:
        reader, encrypted = bstream.open_plaintext(fh, key=key, require_encrypted=require_encrypted)
        with tarfile.open(fileobj=reader, mode="r|gz") as tar:
            members = []
            for m in tar:
                members.append(m)
                if keep is not None and m.name == keep and m.isfile():
                    extracted = tar.extractfile(m)
                    if extracted is None:
                        raise tarfile.TarError(f"cannot read archive member {m.name!r} from {archive}")
                    kept = extracted.read()
        return members, reader.drain(), encrypted, kept


def verify_chain_bytes(chain: bytes, public_key_pem: bytes) -> bool:
    """True only when ``chain`` holds at least one record and every record's
    signature and link verify under ``public_key_pem`` (the trusted signing key)."""
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    from ..auditing.chain import AuditChain

    lines = [c.decode("utf-8", "surrogateescape") for c in chain.split(b"\n")]
    errors, checked = AuditChain(Path(os.devnull))._verify_lines(
        lines, load_pem_public_key(public_key_pem))
    return checked > 0 and not errors


def history_continues(chain: bytes, checkpoint: dict[str, Any] | None) -> bool:
    """The archived history starts with every byte of the last proven one."""
    if not checkpoint:
        return True
    try:
        raw_bytes = checkpoint["bytes"]
        if isinstance(raw_bytes, bool):
            return False
        n = int(raw_bytes)
        return n >= 0 and len(chain) >= n and hashlib.sha256(chain[:n]).hexdigest() == checkpoint["sha256"]
    except (KeyError, TypeError, ValueError):
        return False


def chain_trusted_for_recovery(
    chain: bytes,
    checkpoint: dict[str, Any] | None,
    *,
    public_key_pem: bytes | None = None,
    live_chain: bytes | None = None,
) -> bool:
    """True when ``chain`` continues ``checkpoint`` or is a proven prefix of an
    unbroken signed ``live_chain`` that continues ``checkpoint``."""
    if history_continues(chain, checkpoint):
        return True
    if live_chain is None or public_key_pem is None:
        return False
    return (
        verify_chain_bytes(live_chain, public_key_pem)
        and history_continues(live_chain, checkpoint)
        and live_chain.startswith(chain)
    )


def proven_history(manifest: Path, key: bytes, public_key_pem: bytes | None = None,
                   *, strict_pair: bool = True) -> bytes | None:
    """The archived history bytes when the archive passes the proof, else None.

    The proof: ``key`` decrypts the manifest's archive, the plaintext digest
    equals the manifest's, restore would accept every member, the history is
    the one the manifest promises (count and digest) and, with
    ``public_key_pem``, every history record's signature verifies. Writes no
    plaintext; memory stays flat whatever the size."""
    try:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        members, sha, _enc, chain = _scan(
            archive_file(manifest, strict_pair=strict_pair), key=key,
            require_encrypted=True, keep=AUDIT_MEMBER)
        if sha != data["plaintext_sha256"]:
            return None
        raw_rec = data.get("audit_chain_records", 0)
        if isinstance(raw_rec, bool) or _record_count(chain) != int(raw_rec):
            return None  # the history the manifest promises is not all there
        want = data.get("audit_chain_sha256")
        if want and hashlib.sha256(chain).hexdigest() != want:
            return None
        if public_key_pem is not None and chain and not verify_chain_bytes(chain, public_key_pem):
            return None
        _check_members(members, Path(tempfile.gettempdir()) / "brain-archive-proof")
        return chain
    except (OSError, EOFError, ValueError, KeyError, TypeError, tarfile.TarError,
            enc.EncryptionError):
        return None


def archive_proof(manifest: Path, key: bytes, public_key_pem: bytes | None = None) -> bool:
    """ADR-0017 §5 archive proof (see ``proven_history``)."""
    return proven_history(manifest, key, public_key_pem, strict_pair=False) is not None


def _same_path(a: Path, b: Path) -> bool:
    return Path(os.path.realpath(a)) == Path(os.path.realpath(b))


def _refuse_unsafe_destination(dest_dir: Path, source_vault: Path | None,
                               source_index: Path | None) -> None:
    """Restore only into an empty folder that shares nothing with the live vault."""
    if dest_dir.exists() and (not dest_dir.is_dir() or any(dest_dir.iterdir())):
        raise FileExistsError(
            f"restore needs an empty folder; {dest_dir} already holds files. "
            "Restore never overwrites an existing collection: pick a new folder.")
    if source_vault is not None and paths_overlap(dest_dir, source_vault):
        raise ValueError(f"refusing to restore into {dest_dir}: it overlaps the active "
                         f"vault {source_vault}")
    if source_index is not None and _same_path(config.index_path(dest_dir), source_index):
        raise ValueError(
            f"refusing to restore into {dest_dir}: it would share the index of the active "
            f"vault ({source_index}). Unset BRAIN_INDEX_DIR or point it elsewhere.")


def _restore_txn_path(log: Path) -> Path:
    return log.with_name(f".{log.name}.restore-txn.json")


def _can_resume_log(log: Path, sha: str, chain: bytes) -> bool:
    """True only when ``log`` was written by an interrupted restore of THIS archive."""
    txn_path = _restore_txn_path(log)
    try:
        txn = json.loads(txn_path.read_text(encoding="utf-8"))
        return (
            isinstance(txn, dict)
            and txn.get("plaintext_sha256") == sha
            and log.read_bytes() == chain
        )
    except (OSError, ValueError):
        return False


def _audit_target(dest_dir: Path, audit_log: Path | None,
                  source_audit_log: Path | None, *,
                  archive_sha: str = "", chain: bytes = b"") -> tuple[Path, bool]:
    """Where the restored chain goes: the new vault's own log, never the live one.
    Returns ``(log_path, already_published)``."""
    log = Path(audit_log) if audit_log else config.default_audit_log(dest_dir)
    if source_audit_log is not None and _same_path(log, source_audit_log):
        raise ValueError(f"refusing to restore the audit history into {log}: it is the "
                         "active vault's audit log")
    if log.exists():
        if archive_sha and _can_resume_log(log, archive_sha, chain):
            return log, True
        raise FileExistsError(f"refusing to restore the audit history: {log} already exists")
    return log, False


def _extract(archive: Path, staging: Path, must_encrypt: bool, sha: str) -> int:
    """Extract every vault member into ``staging``; True digest or raise."""
    restored = 0
    with open(archive, "rb") as fh:
        reader, _ = bstream.open_plaintext(fh, require_encrypted=must_encrypt)
        with tarfile.open(fileobj=reader, mode="r|gz") as tar:
            for m in tar:
                if m.name == AUDIT_MEMBER:
                    continue
                _member_target_or_raise(m, staging)
                if _HAS_TAR_DATA_FILTER:
                    tar.extract(m, staging, filter="data")  # nosec B202 - safe filter + pre-validated above
                else:
                    _reject_unsafe_member_pre312(m, staging)
                    tar.extract(m, staging)  # nosec B202 - members pre-validated above (file/dir only, no traversal)
                restored += not m.isdir()  # files, symlinks and hard links alike
        if reader.drain() != sha:
            raise ValueError(f"{archive} changed while it was being restored; nothing was "
                             "restored")
    return restored


def _is_cwd(dest_dir: Path) -> bool:
    try:
        return dest_dir.exists() and os.path.samefile(dest_dir, Path.cwd())
    except OSError:
        return False


def _publish(staging: Path, dest_dir: Path) -> None:
    """Move the staged vault to ``dest_dir`` only if that is still absent or empty."""
    if dest_dir.exists():
        if any(dest_dir.iterdir()):
            raise FileExistsError(f"{dest_dir} is no longer empty; nothing was restored")
        if _is_cwd(dest_dir):
            # Never rmdir() the process working directory (breaks cwd on POSIX / fails on Windows).
            for child in list(staging.iterdir()):
                os.rename(child, dest_dir / child.name)
            return
        try:
            dest_dir.rmdir()  # fails when anything appeared there since the check
        except OSError as exc:
            raise FileExistsError(f"{dest_dir} is no longer empty; nothing was restored") from exc
    # POSIX rename refuses a non-empty target; Windows refuses any existing one
    os.rename(staging, dest_dir)


def _publish_log(log: Path, chain: bytes) -> None:
    """Write the history to a private temporary file, flush it, then link it to
    ``log`` exclusively. An interrupted write leaves only the temporary file, which
    is removed, so a retry never meets a partial log."""
    log.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{log.name}.", dir=log.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(chain)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, log)  # fails if the log appeared meanwhile: never overwritten
    finally:
        tmp.unlink(missing_ok=True)


def _sibling_manifest(archive: Path) -> dict[str, Any]:
    stem = archive.name.removesuffix(".enc").removesuffix(".tar.gz")
    try:
        data = json.loads((archive.parent / (stem + MANIFEST_SUFFIX)).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def restore_backup(archive: Path, dest_dir: Path, *, audit_log: Path | None = None,
                   source_vault: Path | None = None, source_audit_log: Path | None = None,
                   source_index: Path | None = None,
                   public_key_pem: bytes | None = None) -> dict[str, Any]:
    """Restore a backup archive into the EMPTY folder ``dest_dir`` (decrypting if needed).

    Returns a verdict with the restored file count and the plaintext sha256 (so a
    caller can assert byte-identity against the backup manifest). Authenticated
    decryption — a tampered ``.enc`` or a wrong key raises rather than restoring
    garbage. The archived audit chain goes to ``audit_log`` (default: the new
    vault's own default log); every refusal happens before anything is written.
    An archive that carries a history needs ``public_key_pem``: without it, or when
    the signatures do not verify, restore refuses. An archive with no history does not.

    Extraction is safe against path traversal AND symlink/hardlink escapes:
    Python 3.12+ (and the 3.8.17/3.9.17/3.10.12/3.11.4+ backports) use the
    stdlib ``filter="data"`` extraction filter; older interpreters fall back to
    manual per-member validation (regular file/dir only + traversal check).
    """
    archive = Path(archive)
    dest_dir = Path(dest_dir).resolve()  # "." has no name and is its own parent
    _refuse_unsafe_destination(dest_dir, source_vault, source_index)
    must_encrypt = archive.suffix == ".enc"
    # Pass 1 decrypts, authenticates and checks every member, writing nothing.
    members, sha, encrypted, chain = _scan(archive, require_encrypted=must_encrypt,
                                           keep=AUDIT_MEMBER)
    _check_members(members, dest_dir)
    # by name alone: a link or folder with that name is refused below, not skipped
    has_chain = any(m.name == AUDIT_MEMBER for m in members)
    if has_chain:
        if public_key_pem is None:
            raise SigningKeyRequired(f"{archive} carries a signed history and no signing key is "
                                     "available to verify it; nothing was restored")
        if not verify_chain_bytes(chain, public_key_pem):
            raise ValueError(f"the signed history in {archive} does not verify with this "
                             "signing key; nothing was restored")
    log, log_resumed = (
        _audit_target(dest_dir, audit_log, source_audit_log, archive_sha=sha, chain=chain)
        if has_chain else (None, False)
    )
    # Parse optional lineage metadata BEFORE publishing so malformed metadata never
    # causes a failure after files have already been published.
    restored_from = _lineage_of(_sibling_manifest(archive))
    parent = dest_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    _require_space(parent, sum(m.size for m in members), "restore")

    # Pass 2 extracts into a private staging folder beside the destination and
    # publishes it only after the bytes re-authenticate: nothing half-written or
    # changed ever appears at ``dest_dir``, and nothing there is ever overwritten.
    staging = Path(tempfile.mkdtemp(prefix=f".{dest_dir.name}.restore-", dir=parent))
    try:
        restored = _extract(archive, staging, must_encrypt, sha)
        if any(p.name.lower() in _EXCLUDE_DIRS_LOWER for p in staging.iterdir()):
            raise ValueError("staged restore contains runtime state; refusing to publish")
        on_disk = sum(1 for p in staging.rglob("*") if p.is_symlink() or not p.is_dir())
        if on_disk != restored:  # e.g. Report.md and report.md on a case-insensitive disk
            raise ValueError(f"{restored} files in the archive became {on_disk} on this disk "
                             "(names that differ only in case?); nothing was restored")
        if log is not None and not log_resumed:
            txn_path = _restore_txn_path(log)
            log.parent.mkdir(parents=True, exist_ok=True)
            txn_path.write_text(json.dumps({"plaintext_sha256": sha}) + "\n", encoding="utf-8")
            try:
                _publish_log(log, chain)  # whole or absent: a full disk never leaves half a log
            except BaseException:
                txn_path.unlink(missing_ok=True)
                raise
        try:
            _publish(staging, dest_dir)
        except BaseException:
            if log is not None and not log_resumed:
                log.unlink(missing_ok=True)
                _restore_txn_path(log).unlink(missing_ok=True)
            raise
        if log is not None:
            _restore_txn_path(log).unlink(missing_ok=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)  # our own private folder; empty once published

    return {
        "restored": True,
        "files": restored,
        "encrypted": encrypted,
        "plaintext_sha256": sha,
        "dest": str(dest_dir),
        "audit_log": str(log) if log is not None else None,
        "audit_chain_records": _record_count(chain),
        # the archived vault's ids: the restored vault still sees those earlier copies
        "restored_from": restored_from,
    }


def _lineage_of(manifest: dict[str, Any]) -> list[str]:
    raw_lineage = manifest.get("lineage")
    extra = raw_lineage if isinstance(raw_lineage, list) else []
    out: list[str] = []
    seen: set[str] = set()
    for v in (manifest.get("vault_id"), *extra):
        if isinstance(v, str) and v.strip() and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def recovery_points(dest_dir: Path, source_vault: Path | None = None) -> list[dict[str, Any]]:
    """Every backup manifest in ``dest_dir`` with an existing regular archive,
    newest first (unverified); with ``source_vault``, only the copies of that
    vault (a folder may hold several)."""
    want = str(Path(source_vault).resolve()) if source_vault is not None else None
    want_id = _vault_id(source_vault)
    # a restored vault also owns the copies of the vault it was restored from
    want_ids = ({want_id, *read_lineage(source_vault)} - {None}) if source_vault is not None \
        else set()
    points = []
    for man in Path(dest_dir).glob("*" + MANIFEST_SUFFIX):
        try:
            data = json.loads(man.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        arch_name = archive_name(data) if isinstance(data, dict) else ""
        if not (isinstance(data, dict) and data.get("schema_version") == "brain-backup-v1"
                and _paired(man, arch_name)):
            continue
        arch_path = man.parent / arch_name
        try:
            st = os.lstat(arch_path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue  # orphaned or symlinked archive
        if want is not None:
            if data.get("vault_id") and want_ids:
                if data["vault_id"] not in want_ids:
                    continue
            elif data.get("source_vault") != want:
                continue
        points.append({**data, "manifest": str(man), "actual_bytes": st.st_size})
    # newest = longest signed history (it only grows), then the date: a copy made
    # while the clock was wrong never outranks a later one
    return sorted(points, key=lambda d: (_records(d), str(d.get("created_iso", ""))),
                  reverse=True)


def _records(point: dict[str, Any]) -> int:
    raw = point.get("audit_chain_records")
    if isinstance(raw, bool):
        return 0
    try:
        val = int(raw or 0)
        return val if val >= 0 else 0
    except (TypeError, ValueError):
        return 0


def last_verified(dest_dir: Path, key: bytes, source_vault: Path | None = None,
                  public_key_pem: bytes | None = None, *,
                  history_checkpoint: dict[str, Any] | None = None,
                  skip_manifests: set[str] | None = None,
                  live_chain: bytes | None = None) -> dict[str, Any] | None:
    """The newest recovery point (of ``source_vault`` when given) that passes the
    archive proof with ``key``, carries a signed history that verifies, AND
    continues ``history_checkpoint`` (or is a proven prefix of an unbroken
    ``live_chain`` when falling back past a corrupt newer copy), else None."""
    if public_key_pem is None:
        from .. import audit as _audit

        public_key_pem = _audit.public_key_pem(allow_legacy_import=False)
    skip = skip_manifests or set()
    for point in recovery_points(dest_dir, source_vault):
        man_path = Path(point["manifest"])
        if man_path.name in skip:
            continue
        if not (point.get("encrypted") and _records(point) > 0):
            continue
        chain = proven_history(man_path, key, public_key_pem)
        if chain is not None and chain_trusted_for_recovery(
            chain, history_checkpoint, public_key_pem=public_key_pem, live_chain=live_chain,
        ):
            return {**point, "archive_recorded": point.get("archive"),
                    "archive": str(archive_file(man_path))}
    return None
