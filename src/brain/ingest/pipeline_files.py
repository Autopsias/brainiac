"""Implement ingest filesystem transitions."""
from __future__ import annotations

import contextlib
import datetime as _dt
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any, NamedTuple
from . import deliverable_claims as claims
from . import pipeline_common as common
from .pipeline_move_rescue import _DIR_FLAGS as _DIR_FLAGS
from .pipeline_move_rescue import UnsafeVaultDir as UnsafeVaultDir
from .pipeline_move_rescue import _open_dir_nofollow as _open_dir_nofollow
from ..atomic_temp import write_text_atomic
from .._support.regular_file import read_regular_text
from ..notes import _SLUG_RE


#: Longest id a reader may splice into ``raw/<id>.md``: a 255-byte path component
#: minus ``.md``. Deliberately above ``notes.MAX_SLUG_BYTES`` (180): ids minted
#: before that cap, and ``<slug>-<ext>`` renditions, are legitimate and longer.
#: The charset is ASCII, so characters equal bytes.
MANIFEST_ID_MAX = 252


def manifest_path(vault: Path) -> Path:
    from .. import config

    return config.brain_runtime_dir(vault) / common.MANIFEST_RELPATH[0]


class ImportRecordDamaged(OSError):
    """The private import record exists, and its content is not usable."""


def private_record_path(vault: Path) -> Path | None:
    """The private copy of the import record, OFF THE MOUNT; ``None`` for the Cowork role.

    Keyed by the vault path, as ``tierguard_ring_pin.pin_path`` is: ``index_dir`` depends
    on ``.brain/vault-id``, a file that the Cowork machine can write."""
    from .. import config
    from .. import config_hostpaths as hp

    if config.role() == config.ROLE_VM:
        return None
    try:
        folder = hp.proven_off_mount(hp.host_private_base(), vault, what="private import record")
    except hp.HostPathUnsafe:
        folder = hp.proven_off_mount(hp.app_data_base(), vault,
                                     what="private import record (app-data fallback)")
    return folder / f"import-record-{hp.vault_slug8(vault)}.json"


