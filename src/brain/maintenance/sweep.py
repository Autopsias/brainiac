"""Workspace sweep into the inbox (WSP-01)."""
from __future__ import annotations

import ctypes
import datetime as datetime
import errno
import itertools as itertools
import json as json
import logging as logging
import re as re
import secrets
import shlex as shlex
import shutil
import stat
from pathlib import Path
from typing import Any
import os
import time

from .._support.noreplace_rename import _load_noreplace_rename


# ---------------------------------------------------------------------------
# Workspace sweep (WSP-01, 2026-07-11). A live working folder (e.g. an
# an Obsidian workspace folder) accumulates hundreds of session artifacts
# with no lifecycle. The sweep gives them one: a SETTLED file (mtime older
# than the age gate — nobody is editing it any more) is MOVED into the
# vault's `inbox/`, where the standard ingest drain archives the original
# immutably under `raw/originals/`, signs + writes the `raw/` note (with a
# filename-derived `document_date`), the next sync embeds it, and the
# monthly graphify wires it into the discovery graph. Content already
# ingested dedups by content hash (parked in the inbox duplicate dir), so
# the sweep is idempotent and never double-ingests.
#
# Scope rules (deliberately dumb): TOP-LEVEL FILES ONLY — subdirectories are
# other systems' machine state (skill packages, archives, trust runs) and are
# never touched; dotfiles are skipped; a source that is a symlink, and a symlink
# file inside a source, are never followed (F11: the Cowork VM can plant one
# in the workspace folder); the destination inbox and its vault dir are pinned
# the same way and refused when they are links (F201). Actively-edited files have a fresh
# mtime and are skipped by the age gate. Configuration: the sweep only runs
# when dirs are configured ($BRAIN_WORKSPACE_SWEEP_DIRS, os.pathsep-separated;
# $BRAIN_WORKSPACE_SWEEP_AGE_DAYS, default 14) — no config, no sweep.
# ---------------------------------------------------------------------------
WORKSPACE_SWEEP_DIRS_ENV = "BRAIN_WORKSPACE_SWEEP_DIRS"
WORKSPACE_SWEEP_AGE_ENV = "BRAIN_WORKSPACE_SWEEP_AGE_DAYS"
WORKSPACE_SWEEP_DEFAULT_AGE_DAYS = 14
WORKSPACE_SWEEP_SETTLE_SECONDS = 900.0


def workspace_sweep_config() -> tuple[list[tuple[Path, int | None]], int]:
    """Configured sweep sources + default age gate. Empty list = disabled.

    Each $BRAIN_WORKSPACE_SWEEP_DIRS entry is ``path`` or ``path=N`` — the
    per-dir age override (2026-07-11, round-5 benchmark): a CAPTURE folder
    (an inbox / a meetings drop folder) holds FINAL documents that
    settle in a day, while a WORKING folder needs the long gate so
    in-progress files are never swept. One global age starved the capture
    folders by a week; ``path=1`` fixes that per source."""

    raw = os.environ.get(WORKSPACE_SWEEP_DIRS_ENV, "").strip()
    dirs: list[tuple[Path, int | None]] = []
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        path_part, sep, age_part = entry.rpartition("=")
        if sep and age_part.isdigit():
            # age 0 is legal: same-day capture sweep (a 15-minute
            # write-settle guard still applies inside sweep_workspace).
            dirs.append((Path(path_part).expanduser(), int(age_part)))
        else:
            dirs.append((Path(entry).expanduser(), None))
    try:
        age = int(os.environ.get(WORKSPACE_SWEEP_AGE_ENV, ""))
    except ValueError:
        age = WORKSPACE_SWEEP_DEFAULT_AGE_DAYS
    if age < 1:
        age = WORKSPACE_SWEEP_DEFAULT_AGE_DAYS
    return dirs, age


