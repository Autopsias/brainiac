"""Chain format constants, key custody and the append lock (below ``chain``).

``brain.audit`` re-exports every name here and documents the key resolution
order. ``AuditChain`` resolves its signing key HERE, so a test that fakes the
key for an append must patch this module.
"""
from __future__ import annotations

import contextlib
import importlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Generator, Optional

from .. import config as _config

# The facade's logger name, so log routing is unchanged by the split.
logger = logging.getLogger("brain.audit")

JSONL_FORMAT = "brain-audit-chain-jsonl-v1"

NULL_PREV_HASH = "0" * 64

_REQUIRED_KEYS = frozenset({"format", "ts", "verb", "path", "reason", "prev_hash", "sig"})

# Optional signed fields — allowed but not mandatory, so audit logs written
# before this field existed still verify. `content_sha256` binds the exact
# bytes written into the signature, making a post-commit edit of the note
# detectable (AuditChain.content_drift). Backward-compatible by design.
_OPTIONAL_KEYS = frozenset({"content_sha256"})

KEYCHAIN_SERVICE_DEFAULT = "profile-a-brain-audit-key"


class AuditError(RuntimeError):
    pass


class KeyUnavailable(AuditError):
    """No signing key resolved from any OS-secret-store path. Fail closed."""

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

# --------------------------------------------------------------------------
# key custody — OS secret store, NO file fallback
# --------------------------------------------------------------------------
def _pem_from_keychain(service: str, account: str) -> Optional[bytes]:
    if sys.platform != "darwin" or not shutil.which("security"):
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    text = out.stdout.decode("utf-8", "replace").strip()
    if "BEGIN" not in text and text and re.fullmatch(r"[0-9A-Fa-f]+", text):
        try:
            return bytes.fromhex(text)
        except ValueError:
            return out.stdout
    return out.stdout


def _pem_from_credential_manager(service: str, account: str) -> Optional[bytes]:
    # Windows Credential Manager via the optional `keyring` package.
    if not sys.platform.startswith("win"):
        return None
    try:
        import keyring  # type: ignore

        secret = keyring.get_password(service, account)
        return secret.encode("utf-8") if secret else None
    except Exception:  # fail-open: keyring is optional; None means no key from this source
        return None


def _pem_from_cmd(cmd: str) -> bytes:
    # NOTE: `cmd` is an OPERATOR-controlled env var (BRAIN_AUDIT_KEY_CMD), not
    # untrusted input. shell=True is intentional so custody backends can use a
    # pipeline (e.g. `age -d -i id key.pem.age`). Anyone able to set this env
    # var already has code execution, so shell=True adds no attack surface.
    try:
        # nosec B602 - operator-set env var (BRAIN_AUDIT_KEY_CMD), never untrusted
        # input; see the NOTE above and docs/SECURITY_NOTES.md.
        out = subprocess.run(cmd, shell=True, capture_output=True, timeout=20)  # noqa: S602  # nosemgrep: python.lang.security.audit.subprocess-shell-true.subprocess-shell-true
    except (OSError, subprocess.SubprocessError) as exc:
        raise KeyUnavailable(f"BRAIN_AUDIT_KEY_CMD failed to run: {exc}") from exc
    if out.returncode != 0 or not out.stdout.strip():
        raise KeyUnavailable(
            f"BRAIN_AUDIT_KEY_CMD failed (exit {out.returncode})"
        )
    return out.stdout


def resolve_signing_key():
    """Resolve the Ed25519 private key from the OS secret store. Fail closed.

    Returns (private_key_obj, source_label). Raises KeyUnavailable if nothing
    resolves — there is intentionally NO bare-key-file fallback.
    """
    _require_crypto()
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    service = os.environ.get("BRAIN_AUDIT_KEYCHAIN_SERVICE", KEYCHAIN_SERVICE_DEFAULT)
    account = (
        os.environ.get("BRAIN_AUDIT_KEYCHAIN_ACCOUNT")
        or os.environ.get("USER")
        or os.environ.get("USERNAME")
        or "default"
    )

    pem: Optional[bytes] = None
    source: Optional[str] = None

    # Managed endpoints ignore ad-hoc env/shell key custody — only the OS
    # keystore below is trusted (no PEM in a process env, no shell pipeline).
    allow_env_custody = not _config.is_managed()

    env_pem = os.environ.get("BRAIN_AUDIT_KEY_PEM") if allow_env_custody else None
    if env_pem:
        pem, source = env_pem.encode("utf-8"), "env:BRAIN_AUDIT_KEY_PEM"

    if pem is None and allow_env_custody and os.environ.get("BRAIN_AUDIT_KEY_CMD"):
        pem, source = _pem_from_cmd(os.environ["BRAIN_AUDIT_KEY_CMD"]), "env:BRAIN_AUDIT_KEY_CMD"

    if pem is None:
        kc = _pem_from_keychain(service, account)
        if kc:
            pem, source = kc, f"keychain:{service}"

    if pem is None:
        cm = _pem_from_credential_manager(service, account)
        if cm:
            pem, source = cm, f"credential-manager:{service}"

    if pem is None:
        raise KeyUnavailable(
            "No audit signing key resolved. Tried, in order: $BRAIN_AUDIT_KEY_PEM, "
            "$BRAIN_AUDIT_KEY_CMD, macOS Keychain, Windows Credential Manager. "
            "There is NO file fallback by design — the write path fails closed. "
            "Store the key in the OS secret store (or inject the PEM for unattended runs)."
        )
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    try:
        key = load_pem_private_key(pem, password=None)
    except Exception as exc:
        raise KeyUnavailable(f"resolved key [{source}] is not a valid PEM private key: {exc}") from exc
    # F-08: assert the key TYPE. load_pem_private_key accepts RSA/ECDSA/Ed25519;
    # a non-Ed25519 key would load here and only fail with a confusing TypeError
    # at sign() time. Fail closed with a clear message instead.
    if not isinstance(key, Ed25519PrivateKey):
        raise KeyUnavailable(
            f"resolved key [{source}] is {type(key).__name__}, expected Ed25519PrivateKey"
        )
    return key, source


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
            except Exception:  # fail-open: best-effort lock; locked_with=None records that none was taken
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
            except Exception:  # fail-open: unlock failure is harmless, the fd is closed next
                pass
        os.close(fd)


def _public_pem_of(key) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