def gone(path: Path) -> bool:
    """Nothing has this name. A name that cannot be checked is not gone."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _safe_links(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        raise ValueError("not an import record")
    return {sha: nid for sha, nid in data.items() if isinstance(nid, str)
            and len(nid) <= MANIFEST_ID_MAX and _SLUG_RE.fullmatch(nid)}


class SharedRecord(NamedTuple):
    """One read of the record on the mount. Each decision about the file uses this read."""

    links: dict[str, str] | None   # None when it is missing or not usable
    unread: bool = False           # it is there, and the system does not let us read it now
    dropped: bool = False          # it has entries that ``links`` leaves out


def read_shared_record(vault: Path, path: Path | None = None) -> SharedRecord:
    """Read the record on the mount, or a copy of it at ``path``."""
    path = path or manifest_path(vault)
    try:
        data = json.loads(read_nofollow(path, max_bytes=common.MAX_INGEST_BYTES).decode("utf-8"))
        links = _safe_links(data)
    except (ReadFailed, OSError):
        return SharedRecord(None, unread=not gone(path))
    except (ValueError, ReadRefused, RecursionError):  # deep nesting: RecursionError
        return SharedRecord(None)   # damaged, a link, a folder or too big
    return SharedRecord(links, dropped=len(links) != len(data))


def _free_name(path: Path, suffix: str) -> Path:
    """A sibling name that nothing has, for a file that we keep but could not use."""
    dest, i = path.with_suffix(suffix), 0
    while os.path.lexists(dest):
        i += 1
        dest = path.with_suffix(f"{suffix}.{i}")
    return dest


def read_private_record(vault: Path) -> dict[str, Any] | None:
    """``links``, ``rebuild`` (why it is not complete, or "") and ``unlinked`` (to tell the owner).

    ``None`` when there is no copy. A copy that cannot be read raises ``OSError``: to
    read it as empty would make every known file look new."""
    path = private_record_path(vault)
    try:
        raw = path.read_bytes() if path is not None else None
    except FileNotFoundError:
        return None
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        return {"links": _safe_links(data["links"]), "rebuild": str(data["rebuild"]),
                "unlinked": int(data["unlinked"])}
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ImportRecordDamaged(errno.EIO, "the private import record is damaged") from None


def _write_private_record(path: Path, record: dict[str, Any]) -> None:
    from .. import config

    write_text_atomic(path, json.dumps(record, indent=2, sort_keys=True))
    config.secure_file_permissions(path, 0o600)


def merge_private_record(
    vault: Path, links: dict[str, str], *, found: dict[str, str] | None = None,
    rebuild: str | None = None, unlinked: int = 0,
) -> dict[str, Any]:
    """Add ``links`` to the private copy and return that copy; nothing is removed.
    ``found`` are links from the mount: an entry of the private copy wins over them.

    A copy that starts here is not complete. Only ``import_record.ensure_import_record``
    gives ``rebuild``: "" when the copy is complete, else the reason why it waits. That
    call also replaces a damaged copy, after keeping it as ``.damaged``."""
    from ..auditing.primitives import _exclusive_lock

    path = private_record_path(vault)
    if path is None:
        return {"links": {**(found or {}), **links}, "rebuild": "", "unlinked": 0}
    with _exclusive_lock(path):
        try:
            record = read_private_record(vault)
        except ImportRecordDamaged:
            if rebuild is None:
                raise
            shutil.copy2(path, _free_name(path, ".damaged"))
            record = None
        record = record or {"links": {}, "rebuild": "it is not made yet", "unlinked": 0}
        record["links"] = {**(found or {}), **record["links"], **links}
        if rebuild is not None:
            record.update(rebuild=rebuild, unlinked=unlinked)
        _write_private_record(path, record)
    return record


def take_unlinked_notice(vault: Path) -> int:
    """How many originals have no link, once: the next call returns 0."""
    from ..auditing.primitives import _exclusive_lock

    path = private_record_path(vault)
    if path is None or not (read_private_record(vault) or {}).get("unlinked"):
        return 0
    with _exclusive_lock(path):
        record = read_private_record(vault)
        if record is None:
            return 0
        count, record["unlinked"] = record["unlinked"], 0
        _write_private_record(path, record)
    return count


def load_manifest(vault: Path) -> dict[str, str]:
    """sha256 -> raw note id, from the shared record joined with the private copy.

    The shared file sits on the VM-visible mount, so every id is untrusted: each
    reader turns it into ``raw/<id>.md``. Only a bare slug (the charset ``safe_slug``
    allows: no separator, no leading dot) of at most ``MANIFEST_ID_MAX`` characters
    survives; any other entry reads as absent. For the same hash the private entry
    wins, so no state of the shared file makes a known file look new."""
    private = read_private_record(vault)
    return {**(read_shared_record(vault).links or {}), **(private["links"] if private else {})}


def save_manifest(vault: Path, manifest: dict[str, str]) -> None:
    """Write the private copy, then the shared record from it (which repairs that one).

    While the private copy waits, a shared record that only cannot be read now stays in
    its place: a later run can read it, and it can hold the only copy of older links."""
    shared = read_shared_record(vault)
    record = merge_private_record(vault, manifest, found=shared.links)
    waits = bool(record["rebuild"])
    if shared.unread and waits:
        return
    links: dict[str, str] = record["links"]
    try:
        for _ in range(5):
            again = _replace_shared_record(vault, links, waits)
            if again is None:
                return
            links = again
        raise OSError(errno.EBUSY, "the shared import record changes all the time")
    except OSError:  # the private copy has every link
        if private_record_path(vault) is None:
            raise


def _replace_shared_record(
    vault: Path, links: dict[str, str], waits: bool,
) -> dict[str, str] | None:
    """Put ``links`` in the shared record. Another file took its place: the links to try again.

    Nothing is written over. The old file is moved first, and what happens to it depends
    on the bytes that were moved, not on an earlier read. It is deleted only when each of
    its entries is in the new record; else it stays beside it as ``.unusable-*``."""
    path = manifest_path(vault)
    old = path.with_suffix(f".unusable-{secrets.token_hex(8)}")
    with pinned_parent(path, 1) as (name, dir_fd):
        try:
            os.rename(name, name.with_name(old.name), src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            moved = read_shared_record(vault, old)
        except FileNotFoundError:
            moved = SharedRecord({})
    if moved.unread and waits:   # it became unreadable after the first read
        _put_back(old, path)
        return None
    try:
        links = merge_private_record(vault, {}, found={**(moved.links or {}), **links})["links"]
        write_new_nofollow(path, json.dumps(links, indent=2, sort_keys=True).encode("utf-8"), 1)
    except FileExistsError:
        return links
    except OSError:
        _put_back(old, path)
        raise
    if moved.links is not None and not moved.dropped and moved.links.items() <= links.items():
        old.unlink(missing_ok=True)
    return None


def _put_back(old: Path, path: Path) -> None:
    """Give a moved file its name again, unless another file has it: then it stays moved.

    The mount can change both the folder and ``old`` at any time: act through the pinned
    folder, and never follow a link, or a file of the host gets a second name there."""
    with contextlib.suppress(OSError, UnsafeVaultDir):
        if os.name == "nt":  # a rename refuses a taken name there
            os.rename(old, path)
            return
        with pinned_parent(path, 1) as (name, dir_fd):
            moved = name.with_name(old.name)
            os.link(moved, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            os.unlink(moved, dir_fd=dir_fd)


def failures_path(vault: Path) -> Path:
    from .. import config

    return config.brain_runtime_dir(vault) / common.FAILURES_RELPATH[0]


def load_failures(vault: Path) -> dict[str, int]:
    path = failures_path(vault)
    if not path.exists():
        return {}
    try:
        return json.loads(read_nofollow(path).decode("utf-8"))
    except (OSError, ValueError, ReadRefused):
        return {}


def save_failures(vault: Path, failures: dict[str, int]) -> None:
    path = failures_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(failures, indent=2, sort_keys=True))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ReadRefused(RuntimeError):
    """The entry is not a regular file we may read. Never ingest it."""


class ReadFailed(ReadRefused):
    """The operating system did not let us read it: a failed import."""


class ReadTooLarge(ReadRefused):
    """The entry is bigger than the caller's cap; the read stopped at it."""


