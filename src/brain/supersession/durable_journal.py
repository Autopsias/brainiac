"""The one crash-recovery journal: version stamp, checksum, fsync, fail closed.

Three host-private journals are kept through it: the supersession rollback
record (``core/_supersession_journal.py``), the deliverables batch record
(``deliverables/apply.py``, also used by ``absorb.py``) and the drop lane's
pending anchors (``deliverables/drop_lane.py``). Each caller owns its path, its
version number and the error its users see.

It lives in this package because it needs ``durability`` and sits below both
``brain.core`` and ``brain.deliverables``; it must import neither.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .._support.vault_paths import secure_file_permissions
from ..atomic_temp import _CANNOT_SYNC, _replace_bytes, write_bytes_durable
from .durability import _fsync_dir_strict, _mkdir_durable


class JournalUnreadable(RuntimeError):
    """A journal exists but cannot be trusted. The file is never touched."""


def checksum(record: dict[str, Any]) -> str:
    """sha256 over ``record`` with ``checksum`` itself excluded.

    Canonical (``sort_keys``, no spaces) so the digest depends on the VALUES,
    not on dict ordering. It detects a torn or corrupted journal; it is not a
    tamper control: being off the mount is what makes a journal untamperable."""
    payload = {k: v for k, v in record.items() if k != "checksum"}
    # surrogatepass: a title taken from a file name that is not UTF-8.
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False).encode("utf-8", "surrogatepass")).hexdigest()


def _sync_dir_best_effort(d: Path) -> None:
    with contextlib.suppress(OSError):
        _fsync_dir_strict(d)


def write(path: Path, payload: dict[str, Any], *, version: int,
          digest: Callable[[dict[str, Any]], str] = checksum,
          mkdir: Callable[[Path], None] = _mkdir_durable) -> None:
    """Replace the journal atomically and durably, owner-only, or raise.
    :func:`write_best_effort` is the same without the promise of durability.

    A caller whose signed writes rest on this record must first call
    ``durability._require_durable_replace``; it is not done here because the
    drop lane also runs on Windows, where that call always refuses."""
    data = _signed(payload, version, digest)
    mkdir(path.parent)
    secure_file_permissions(path.parent, 0o700)   # never raises
    write_bytes_durable(path, data, mode=0o600)


def write_best_effort(path: Path, payload: dict[str, Any], *, version: int) -> None:
    """:func:`write` for the drop lane. It tries the same syncs, but a failed one,
    or a refused owner-only mode, does not stop an import: only a write or a
    rename that fails raises. After a real error of the FILE sync (not a
    filesystem that cannot sync) the new record is in place, the one before it
    stays as ``<name>.kept`` for a person, and the log says so. The next write
    that syncs removes that copy. A failed folder sync stays silent."""
    data = _signed(payload, version, checksum)
    _mkdir_durable(path.parent, fsync_dir=_sync_dir_best_effort)
    secure_file_permissions(path.parent, 0o700)
    kept = path.with_name(f"{path.name}.kept")
    unsynced = _replace_bytes(path, data, mode=0o600, strict=False)
    if unsynced is None:
        with contextlib.suppress(OSError):
            kept.unlink(missing_ok=True)
    elif unsynced.errno not in _CANNOT_SYNC:
        logging.getLogger(__name__).warning(
            "%s: the disk could not sync this record (%s); a power loss can damage it. "
            "The record before it, if it could be kept, is %s", path, unsynced, kept)
    _sync_dir_best_effort(path.parent)


def _signed(payload: dict[str, Any], version: int,
            digest: Callable[[dict[str, Any]], str]) -> bytes:
    record = {"v": version, **payload}
    record["checksum"] = digest(record)
    return json.dumps(record).encode("utf-8")


def load(path: Path) -> Any:
    """The parsed JSON at ``path``, or ``None`` when there is no such file.

    Not yet trusted: pass it to :func:`verify`. Raises
    :class:`JournalUnreadable`, with the cause attached, for a file that is
    there but cannot be read or parsed."""
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError) as exc:
        raise JournalUnreadable(str(exc)) from exc
    try:
        record = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise JournalUnreadable(str(exc)) from exc
    if record is None:   # a file holding `null` is not an absent journal
        raise JournalUnreadable("not an object: NoneType")
    return record


def verify(record: Any, *, version: int,
           digest: Callable[[dict[str, Any]], str] = checksum) -> None:
    """Raise :class:`JournalUnreadable` unless ``record`` carries ``version``
    and its own checksum."""
    found = record.get("v") if isinstance(record, dict) else None
    if found != version:
        raise JournalUnreadable(f"schema version {found!r}, expected {version}")
    want = digest(record)
    if record.get("checksum") != want:
        raise JournalUnreadable(
            f"checksum mismatch (recorded {record.get('checksum')!r}, "
            f"computed {want!r}) — the record is torn or was edited")


def clear(path: Path) -> None:
    """Durably forget a FINISHED journal. The unlink is fsynced, strictly: an
    entry that never reached the disk brings the journal back after a power
    loss, and recovery would then act on work that completed."""
    path.unlink(missing_ok=True)
    _fsync_dir_strict(path.parent)


def clear_best_effort(path: Path) -> None:
    """:func:`clear` for the drop lane: only a failed unlink raises. An entry a
    power loss brings back is dropped by ``recover``, which finds its anchor."""
    path.unlink(missing_ok=True)
    _sync_dir_best_effort(path.parent)