def _open_dir_nofollow(d: Path) -> int | None:
    """Pin ``d`` as an open directory handle, refusing a symlink as its last
    component (ELOOP/ENOTDIR). The sweep source sits in a folder the untrusted
    Cowork VM can write, so it can swap ``d`` for a link to any owner folder at
    any time (F11); every list/stat/move below goes through this handle, so a
    swap AFTER the open cannot redirect it. ``None`` where the OS has no
    directory handles (Windows): the caller's ``is_symlink`` check carries it."""
    if not hasattr(os, "O_DIRECTORY"):
        return None
    return os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


class _InboxRefused(Exception):
    """The inbox, or the vault dir above it, is a symlink or was just swapped for one (F201)."""


class _SourceChanged(Exception):
    """The source file was replaced or modified after its age check."""


class _DestinationChanged(OSError):
    """The copied inbox entry vanished or was replaced/modified before commit."""


def _dev_ino(st: os.stat_result) -> tuple[int, int]:
    """Device + inode pair uniquely identifying an existing file on disk."""
    return (st.st_dev, st.st_ino)


def _stat_identity(st: os.stat_result) -> tuple[int, int, int, int]:
    """Identity + content-change fingerprint for a settled regular file."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _matches_expected(
    st: os.stat_result, expected: tuple[int, int, int, int], cutoff: float
) -> bool:
    """True only when ``st`` is the same unmodified regular file still within ``cutoff``."""
    return (
        stat.S_ISREG(st.st_mode)
        and _stat_identity(st) == expected
        and st.st_mtime <= cutoff
    )


def format_sweep_age(age_days: int) -> str:
    """Human-readable label for a sweep age cutoff."""
    return "0d (15m write-settle guard)" if age_days == 0 else f">{age_days}d"


def format_sweep_summary(res: dict[str, Any]) -> str:
    """Human-readable summary distinguishing per-folder cutoffs from the global default."""
    action = "would move" if res["dry_run"] else "moves"
    head = (
        f"sweep-workspace [dry_run={res['dry_run']}] "
        f"default_age={format_sweep_age(res['age_days'])} ({action} settled files): "
        f"{len(res['swept'])} swept, {res['skipped_active']} still active, "
        f"{res.get('skipped_changed', 0)} changed during sweep, "
        f"{res['skipped_unsupported']} unsupported, "
        f"{len(res['missing_dirs'])} missing dir(s), "
        f"{len(res['refused_dirs'])} refused symlinked dir(s), "
        f"{len(res['refused_inbox'])} refused symlinked inbox, "
        f"{len(res['errors'])} error(s)"
    )
    lines = [head]
    for d in res.get("dirs", []):
        eff = format_sweep_age(d["effective_age_days"])
        src = (
            f"per-folder override; default={format_sweep_age(res['age_days'])}"
            if d["age_source"] == "dir_override"
            else "global default"
        )
        lines.append(f"  dir {d['dir']}: effective_age={eff} ({src}) [{d['status']}]")
    if res["swept"] and not res["dry_run"]:
        lines.append(
            "next: `brain sync --publish` (or the nightly) drains "
            "inbox/ into signed raw/ notes"
        )
    return "\n".join(lines)


class _PinnedInbox:
    """The sweep destination, opened as a directory handle at the first real move.

    The Cowork VM writes the shared mount, so it can swap ``<vault>/inbox`` (or
    the vault dir) for a link to any owner folder. The vault dir is opened
    ``O_NOFOLLOW`` and the inbox relative to it, so a link swapped in after the
    lstat check is refused by the kernel (``_InboxRefused``), never followed; the
    name choice, the rename and the copy fallback all go through the handle."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: int | None = None

    def pin(self) -> int:
        if self.fd is not None:
            return self.fd
        self.path.parent.mkdir(parents=True, exist_ok=True)  # mkdir never follows a link
        vfd = self._open(self.path.parent)
        try:
            try:
                os.mkdir(self.path.name, dir_fd=vfd)
            except FileExistsError:
                pass
            ifd = self._open(self.path.name, vfd)
        finally:
            os.close(vfd)
        self.fd = ifd
        return ifd

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    @staticmethod
    def _open(name: Path | str, dir_fd: int | None = None) -> int:
        try:
            return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _InboxRefused(str(name)) from exc
            raise