def read_nofollow(path: Path, *, max_bytes: int | None = None, dir_fd: int | None = None) -> bytes:
    """Read a regular file WITHOUT following a symlink at the final component.

    A core copy of ``cos._read_nofollow`` (ADR 0013: ingest runs without COS),
    kept separate for the reason ``supersession.durability`` gives for its own copy of
    the atomic writer. ``O_NOFOLLOW`` refuses a swapped-in symlink at the
    syscall; Windows has no such flag, so ``is_symlink`` carries it there. The
    cap is enforced on the OPEN DESCRIPTOR, never on a ``stat()`` of the name,
    so every decision is made about the one object actually read (INT-04).
    With ``dir_fd``, ``path`` is a name inside that pinned directory.
    """
    fd = _open_regular_nofollow(path, dir_fd)
    try:
        chunks: list[bytes] = []
        total = 0
        while True:
            b = os.read(fd, 1 << 16)
            if not b:
                return b"".join(chunks)
            total += len(b)
            if max_bytes is not None and total > max_bytes:
                raise ReadTooLarge(f"{path.name} exceeds the {max_bytes}-byte cap")
            chunks.append(b)
    finally:
        os.close(fd)


def sha256_nofollow(path: Path, max_bytes: int) -> str:
    """Hash at most ``max_bytes`` of a regular file in chunks, never following a symlink."""
    fd = _open_regular_nofollow(path, None)
    try:
        digest = hashlib.sha256()
        while b := os.read(fd, min(1 << 16, max_bytes)):
            digest.update(b)
            max_bytes -= len(b)
        return digest.hexdigest()
    finally:
        os.close(fd)


def _open_regular_nofollow(path: Path, dir_fd: int | None) -> int:
    """Open a regular file read-only, refusing a symlink or any other entry."""
    import stat as _stat

    if dir_fd is None and path.is_symlink():
        raise ReadRefused(f"{path.name} is a symlink — refused")
    # O_NONBLOCK: a FIFO planted at the name would otherwise block the open
    # until a writer arrives, before the S_ISREG check below can refuse it
    # (same guard as ``cos._io``). It changes nothing for a regular file.
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError as exc:
        refusal = ReadRefused if exc.errno == errno.ELOOP else ReadFailed  # ELOOP: a swapped-in link
        raise refusal(f"{path.name} unreadable: {type(exc).__name__}") from None
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            raise ReadRefused(f"{path.name} is not a regular file — refused")
    except BaseException:
        os.close(fd)
        raise
    return fd


