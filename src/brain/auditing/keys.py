"""Signing-key custody (below ``chain``; format and lock live in ``primitives``).

``brain.audit`` re-exports every name here and documents the key resolution
order. ``AuditChain`` resolves its signing key HERE, so a test that fakes the
key for an append must patch this module.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Generator, Optional

from .. import config as _config
from .._support.key_support import (
    AuditError as AuditError,
    KeyUnavailable as KeyUnavailable,
)
from .._support import keystore as _keystore
from . import key_import as _key_import
from .primitives import (  # noqa: F401  (re-export)
    JSONL_FORMAT as JSONL_FORMAT,
    NULL_PREV_HASH as NULL_PREV_HASH,
    _OPTIONAL_KEYS as _OPTIONAL_KEYS,
    _REQUIRED_KEYS as _REQUIRED_KEYS,
    _canonical as _canonical,
    _exclusive_lock as _exclusive_lock,
    _public_pem_of as _public_pem_of,
    _require_crypto as _require_crypto,
    _sha256 as _sha256,
)

# The facade's logger name, so log routing is unchanged by the split.
logger = logging.getLogger("brain.audit")

KEYCHAIN_SERVICE_DEFAULT = "profile-a-brain-audit-key"


# --------------------------------------------------------------------------
# key custody — env, command, key file, one-time OS-store import (ADR-0017)
# --------------------------------------------------------------------------
def _pem_from_keychain(service: str, account: str) -> Optional[bytes]:
    out = _keystore.legacy_keychain(service, account)
    if out is None:
        return None
    text = out.decode("utf-8", "replace").strip()
    if "BEGIN" not in text and text and re.fullmatch(r"[0-9A-Fa-f]+", text):
        try:
            return bytes.fromhex(text)
        except ValueError:
            return out
    return out


_pem_from_credential_manager = _keystore.legacy_credential_manager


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
        # never the exception text: a timeout carries the whole command, key and all
        raise KeyUnavailable(f"BRAIN_AUDIT_KEY_CMD failed to run ({type(exc).__name__})") from None
    if out.returncode != 0 or not out.stdout.strip():
        raise KeyUnavailable(
            f"BRAIN_AUDIT_KEY_CMD failed (exit {out.returncode})"
        )
    return out.stdout


class NoKeyFound(KeyUnavailable):
    """No source holds a signing key (the one case where provision may mint)."""


# Where the audit log of the current caller is; asked only when a key is written.
# A caller that names none holds the $BRAIN_VAULT or ./vault log (§4.8).
_CALLER: ContextVar[Callable[[], Optional[Path]]] = ContextVar(
    "brain_key_caller", default=lambda: _key_import.vault_audit_log(None))


@contextlib.contextmanager
def _caller(own_log: Callable[[], Optional[Path]]) -> Generator[None, None, None]:
    token = _CALLER.set(own_log)
    try:
        yield
    finally:
        _CALLER.reset(token)


def caller_context(*, log_path: Path) -> contextlib.AbstractContextManager[None]:
    """The caller holds this audit log; it joins the chain set (§4.8)."""
    return _caller(lambda: Path(log_path).absolute())


def vault_context(vault) -> contextlib.AbstractContextManager[None]:
    """The caller selected this vault (``None``: ``$BRAIN_VAULT`` or ``./vault``)."""
    return _caller(lambda: _key_import.vault_audit_log(vault))


@contextlib.contextmanager
def _as_key_error() -> Generator[None, None, None]:
    """Callers of the import and provision path catch KeyUnavailable, not OSError."""
    try:
        yield
    except OSError as exc:
        raise KeyUnavailable(
            f"cannot write the signing key: {exc.filename or _keystore.key_dir()}: {exc}") from exc


def note_key_use(source: str) -> None:
    """Record a successful signing operation (§4.11)."""
    _keystore.record_key_use("signing", source)


def _load_private_key(pem: bytes, source: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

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
    return key


def _legacy_import() -> Optional[bytes]:
    """Read the old OS store (only reached with no key file) and import it."""
    identity = _keystore.legacy_identity("signing")
    service, account = identity["service"], identity["account"]
    for read, label in ((_pem_from_keychain, "keychain"),
                        (_pem_from_credential_manager, "credential-manager")):
        pem = read(service, account)
        if pem:
            key = _load_private_key(pem, f"{label}:{service}")
            with _as_key_error():
                return _key_import.import_signing(pem, key, identity, _CALLER.get()())
    return None


def _key_from_store(*, allow_legacy_import: bool = True):
    """The key file (importing it first if needed). A present file is final."""
    pem = _keystore.read_key("signing")
    if pem is None and allow_legacy_import:
        pem = _legacy_import()
    elif pem is not None:
        mismatch = _keystore.identity_mismatch("signing")
        if mismatch:
            raise _keystore.KeystoreError(
                f"{_keystore.key_path('signing')} was imported from service/account "
                f"{mismatch[0]['service']}/{mismatch[0]['account']}, but "
                "$BRAIN_AUDIT_KEYCHAIN_SERVICE/_ACCOUNT now name another. Fix the variables.")
    if pem is None:
        raise NoKeyFound(
            "No audit signing key resolved. Tried, in order: $BRAIN_AUDIT_KEY_PEM, "
            f"$BRAIN_AUDIT_KEY_CMD, the key file {_keystore.key_path('signing')}, macOS "
            "Keychain, Windows Credential Manager. The write path fails closed. Run "
            "`brain audit-key` on a new host, or restore the key file."
        )
    source = _keystore.source_label("signing")
    key = _load_private_key(pem, source)
    _key_import.recover_pending(key)
    return key, source


def resolve_signing_key(*, allow_legacy_import: bool = True):
    """Resolve the Ed25519 private key. Fail closed.

    Returns (private_key_obj, source_label): env PEM, key command (both ignored
    in managed mode), key file, one-time legacy import (when ``allow_legacy_import``
    is True). Raises KeyUnavailable if nothing resolves. It never mints a key.
    """
    _require_crypto()
    # Managed endpoints ignore ad-hoc env/shell key custody.
    if not _config.is_managed():
        env_pem = os.environ.get("BRAIN_AUDIT_KEY_PEM")
        if env_pem:
            source = "env:BRAIN_AUDIT_KEY_PEM"
            return _load_private_key(env_pem.encode("utf-8"), source), source
        if os.environ.get("BRAIN_AUDIT_KEY_CMD"):
            source = "env:BRAIN_AUDIT_KEY_CMD"
            return _load_private_key(_pem_from_cmd(os.environ["BRAIN_AUDIT_KEY_CMD"]), source), source
    return _key_from_store(allow_legacy_import=allow_legacy_import)


def mint_key_file(pem: bytes) -> dict:
    """Provision's write: ``created``, ``present`` or ``refused``."""
    key = _load_private_key(pem, "new")
    try:
        with _as_key_error():
            created = _key_import.provision(pem, key.public_key(), _CALLER.get()())
    except KeyUnavailable as exc:
        return {"status": "refused", "reason": str(exc)}
    source = _keystore.source_label("signing")
    return {"status": "created" if created else "present", "source": source}