def _unique_name_at(ifd: int, name: str) -> str:
    """First free name in the pinned inbox (``stem.N.suffix``, as ``unique_destination``);
    a planted link, even a dangling one, counts as taken."""
    stem, suffix, cand, i = Path(name).stem, Path(name).suffix, name, 0
    while True:
        try:
            os.stat(cand, dir_fd=ifd, follow_symlinks=False)
        except FileNotFoundError:
            return cand
        i += 1
        cand = f"{stem}.{i}{suffix}"


def _verify_source_at(
    dfd: int, name: str, expected: tuple[int, int, int, int], cutoff: float
) -> None:
    """Re-verify ``dfd/name`` is still the exact settled regular file we checked."""
    try:
        cur = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise _SourceChanged(f"`{name}` vanished before move") from exc
    if not stat.S_ISREG(cur.st_mode):
        raise shutil.SpecialFileError(f"`{name}` is not a regular file")
    if not _matches_expected(cur, expected, cutoff):
        raise _SourceChanged(f"`{name}` changed after age check")


_NOREPLACE_RENAME = _load_noreplace_rename()


def _unlink_if_same_inode_at(
    dfd: int, name: str, dev_ino: tuple[int, int]
) -> None:
    """Unlink ``dfd/name`` only when it still identifies ``dev_ino`` (never a replacement)."""
    try:
        cur = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if _dev_ino(cur) != dev_ino:
        return
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        pass