def content_key(path: Path) -> str:
    """Return the stable content key for retry accounting across renames.

    Read through ``read_nofollow`` on a descriptor: ``path`` is a name in a
    mount-writable directory, so a link or FIFO there must never be opened.
    Raises ``ReadRefused`` for one (and for a file over the ingest cap).
    """
    return sha256_bytes(read_nofollow(path, max_bytes=common.MAX_INGEST_BYTES))


_SLUG_SANITIZE = re.compile(r"[^A-Za-z0-9]+")


def slugify_stem(stem: str) -> str:
    cleaned = _SLUG_SANITIZE.sub("-", stem).strip("-").lower()
    if cleaned:
        return cleaned
    # LOW-02: a stem with no A-Za-z0-9 at all (a Portuguese/Japanese/etc.
    # filename) collapsed to the same bare "file" for every such drop, so
    # two of them on one day collided on one id (`<date>-file`). An 8-char
    # sha256 prefix of the ORIGINAL stem keeps different non-Latin
    # filenames apart while staying short and filesystem-safe.
    digest = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:8]
    return f"file-{digest}"


_ARCHIVE_NAME_SANITIZE = re.compile(r'[\x00-\x1f\x7f:"\\]')


def sanitize_archive_name(name: str) -> str:
    """Return a filename safe for immutable storage and YAML provenance."""
    cleaned = _ARCHIVE_NAME_SANITIZE.sub("_", name)
    return cleaned or "file"


_HAS_DIR_FD = os.open in os.supports_dir_fd


def refuse_symlinked_dirs(directory: Path, levels: int = 3) -> None:
    """Refuse when any of the last ``levels`` components of ``directory`` is a symlink.

    The inbox, quarantine, processing and archive trees can be shaped by an
    untrusted writer when the vault is co-located with the VM. ``mkdir`` and
    ``rename`` follow a planted directory link, so the host would create or
    move files outside the vault. ``lstat`` each component instead (SEC F5/F32).
    A missing component is fine: ``mkdir`` creates it as a real directory.
    This is a check, not a guard: a link can still be swapped in before the
    use. Where ``dir_fd`` exists, act through ``pinned_parent`` instead.
    """
    current = directory
    for _ in range(levels):
        if current.is_symlink():
            raise UnsafeVaultDir(f"{current.name} is a symlink — refused")
        if current.parent == current:
            break
        current = current.parent


@contextlib.contextmanager
def pinned_parent(path: Path, levels: int, create: bool = True) -> Generator[tuple[Path, int | None]]:
    """Yield ``(name, dir_fd)`` for acting on ``path`` inside its parent directory.

    The last ``levels`` components of the parent are each opened ``O_NOFOLLOW``
    relative to the one above, so refusing a symlink and using the directory are
    ONE operation on one inode: a link swapped in afterwards cannot redirect an
    ``openat``/``renameat`` made through ``dir_fd`` (F45). A symlink there raises
    ``UnsafeVaultDir``; a missing component is created as a real directory when
    ``create``, else it is an error; components above them are followed, as before.
    Pass ``name`` with ``dir_fd`` to ``os.open``/``os.rename``. Where ``dir_fd`` is
    unsupported (Windows), or ``levels`` is 0, it is the old check-then-use.
    """
    if levels < 1 or not _HAS_DIR_FD:
        refuse_symlinked_dirs(path.parent, levels)
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
        yield path, None
        return
    parts = path.parent.parts
    depth = min(levels, len(parts) - bool(path.parent.anchor))
    base = Path(*parts[: len(parts) - depth])
    if create:
        base.mkdir(parents=True, exist_ok=True)
    dir_fd = os.open(base, _DIR_FLAGS)
    for n, name in enumerate(parts[len(parts) - depth:], 1):
        try:
            child = _open_dir_nofollow(dir_fd, name, create)
        except NotADirectoryError:
            if create and n == depth:  # what mkdir(exist_ok=True) said of a plain file
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), name) from None
            raise
        finally:
            os.close(dir_fd)
        dir_fd = child
    try:
        yield Path(path.name), dir_fd
    finally:
        os.close(dir_fd)


