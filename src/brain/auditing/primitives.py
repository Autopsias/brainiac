"""Chain format, hashing, the append lock and the one record writer.

The bottom of ``brain.auditing``: ``keys``, ``chain`` and ``key_import`` all build
on it. ``keys`` and ``chain`` re-export the names their callers already use.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Optional

from .. import config as _config
from .._support.key_support import AuditError

logger = logging.getLogger("brain.audit")

JSONL_FORMAT = "brain-audit-chain-jsonl-v1"

NULL_PREV_HASH = "0" * 64

_REQUIRED_KEYS = frozenset({"format", "ts", "verb", "path", "reason", "prev_hash", "sig"})

# Optional signed fields — allowed but not mandatory, so audit logs written
# before this field existed still verify. `content_sha256` binds the exact
# bytes written into the signature, making a post-commit edit of the note
# detectable (AuditChain.content_drift). Backward-compatible by design.
_OPTIONAL_KEYS = frozenset({"content_sha256"})

# --------------------------------------------------------------------------
# crypto
# --------------------------------------------------------------------------
def _require_crypto():
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise AuditError(
            "'cryptography' is required for the audit chain "
            "(pip install 'brainiac-cli[audit]')"
        ) from exc


def _sha256(text: str) -> str:
    # `surrogateescape` ON THE WAY OUT, to match how the log is read IN.
    # `AuditChain._lines()` decodes the log with `surrogateescape` so an
    # undecodable byte becomes a lone surrogate instead of raising, and its
    # docstring promises such a record surfaces as `not_canonical` /
    # `parse_failure` rather than taking down the verification. A plain
    # `.encode("utf-8")` here broke that promise: `verify()` ends each record
    # with `prev_hash = _sha256(s)`, so ONE 0xff byte anywhere in the chain
    # raised UnicodeEncodeError and aborted the whole pass, and the crash
    # reached `brain verify-audit` and the doctor rows (found by the s08
    # review, 2026-09-04, reproduced by appending {"corrupt":"\xff"} to a log).
    # Round-tripping instead hashes exactly the bytes on disk, which is what a
    # chain hash is for. Measured byte-identical to the old call for 2000/2000
    # ordinary strings — a string with no surrogates encodes the same either
    # way, so no existing hash moves.
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def _canonical(obj: dict) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@contextlib.contextmanager
def _exclusive_lock(log_path: Path) -> Generator[None, None, None]:
    """Cross-process exclusive lock for the append read-modify-write (F-07).

    Without this, two concurrent writers can both read the same last entry and
    emit two entries with an identical prev_hash, breaking the chain (the exact
    race that hit the owner vault on 2026-06-21). Holds a lock on a sidecar
    ``<log>.lock`` for the whole compute-prev-hash + append section.

    Best-effort on exotic platforms with neither fcntl nor msvcrt (documented),
    but covered on macOS/Linux (host) and Windows.
    """
    lock_path = log_path.with_name(log_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only and never through a symlink, same as the log it guards
    # (M-7, low finding "audit files are world-readable"). Not O_TRUNC:
    # nothing is ever written here, the file exists only to be flocked, and
    # truncating through a planted name is exactly what O_NOFOLLOW is for.
    flags = os.O_RDWR | os.O_CREAT
    for name in ("O_CLOEXEC", "O_NOFOLLOW", "O_NOINHERIT", "O_BINARY"):
        flags |= getattr(os, name, 0)
    fd = os.open(str(lock_path), flags, _config.SECURE_FILE_MODE)
    try:
        os.fchmod(fd, _config.SECURE_FILE_MODE)
    except (OSError, AttributeError):
        pass  # Windows / exotic fs: the mode bits are best-effort there
    locked_with = None
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            locked_with = "fcntl"
        except ImportError:
            try:
                msvcrt: Any = importlib.import_module("msvcrt")  # Windows-only module

                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                locked_with = "msvcrt"
            except Exception:  # fail-open: best-effort lock; locked_with=None records that none was taken  # noqa: BLE001 — logs a warning, leaves locked_with=None and writes unlocked
                logger.warning("audit lock not taken (msvcrt locking failed); writing unlocked", exc_info=True)
                locked_with = None  # best-effort fallback
        yield
    finally:
        if locked_with == "fcntl":
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
        elif locked_with == "msvcrt":
            try:
                msvcrt: Any = importlib.import_module("msvcrt")

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except Exception:  # fail-open: unlock failure is harmless, the fd is closed next  # noqa: BLE001 — ignores the failed unlock; os.close(fd) runs next
                pass
        os.close(fd)


def _public_pem_of(key) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


_TAIL_CHUNK_BYTES = 4096


def _extract_tail_candidates(
    chunk: bytes, tail_parts: list[bytes], *, at_start: bool,
) -> list[bytes]:
    """Split ``chunk`` on LF in O(len(chunk)) time without recopying ``tail_parts``."""
    if b"\n" not in chunk:
        tail_parts.append(chunk)
        if not at_start:
            return []
        joined = b"".join(reversed(tail_parts))
        tail_parts.clear()
        return [joined]
    parts = chunk.split(b"\n")
    if tail_parts:
        tail_parts.append(parts[-1])
        parts[-1] = b"".join(reversed(tail_parts))
        tail_parts.clear()
    if at_start:
        return parts
    tail_parts.append(parts[0])
    return parts[1:]


def _last_entry_of(log_path: Path) -> Optional[str]:
    """The last record line of a log (split strictly on LF), or None."""
    try:
        fh = log_path.open("rb")
    except FileNotFoundError:
        return None
    with fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        if pos == 0:
            return None
        tail_parts: list[bytes] = []
        while pos > 0:
            step = min(_TAIL_CHUNK_BYTES, pos)
            pos -= step
            fh.seek(pos, os.SEEK_SET)
            chunk = fh.read(step)
            candidates = _extract_tail_candidates(chunk, tail_parts, at_start=(pos == 0))
            for raw_line in reversed(candidates):
                line = raw_line.decode("utf-8", "surrogateescape")
                if line.lstrip().startswith("{"):
                    return line
        return None


def _write_entry(log_path: Path, key, verb: str, path: str, reason: str,
                 ts: str | None = None, content_sha256: str | None = None) -> str:
    """Sign and append one entry; the caller holds ``_exclusive_lock(log_path)``.
    Returns the timestamp written."""
    prev = _last_entry_of(log_path)
    prev_hash = _sha256(prev) if prev else NULL_PREV_HASH
    ts = ts or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "format": JSONL_FORMAT,
        "ts": ts,
        "verb": verb.strip(),
        "path": path.strip(),
        "reason": reason.strip(),
        "prev_hash": prev_hash,
    }
    if content_sha256 is not None:
        payload["content_sha256"] = content_sha256.strip()
    # STRICT utf-8 on the way IN, deliberately, and it is not the
    # `surrogateescape` used to READ the log back (`AuditChain._lines`,
    # `_sha256`). Reading has to be lenient — a byte already on disk must be
    # reportable as `parse_failure` rather than crashing the whole
    # verification. Writing has to be strict: a record this cannot canonically
    # encode raises here and the append FAILS, which is the safe direction.
    # Signing it under some repaired encoding would put a record in the chain
    # whose bytes no longer match what was signed. (raised as an advisory by
    # the s08 review, 2026-09-04)
    sig = base64.urlsafe_b64encode(
        key.sign(_canonical(payload).encode("utf-8"))
    ).decode("ascii")
    _append_record(log_path, _canonical({**payload, "sig": sig}))
    return ts


# --------------------------------------------------------------------------
# the log file itself
# --------------------------------------------------------------------------
def _append_record(log_path: Path, record: str) -> None:
    """Append one record + ``\n``, owner-only and never through a symlink.

    ``O_NOFOLLOW`` because the audit log is the one file whose bytes are the
    evidence: a symlink planted at its name would hand every signed append to
    whatever it points at. ``SECURE_FILE_MODE`` because the log carries every
    note path this vault has ever written — on a shared machine that is a
    readable map of the corpus, and it was world-readable until now. The
    ``fchmod`` tightens a log created before this change too; the open mode
    alone only applies at creation.
    """
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    for name in ("O_CLOEXEC", "O_NOFOLLOW", "O_BINARY"):
        flags |= getattr(os, name, 0)
    fd = os.open(str(log_path), flags, _config.SECURE_FILE_MODE)
    try:
        try:
            os.fchmod(fd, _config.SECURE_FILE_MODE)
        except (OSError, AttributeError):
            pass  # Windows / exotic fs: the mode bits are best-effort there
        data = (record + "\n").encode("utf-8")
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)