def _verify_dest_at(
    ifd: int, dst: str, dst_expected: tuple[int, int, int, int]
) -> None:
    """Verify ``ifd/dst`` still identifies the exact copied regular file."""
    try:
        cur = os.stat(dst, dir_fd=ifd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise _DestinationChanged(
            f"copied inbox entry `{dst}` vanished before source removal"
        ) from exc
    if not stat.S_ISREG(cur.st_mode) or _stat_identity(cur) != dst_expected:
        raise _DestinationChanged(
            f"copied inbox entry `{dst}` was replaced or modified before source removal"
        )


def _noreplace_rename_at(
    src_dfd: int, src_name: str, dst_dfd: int, orig_name: str
) -> bool:
    """Atomically move ``src_dfd/src_name`` into ``dst_dfd`` preserving the exact inode,
    never following symlinks, and never overwriting an existing destination."""
    if _NOREPLACE_RENAME is None:
        return False
    fn, flag = _NOREPLACE_RENAME
    src_bytes = os.fsencode(src_name)
    cand = orig_name
    for _ in range(1000):
        ctypes.set_errno(0)
        rc = fn(src_dfd, src_bytes, dst_dfd, os.fsencode(cand), flag)
        if rc == 0:
            return True
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            cand = _unique_name_at(dst_dfd, orig_name)
            continue
        if err in (
            errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.EPERM
        ):
            return False
        raise OSError(err, os.strerror(err), src_name)
    raise OSError(errno.EEXIST, f"could not find free restore name for `{orig_name}`")


def _link_restore_at(
    src_dfd: int, src_name: str, dst_dfd: int, orig_name: str
) -> bool:
    """Atomically restore ``src_dfd/src_name`` into ``dst_dfd`` via hard link without following symlinks."""
    src_dev_ino = _dev_ino(os.stat(src_name, dir_fd=src_dfd, follow_symlinks=False))
    cand = orig_name
    for _ in range(1000):
        try:
            os.link(
                src_name, cand,
                src_dir_fd=src_dfd, dst_dir_fd=dst_dfd, follow_symlinks=False,
            )
            try:
                linked_id = _dev_ino(os.stat(cand, dir_fd=dst_dfd, follow_symlinks=False))
            except FileNotFoundError:
                linked_id = src_dev_ino
            _unlink_if_same_inode_at(src_dfd, src_name, linked_id)
            return True
        except FileExistsError:
            cand = _unique_name_at(dst_dfd, orig_name)
        except OSError as exc:
            if exc.errno in (
                errno.EPERM, errno.EISDIR, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK
            ):
                return False
            raise
    raise OSError(errno.EEXIST, f"could not find free restore name for `{orig_name}`")


def _symlink_restore_at(
    src_dfd: int, src_name: str, dst_dfd: int, orig_name: str
) -> bool:
    """Lossless restore for an immutable symlink when atomic rename/link is unavailable."""
    st = os.stat(src_name, dir_fd=src_dfd, follow_symlinks=False)
    if not stat.S_ISLNK(st.st_mode):
        return False
    src_dev_ino = _dev_ino(st)
    target = os.readlink(src_name, dir_fd=src_dfd)
    cand = orig_name
    for _ in range(1000):
        try:
            os.symlink(target, cand, dir_fd=dst_dfd)
            _unlink_if_same_inode_at(src_dfd, src_name, src_dev_ino)
            return True
        except FileExistsError:
            cand = _unique_name_at(dst_dfd, orig_name)
    raise OSError(errno.EEXIST, f"could not find free restore name for `{orig_name}`")


def _park_unrestorable_at(src_dfd: int, src_name: str) -> str:
    """Hide an unrestorable inbox entry as a dotfile in place, keeping its inode and
    any open write file descriptors intact while preventing ingest drain pickup."""
    if src_name.startswith("."):
        return src_name
    parked = _unique_name_at(
        src_dfd, f".brain-sweep-unrestored-{os.getpid()}-{secrets.token_hex(6)}"
    )
    try:
        os.rename(src_name, parked, src_dir_fd=src_dfd, dst_dir_fd=src_dfd)
        return parked
    except OSError:
        return src_name


def _restore_renamed_at(
    src_dfd: int, src_name: str, dst_dfd: int, orig_name: str
) -> None:
    """Restore a post-rename-changed entry into ``dst_dfd`` while preserving its exact inode.

    Never copies and unlinks a regular file (which would discard concurrent writes
    to an open file descriptor) and never calls clobbering ``os.rename`` into ``dst_dfd``."""
    if _noreplace_rename_at(src_dfd, src_name, dst_dfd, orig_name):
        return
    if _link_restore_at(src_dfd, src_name, dst_dfd, orig_name):
        return
    if _symlink_restore_at(src_dfd, src_name, dst_dfd, orig_name):
        return
    parked = _park_unrestorable_at(src_dfd, src_name)
    raise OSError(
        errno.ENOTSUP,
        f"cannot atomically restore `{orig_name}` without no-clobber rename or "
        f"hard links; preserved inode at `{parked}` without copying or unlinking",
    )


def _claim_source_at(
    dfd: int, name: str, expected: tuple[int, int, int, int], cutoff: float
) -> str:
    """Atomically claim ``dfd/name`` to a private dotfile and verify it is still ``expected``."""
    staged = _unique_name_at(dfd, f".brain-sweep-{os.getpid()}-{secrets.token_hex(6)}")
    try:
        os.rename(name, staged, src_dir_fd=dfd, dst_dir_fd=dfd)
    except FileNotFoundError as exc:
        raise _SourceChanged(f"`{name}` vanished before unlink") from exc
    matched = False
    try:
        post = os.stat(staged, dir_fd=dfd, follow_symlinks=False)
        matched = _matches_expected(post, expected, cutoff)
    finally:
        if not matched:
            try:
                _restore_renamed_at(dfd, staged, dfd, name)
            except FileNotFoundError:
                pass
    if not matched:
        raise _SourceChanged(f"`{name}` changed before unlink")
    return staged


def _copy_to_inbox_at(
    dfd: int, name: str, ifd: int, dst: str,
    expected: tuple[int, int, int, int], cutoff: float,
) -> tuple[tuple[int, int], tuple[int, int, int, int]]:
    """Copy verified ``dfd/name`` into ``ifd/dst`` and return ``(dst_dev_ino, dst_expected)``."""
    # O_NONBLOCK: a FIFO swapped in for the file must not block the open.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    with os.fdopen(fd, "rb") as src:
        sst = os.fstat(fd)
        if not stat.S_ISREG(sst.st_mode):
            raise shutil.SpecialFileError(f"`{name}` is not a regular file")
        if not _matches_expected(sst, expected, cutoff):
            raise _SourceChanged(f"`{name}` changed before copy")
        # The source's own mode (umask can only narrow it): a 0600 file
        # must not turn group/world-readable inside the inbox.
        ofd = os.open(
            dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            stat.S_IMODE(sst.st_mode), dir_fd=ifd,
        )
        dst_dev_ino: tuple[int, int] | None = None
        try:
            with os.fdopen(ofd, "wb") as out:
                dst_dev_ino = _dev_ino(os.fstat(ofd))
                shutil.copyfileobj(src, out)
                out.flush()
                sst_after = os.fstat(fd)
                if not _matches_expected(sst_after, expected, cutoff):
                    raise _SourceChanged(f"`{name}` modified during copy")
                _verify_source_at(dfd, name, expected, cutoff)
                os.utime(ofd, ns=(sst.st_atime_ns, sst.st_mtime_ns))  # the inode, not a link
                dst_st = os.fstat(ofd)
                if dst_st.st_size != sst.st_size:
                    raise _DestinationChanged(
                        f"copied inbox entry `{dst}` size mismatch "
                        f"({dst_st.st_size} != {sst.st_size})"
                    )
                dst_expected = _stat_identity(dst_st)
        except BaseException:
            if dst_dev_ino is not None:
                _unlink_if_same_inode_at(ifd, dst, dst_dev_ino)
            raise
    return dst_dev_ino, dst_expected


def _copy_and_unlink_at(
    dfd: int, name: str, ifd: int, dst: str,
    expected: tuple[int, int, int, int], cutoff: float,
) -> None:
    """Copy ``name`` out of ``dfd`` into ``ifd/dst`` and unlink source only after
    verifying both the claimed source inode and the published inbox copy."""
    dst_dev_ino, dst_expected = _copy_to_inbox_at(
        dfd, name, ifd, dst, expected, cutoff
    )
    staged: str | None = None
    committed = False
    try:
        _verify_dest_at(ifd, dst, dst_expected)
        staged = _claim_source_at(dfd, name, expected, cutoff)
        _verify_dest_at(ifd, dst, dst_expected)
        committed = True
    except BaseException:
        try:
            if staged is not None and not committed:
                try:
                    _restore_renamed_at(dfd, staged, dfd, name)
                except FileNotFoundError:
                    pass
        finally:
            if not committed:
                _unlink_if_same_inode_at(ifd, dst, dst_dev_ino)
        raise
    # Commit point reached: ifd/dst still identifies the complete, verified copy
    # and dfd/staged is the exact claimed source inode. Never unlink ifd/dst if
    # source cleanup is interrupted or fails.
    try:
        os.unlink(staged, dir_fd=dfd)
    except FileNotFoundError:
        pass


def _reserve_name_at(ifd: int, name: str) -> tuple[str, tuple[int, int]]:
    """Take a free inbox name with an empty file, so a file that arrives between the
    choice of the name and the rename gets another name. Returns the name and its inode."""
    while True:
        dst = _unique_name_at(ifd, name)
        try:
            fd = os.open(
                dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=ifd
            )
        except FileExistsError:
            continue
        try:
            return dst, _dev_ino(os.fstat(fd))
        finally:
            os.close(fd)


def _move_at(
    dfd: int, name: str, ifd: int,
    expected: tuple[int, int, int, int], cutoff: float,
) -> str:
    """Move ``name`` out of ``dfd`` into ``ifd`` and return its inbox name. Refuses
    post-age-check changes and never replaces an inbox file."""
    _verify_source_at(dfd, name, expected, cutoff)
    dst, reserved = _reserve_name_at(ifd, name)
    try:
        os.rename(name, dst, src_dir_fd=dfd, dst_dir_fd=ifd)
    except BaseException as exc:
        _unlink_if_same_inode_at(ifd, dst, reserved)
        if not isinstance(exc, OSError) or exc.errno not in (errno.EXDEV, errno.ENOTDIR):
            raise
        if exc.errno == errno.ENOTDIR:  # a folder took the place of the file
            raise _SourceChanged(f"`{name}` is no longer a file") from exc
        _copy_and_unlink_at(dfd, name, ifd, dst, expected, cutoff)
        return dst
    post = os.stat(dst, dir_fd=ifd, follow_symlinks=False)
    if not _matches_expected(post, expected, cutoff):
        _restore_renamed_at(ifd, dst, dfd, name)
        raise _SourceChanged(f"`{name}` changed during rename")
    return dst


def _move_path_checked(
    p: Path, inbox: _PinnedInbox, name: str,
    expected: tuple[int, int, int, int], cutoff: float,
) -> None:
    """Non-dir_fd fallback (Windows): re-verify source before moving."""
    from ..ingest.pipeline import _move, _unique_dest

    try:
        cur = os.stat(p, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise _SourceChanged(f"`{name}` vanished before move") from exc
    if not stat.S_ISREG(cur.st_mode):
        raise shutil.SpecialFileError(f"`{name}` is not a regular file")
    if not _matches_expected(cur, expected, cutoff):
        raise _SourceChanged(f"`{name}` changed after age check")
    inbox.path.mkdir(parents=True, exist_ok=True)
    _move(p, _unique_dest(inbox.path, name))


def _issue_scheduled_receipt(inbox_path: Path, moved_name: str) -> str | None:
    """Issue a host-private receipt for a settled file swept into ``inbox``."""
    if inbox_path.name != "inbox":
        return None
    vault = inbox_path.parent
    moved = inbox_path / moved_name
    if not moved.is_file() or moved.is_symlink():
        return None
    try:
        from ..ingest import pipeline_files as pfiles
        from ..ingest import receipt_store as rstore
        from ..ingest import receipts as rmod

        principal = rstore.default_host_principal()
        if principal is None:
            return None
        data = pfiles.read_nofollow(moved, max_bytes=rstore.effective_transfer_limits().max_file_bytes)
        sha = pfiles.sha256_bytes(data)
        existing = rstore.find_reusable_receipt(
            vault, principal=principal, destination="inbox", sha256=sha,
        )
        if existing is not None:
            return str(existing["receipt_id"])
        origin = rmod.safe_origin_name(moved_name)
        rec = rmod.build_receipt_record(
            vault,
            principal=principal,
            destination="inbox",
            operation="ingest_scheduled",
            status="received",
            sha256=sha,
            size_bytes=len(data),
            verified_type=rmod.verify_media_type(data, origin),
            safe_origin=origin,
            source_trust="host_owner",
            classification="Internal",
        )
        rec["staged_file"] = moved_name
        rstore.save_receipt(vault, rec)
        return str(rec["receipt_id"])
    except Exception:  # noqa: BLE001 — scheduled receipt logging must not break sweep file moves
        return None


def _sweep_dir(d: Path, dfd: int | None, inbox: _PinnedInbox, cutoff: float,
               dry_run: bool, report: dict[str, Any]) -> None:
    """Sweep the settled top-level files of ``d`` (open as ``dfd``) into ``inbox``."""
    from ..ingest.handlers import handler_for

    for name in sorted(os.listdir(d if dfd is None else dfd)):
        p = d / name
        try:  # lstat: a symlink file is not a regular file, so it is skipped
            st = os.stat(p if dfd is None else name, dir_fd=dfd,
                         follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or name.startswith("."):
            continue
        if handler_for(p) is None:
            # Machine artifacts (.py, .json, .tsv, …) have no ingest
            # handler — sweeping them only detours through quarantine
            # (measured: 344 on the first real sweep). Leave them where
            # they live; the count keeps the skip honest.
            report["skipped_unsupported"] += 1
            continue
        if st.st_mtime > cutoff:
            report["skipped_active"] += 1
            continue
        if dry_run:
            report["swept"].append({"file": str(p), "would_move": True})
            continue
        expected = _stat_identity(st)
        try:
            if dfd is None:
                _move_path_checked(p, inbox, name, expected, cutoff)
                moved_name = name
            else:
                ifd = inbox.pin()
                moved_name = _move_at(dfd, name, ifd, expected, cutoff)
            rid = _issue_scheduled_receipt(inbox.path, moved_name)
            if rid:
                report.setdefault("receipts", []).append(
                    {"file": str(p), "receipt_id": rid},
                )
            report["swept"].append({"file": str(p)})
        except _SourceChanged:
            report["skipped_changed"] += 1
        except OSError as exc:
            report["errors"].append({"file": str(p), "error": str(exc)})


def sweep_workspace(
    dirs: list[Path] | list[tuple[Path, int | None]], inbox: Path, age_days: int,
    now: float | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    """Move settled top-level files from ``dirs`` into ``inbox``.

    ``dirs`` entries are ``Path`` (use the global ``age_days``) or
    ``(Path, age)`` tuples (per-dir override; ``None`` = global). Pure file
    motion — classification/signing/dedup all happen downstream in the
    ingest drain. Collisions uniquify (never clobber an inbox file).
    A source that is a symlink is refused (``refused_dirs``), never followed;
    so is an inbox (or vault dir) that is one (``refused_inbox``).
    Returns an honest report; a missing dir is reported, never raised."""

    if age_days < 0:
        raise ValueError(f"age_days must be >= 0 (got {age_days})")
    for entry in dirs:
        d, dir_age = entry if isinstance(entry, tuple) else (entry, None)
        if dir_age is not None and dir_age < 0:
            raise ValueError(f"per-dir age_days must be >= 0 for {d} (got {dir_age})")
    base_now = now if now is not None else time.time()
    report: dict[str, Any] = {
        "swept": [], "skipped_active": 0, "skipped_changed": 0,
        "skipped_unsupported": 0,
        "missing_dirs": [], "refused_dirs": [], "refused_inbox": [],
        "errors": [], "age_days": age_days, "dry_run": dry_run, "dirs": [],
    }
    if inbox.is_symlink() or inbox.parent.is_symlink():  # F201: never move through it
        report["refused_inbox"].append(str(inbox))
        return report
    dest = _PinnedInbox(inbox)
    for entry in dirs:
        d, dir_age = entry if isinstance(entry, tuple) else (entry, None)
        eff_age = dir_age if dir_age is not None else age_days
        # age 0 = capture-inbox mode: sweep same-day, but never a file
        # younger than 15 minutes (write-settle guard against partial copies).
        settle_seconds = (
            WORKSPACE_SWEEP_SETTLE_SECONDS if eff_age == 0 else eff_age * 86400.0
        )
        cutoff = base_now - settle_seconds
        dir_info: dict[str, Any] = {
            "dir": str(d),
            "effective_age_days": eff_age,
            "age_source": "dir_override" if dir_age is not None else "default",
            "settle_seconds": int(settle_seconds),
            "cutoff_epoch": cutoff,
            "status": "ok",
        }
        report["dirs"].append(dir_info)
        if d.is_symlink():  # F11: refused, never followed; reported by the fold
            dir_info["status"] = "refused"
            report["refused_dirs"].append(str(d))
            continue
        if not d.is_dir():
            dir_info["status"] = "missing"
            report["missing_dirs"].append(str(d))
            continue
        try:
            dfd = _open_dir_nofollow(d)
        except OSError as exc:
            if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                raise
            dir_info["status"] = "refused"
            report["refused_dirs"].append(str(d))  # swapped for a link just now
            continue
        try:
            _sweep_dir(d, dfd, dest, cutoff, dry_run, report)
        except _InboxRefused:  # swapped for a link after the check above
            report["refused_inbox"].append(str(inbox))
            break
        finally:
            if dfd is not None:
                os.close(dfd)
            dest.close()
    return report

# Cross-section binds, deferred past this module's own defs.