def _write_new(path: Path, data: bytes, levels: int, create: bool) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    with pinned_parent(path, levels, create) as (name, dir_fd):
        fd = os.open(name, flags, 0o644, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=dir_fd)
            raise


def write_new_nofollow(path: Path, data: bytes, levels: int) -> None:
    """Create ``path`` with ``O_EXCL|O_NOFOLLOW``, ``levels`` of its directory pinned; never replace."""
    _write_new(path, data, levels, True)


def write_sidecar(path: Path, text: str, levels: int) -> None:
    """Write an advisory ``.reason.txt``; a pre-planted name is left untouched."""
    try:
        _write_new(path, text.encode("utf-8"), levels, False)  # its directory must exist
    except FileExistsError:
        pass


def move_path(src: Path, dest: Path, levels: int = 0) -> None:
    """Move ``src`` to ``dest``; ``levels`` of ``dest``'s directory are pinned.

    ``levels=0`` is the unchecked move. Pinned, a failed rename (``EXDEV`` too)
    is finished as ``shutil.move`` finished it, but through the pinned directory
    (``pipeline_move_rescue``): into a destination directory, else a link is
    recreated or a file is copied and unlinked. A directory ``src`` is not
    copied (that would leave the pin): the rename error is raised.
    """
    with pinned_parent(dest, levels) as (name, dir_fd):
        try:
            os.rename(src, name, dst_dir_fd=dir_fd)
        except OSError as exc:
            if dir_fd is None:
                shutil.move(str(src), str(dest))
            else:
                from .pipeline_move_rescue import finish_failed_rename

                finish_failed_rename(src, name, dir_fd, exc)


def claim_path(path: Path, processing_dir: Path, levels: int = 2) -> Path | None:
    """Atomically claim a drop, returning ``None`` when another worker won."""
    dest = processing_dir / path.name
    i = 0
    try:
        while dest.exists():
            i += 1
            dest = processing_dir / f"{path.stem}.{i}{path.suffix}"
        with pinned_parent(dest, levels) as (name, dir_fd):
            try:
                os.rename(path, name, dst_dir_fd=dir_fd)
            except OSError:
                return None
            with contextlib.suppress(OSError):
                os.utime(name, None, dir_fd=dir_fd)
    except PermissionError:
        # An unsearchable processing dir only failed the exists/rename; an ancestor raised.
        if processing_dir.is_dir():
            return None
        raise
    return dest


def unique_destination(target_dir: Path, name: str) -> Path:
    stem, suffix = Path(name).stem, Path(name).suffix
    dest = target_dir / name
    i = 0
    while dest.exists():
        i += 1
        dest = target_dir / f"{stem}.{i}{suffix}"
    return dest


#: Every folder from the drop zone down to the file is opened without following a link.
_CLAIM_LEVELS, _HELD_LEVELS = 6, 5


def _fresh_folder(root: Path, levels: int, prefix: str | None = None) -> Path:
    refuse_symlinked_dirs(root, levels)
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=root))


def new_claim_part(inbox: Path, prefix: str | None = None) -> Path:
    """Where to write a copy until it is complete: no run sees it here, so a half-written
    copy is never imported. :func:`publish_claim` turns it into a deliverable's claim.
    shortcut: a run killed during the copy leaves its ``.part`` (the source still
    exists); sweep these files when they take space."""
    return _fresh_folder(claims.claims_root(inbox), 3, prefix) / ".part"


def publish_claim(part: Path, level: str, project: str | None, name: str) -> Path:
    dest = claims.claim_folder(part.parent, level, project) / name
    move_path(part, dest, _CLAIM_LEVELS)
    return dest


def claim_deliverable(path: Path, inbox: Path, level: str, project: str | None) -> Path | None:
    """Claim a drop, or a claim that waits. ``None`` when another run took it, or when
    the move failed and the file is still where it was."""
    try:
        fresh = _fresh_folder(claims.claims_root(inbox), 3,
                              claims.RETRY_PREFIX if claims.is_retry(path) else None)
        if claims.origin_of(path) is not None:  # no longer waiting, before it shows in the new folder
            claims.set_time(path, _dt.datetime.now().timestamp())
        return claim_path(path, claims.claim_folder(fresh, level, project), _CLAIM_LEVELS)
    except OSError:
        return None


def give_back(claimed: Path, folder: Path) -> Path | None:
    """After a passing failure: a deliverable stays in its claim folder for the next
    run, and any other file goes back to ``folder``. An archive member is held
    instead (``claims.MEMBER_PREFIX``); the held path is returned."""
    origin = claims.origin_of(claimed)
    if origin is not None and claims.is_member(claimed):
        return _hold(claimed, origin, "archive_member_interrupted", [
            "the import of this file from inside an archive was interrupted; a retry "
            "on its own would reset the archive limits"])
    if origin is not None:
        claims.release(claimed)
    else:
        move_path(claimed, unique_destination(folder, claimed.name))
    return None


def _hold(claimed: Path, origin: claims.Origin, reason: str, warnings: list[str]) -> Path:
    """Keep a deliverable that cannot be imported; return where it is now."""
    inbox = claimed.parents[5]
    root = inbox / claims.HELD_DIRNAME / origin.level / (origin.project or "_none")
    dest = _fresh_folder(root, 4) / claimed.name
    move_path(claimed, dest, _HELD_LEVELS)
    lines = [f"held_reason: {reason}", *(f"- {w}" for w in warnings),
             f"- {claims.held_fields(claimed, dest)['remedy']}"]
    with contextlib.suppress(OSError):  # the run report says the same
        write_sidecar(dest.with_name(f"{dest.name}.reason.txt"), "\n".join(lines) + "\n",
                      _HELD_LEVELS)
    return dest


def _give_back_stale(stuck: Path, inbox: Path, key: str, failures: dict[str, int],
                     report: dict[str, list[Any]] | None) -> None:
    if (held := give_back(stuck, inbox)) is None:
        return
    failures.pop(key, None)  # an archive member: held, so its next drop starts fresh
    if report is not None:
        report["quarantined"].append({"file": stuck.name, "reason": "archive_member_interrupted",
                                      **claims.held_fields(stuck, held)})


def sweep_stale_processing(
    processing_dir: Path,
    inbox: Path,
    *,
    vault: Path,
    quarantine_dir: Path,
    failures: dict[str, int],
    report: dict[str, list[Any]] | None = None,
) -> None:
    """Return abandoned claims to the inbox or quarantine repeated crashes.

    A deliverable's claim folder is swept too, one call per folder: there the
    claim stays where it is for the next run, or is held (``deliverable_claims``)."""
    import stat as _stat

    if not processing_dir.is_dir():
        return
    # A planted link for ``_processing`` (or the inbox) would point this sweep's
    # read and rename at host files outside the vault. Do nothing and do not
    # raise: the drain's own symlink scan quarantines the link, so ingest goes on.
    if processing_dir.is_symlink() or processing_dir.parent.is_symlink():
        return
    now = _dt.datetime.now().timestamp()
    touched = False
    for stuck in list(processing_dir.iterdir()):
        try:
            st = stuck.lstat()  # the entry itself, never a link's target
        except OSError:
            continue
        if now - st.st_mtime < common.STALE_PROCESSING_SECONDS or claims.is_released(stuck, st):
            continue
        if _stat.S_ISLNK(st.st_mode):
            # Never a legitimate claim (the inbox scan skips links). Hand the link
            # itself back so the normal scan quarantines it; no hash, no count.
            move_path(stuck, unique_destination(inbox, stuck.name))
            continue
        if not _stat.S_ISREG(st.st_mode):
            continue
        try:
            key = content_key(stuck)
        except (OSError, ReadRefused):
            key = stuck.name
        count = failures.get(key, 0) + 1
        failures[key] = count
        touched = True
        if count >= common.MAX_INGEST_FAILURES:
            held = quarantine_claim(
                stuck,
                quarantine_dir,
                "repeated_ingest_failure",
                [
                    f"swept from stale {common.PROCESSING_DIRNAME}/ {count} time(s) — "
                    "process likely died mid-extraction (crash-death is "
                    "indistinguishable from poison after N attempts); giving up"
                ],
            )
            failures.pop(key, None)
            if report is not None:
                report["quarantined"].append({"file": stuck.name, "reason": "repeated_ingest_failure",
                                              **claims.held_fields(stuck, held)})
        else:
            _give_back_stale(stuck, inbox, key, failures, report)
    if touched:
        save_failures(vault, failures)


def create_exclusive_or_collision(
    dest: Path,
    data: bytes,
    known_sha: str | None = None,
) -> str:
    """Create ``dest`` without replacement, reporting idempotency or collision."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    with pinned_parent(dest, 3) as (name, dir_fd):
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except FileExistsError:
            try:
                existing = read_nofollow(name, dir_fd=dir_fd)
            except ReadRefused:
                return "collision"
            if existing == data:
                return "idempotent"
            data_sha = known_sha if known_sha is not None else sha256_bytes(data)
            return "idempotent" if sha256_bytes(existing) == data_sha else "collision"
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=dir_fd)
            raise
    return "written"


def scratch_directory(vault: Path) -> Path:
    """Return a scratch directory proven outside every VM-visible root."""
    from .. import config

    try:
        return config.proven_off_mount(Path(tempfile.gettempdir()), vault,
                                       what="ingest scratch dir")
    except config.HostPathUnsafe:
        directory = config.proven_off_mount(
            config.host_private_base() / "ingest-scratch",
            vault,
            what="ingest scratch dir (fallback)",
        )
        directory.mkdir(parents=True, exist_ok=True)
        config.secure_file_permissions(directory, 0o700)
        return directory


def extract_verified_buffer(
    handler: Any,
    data: bytes,
    suffix: str,
    vault: Path,
) -> Any:
    """Run a handler over a host-private copy of the verified bytes."""
    fd, tmp = tempfile.mkstemp(
        suffix=suffix or "",
        prefix="brain-ingest-",
        dir=scratch_directory(vault),
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        from .parse_worker import extract_isolated

        return extract_isolated(handler, Path(tmp))
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def existing_note_classification(vault: Path, existing_id: str) -> str | None:
    """Return the tier of an already-ingested raw note for safe reporting."""
    note_path = vault / "raw" / f"{existing_id}.md"
    if not note_path.is_file():
        return None
    from .. import frontmatter as fm

    try:
        meta, _ = fm.parse_text(read_regular_text(note_path))
    except OSError:
        return None
    value = meta.get("classification")
    return str(value) if value else None


def set_aside_operational(claimed: Path, inbox: Path, declared: str) -> Path | None:
    """Consume an operational artifact without admitting it as knowledge.

    A deliverable is held instead, at its level; the held path is returned."""
    if (origin := claims.origin_of(claimed)) is not None:
        return _hold(claimed, origin, f"operational_artifact:{declared}", [])
    dest_dir = inbox / common.OPERATIONAL_DIRNAME / declared
    dest = unique_destination(dest_dir, claimed.name)
    move_path(claimed, dest, 3)
    write_sidecar(
        dest_dir / f"{dest.name}.reason.txt",
        f"skipped_reason: operational_artifact:{declared}\n"
        "- this document declares its own operational type; it is the vault's\n"
        "  output, not knowledge about the business\n"
        "- set BRAIN_INGEST_ALLOW_OPERATIONAL=1 and re-drop it to override\n",
        3,
    )
    return None


def quarantine_claim(
    claimed: Path,
    quarantine_dir: Path,
    reason: str,
    warnings: list[str],
) -> Path | None:
    """Move a failed claim into a collision-safe quarantine sink.

    A deliverable is held instead, at its level; the held path is returned."""
    if (origin := claims.origin_of(claimed)) is not None:
        return _hold(claimed, origin, reason, warnings)
    dest_dir = quarantine_dir / reason
    dest = unique_destination(dest_dir, claimed.name)
    move_path(claimed, dest, 3)
    report_lines = [f"quarantine_reason: {reason}"] + [f"- {w}" for w in warnings]
    write_sidecar(dest_dir / f"{dest.name}.reason.txt", "\n".join(report_lines) + "\n", 3)
    return None
