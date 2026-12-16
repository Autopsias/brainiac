"""DORMANT conditional at-rest encryption module (SEC-02).

Design v5 §2 walked back "encrypt the sensitive zone = load-bearing": on a
single-user machine with FileVault/BitLocker on, broad app-level encryption
above FDE is over-engineering. So this module exists but is **OFF by default**.
It switches on ONLY for a documented trigger (the flip-list), the most important
being an **off-device backup/sync** of a decrypted-readable copy — which is the
one place encryption genuinely matters (used by brain.runtime.backup, SEC-03).

Primitive: AES-256-GCM (authenticated). The key is kept in the key store of
ADR-0017 (docs/adr/0017-os-independent-key-store.md), in its own file, and is a
*separate* key from the signing key (encryption != signing). Fail-closed: if
encryption is requested but no key resolves, the operation refuses rather than
writing plaintext.

    from_env:   $BRAIN_ENCRYPTION_KEY  (base64 of 32 raw bytes)
    from_cmd:   $BRAIN_ENCRYPTION_KEY_CMD (stdout = base64 key)
    key file:   <app-data>/keys/encryption-key.b64 (owner-only)
    legacy:     the old OS store entry, imported into the key file once
Managed mode skips env and command.
"""
from __future__ import annotations

import base64
import os
import subprocess
from typing import Optional

from .. import config as _config
from .._support import keystore as _keystore
from .._support.key_support import KeystoreError

MAGIC = b"BRAINENCv1"          # token header so a wrong-format blob fails loudly
NONCE_LEN = 12                  # AES-GCM standard nonce
KEY_LEN = 32                    # AES-256
KEYCHAIN_SERVICE_DEFAULT = "profile-a-brain-encryption-key"

# The flip-list (design v5 §2). Encryption is OFF unless one of these holds.
FLIP_LIST: tuple[str, ...] = (
    "off-device backup or cloud sync of a decrypted-readable copy "
    "(iCloud/OneDrive/Dropbox/network share)",
    "genuinely regulated data (PCI mandated; MNPI/PII under a flagged regime)",
    "shared / multi-user machine (OS permissions are the weak point)",
    "a cyber team contractually mandates app-level encryption at rest",
)


class EncryptionError(RuntimeError):
    pass


class EncryptionKeyUnavailable(EncryptionError):
    """No usable encryption key. Fail closed."""


class EncryptionDisabled(EncryptionError):
    """Encryption is OFF (default) and was invoked without an explicit override."""


def is_enabled() -> bool:
    """True iff at-rest app-encryption has been flipped ON for this install.

    OFF by default. Enable with ``BRAIN_ENCRYPTION=on`` (or 1/true/yes). The
    backup path may still FORCE encryption regardless of this flag, because an
    off-device backup is the one place encryption matters even when the at-rest
    baseline stays FDE-only.
    """
    return os.environ.get("BRAIN_ENCRYPTION", "").strip().lower() in {"on", "1", "true", "yes"}


def _require_crypto():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise EncryptionError(
            "'cryptography' is required for the encryption module "
            "(pip install 'brainiac-cli[audit]')"
        ) from exc


def _decode_key(raw: bytes, source: str) -> bytes:
    """Accept a base64-encoded 32-byte key (or raw 32 bytes). Fail closed on a
    wrong-length key — never derive/pad silently."""
    raw = raw.strip()
    if len(raw) == KEY_LEN:
        return raw
    try:
        decoded = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise EncryptionKeyUnavailable(
            f"encryption key [{source}] is not base64 nor {KEY_LEN} raw bytes: {exc}"
        ) from exc
    if len(decoded) != KEY_LEN:
        raise EncryptionKeyUnavailable(
            f"encryption key [{source}] decodes to {len(decoded)} bytes; need {KEY_LEN} (AES-256)"
        )
    return decoded


def _legacy_import() -> Optional[bytes]:
    """Copy the old OS-store key (decoded as before) into the key file."""
    identity = _keystore.legacy_identity("encryption")
    service, account = identity["service"], identity["account"]
    for read, label in ((_keystore.legacy_keychain, "keychain"),
                        (_keystore.legacy_credential_manager, "credential-manager")):
        raw = (read(service, account) or b"").strip()
        if not raw:
            continue
        key = _decode_key(raw, f"{label}:{service}")
        folder = _keystore.ensure_key_dir()
        with _keystore.locked(folder / ".lock"):
            if not os.path.lexists(_keystore.key_path("encryption")):
                _keystore.record_legacy_identity("encryption", identity)
            material, _created = _keystore.create_key("encryption", base64.b64encode(key))
        if material != key:
            raise EncryptionKeyUnavailable(
                f"another process wrote a DIFFERENT key to {_keystore.key_path('encryption')} "
                "during the import. Check which key your backups use.")
        # Return what a fresh read of the published file holds (ADR-0017 §4.5.6).
        return _keystore.read_key("encryption")
    return None


def _key_from_store(*, allow_legacy_import: bool = True) -> tuple[bytes, str]:
    """The key file (importing it first if needed). A present file is final."""
    path = _keystore.key_path("encryption")
    payload = _keystore.read_key("encryption")
    if payload is None and allow_legacy_import:
        payload = _legacy_import()
    elif mismatch := _keystore.identity_mismatch("encryption"):
        raise EncryptionKeyUnavailable(
            f"{path} was imported from service/account "
            f"{mismatch[0]['service']}/{mismatch[0]['account']}, but "
            "$BRAIN_ENCRYPTION_KEYCHAIN_SERVICE/_ACCOUNT now name another. Fix the variables.")
    if payload is None:
        raise EncryptionKeyUnavailable(
            "No encryption key resolved. Tried, in order: $BRAIN_ENCRYPTION_KEY, "
            f"$BRAIN_ENCRYPTION_KEY_CMD, the key file {path}, macOS Keychain, Windows "
            "Credential Manager. Encryption fails closed: restore the key file."
        )
    source = _keystore.source_label("encryption")
    return _decode_key(payload, source), source


def _key_from_cmd(cmd: str) -> bytes:
    try:
        # `cmd` is an OPERATOR-controlled env var (BRAIN_ENCRYPTION_KEY_CMD),
        # not untrusted input -- mirrors audit._pem_from_cmd's BRAIN_AUDIT_
        # KEY_CMD rationale. shell=True is intentional so custody backends
        # can use a pipeline (e.g. `age -d -i id key.pem.age`); anyone able
        # to set this env var already has code execution, so shell=True adds
        # no attack surface. nosec B602 - see docs/SECURITY_NOTES.md §1.
        # nosemgrep: python.lang.security.audit.subprocess-shell-true.subprocess-shell-true, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
        out = subprocess.run(cmd, shell=True, capture_output=True, timeout=20)  # noqa: S602
    except (OSError, subprocess.SubprocessError) as exc:
        # never the exception text: a timeout carries the whole command, key and all
        raise EncryptionKeyUnavailable(
            f"BRAIN_ENCRYPTION_KEY_CMD failed to run ({type(exc).__name__})") from None
    if out.returncode != 0 or not out.stdout.strip():
        raise EncryptionKeyUnavailable(f"BRAIN_ENCRYPTION_KEY_CMD failed (exit {out.returncode})")
    return _decode_key(out.stdout, "env:BRAIN_ENCRYPTION_KEY_CMD")


def resolve_encryption_key(*, allow_legacy_import: bool = True) -> tuple[bytes, str]:
    """Resolve the 32-byte AES key. Fail closed; never mints a key.

    Returns (key_bytes, source_label): env value, key command (both ignored in
    managed mode), key file, one-time legacy import (when ``allow_legacy_import``
    is True).
    """
    # Managed endpoints ignore ad-hoc env/shell key custody (see config.is_managed).
    allow_env_custody = not _config.is_managed()

    env_key = os.environ.get("BRAIN_ENCRYPTION_KEY") if allow_env_custody else None
    if env_key:
        return _decode_key(env_key.encode("utf-8"), "env:BRAIN_ENCRYPTION_KEY"), "env:BRAIN_ENCRYPTION_KEY"

    cmd = os.environ.get("BRAIN_ENCRYPTION_KEY_CMD") if allow_env_custody else None
    if cmd:
        return _key_from_cmd(cmd), "env:BRAIN_ENCRYPTION_KEY_CMD"

    try:
        return _key_from_store(allow_legacy_import=allow_legacy_import)
    except (KeystoreError, OSError) as exc:
        raise EncryptionKeyUnavailable(str(exc)) from exc


def generate_key_b64() -> str:
    """Mint a fresh base64-encoded AES-256 key (for setup/tests)."""
    return base64.b64encode(os.urandom(KEY_LEN)).decode("ascii")


def encrypt_bytes(data: bytes, *, force: bool = False) -> bytes:
    """Encrypt ``data`` to a self-describing token (MAGIC || nonce || ciphertext).

    Refuses unless encryption is enabled (``is_enabled()``) OR ``force=True`` (the
    backup path forces it). Fails closed if no key resolves.
    """
    if not force and not is_enabled():
        raise EncryptionDisabled(
            "at-rest encryption is OFF (default). Set BRAIN_ENCRYPTION=on to enable, "
            "or call with force=True (the off-device backup path). Flip-list: "
            + "; ".join(FLIP_LIST)
        )
    _require_crypto()
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key, source = resolve_encryption_key()
    nonce = os.urandom(NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, data, MAGIC)
    _keystore.record_key_use("encryption", source)
    return MAGIC + nonce + ct


def decrypt_bytes(token: bytes, *, key: Optional[bytes] = None) -> bytes:
    """Decrypt a token produced by :func:`encrypt_bytes`. Authenticated — a
    tampered token (or wrong key) raises EncryptionError, never returns garbage.
    With ``key`` the resolver is not consulted (the ADR-0017 archive proof)."""
    _require_crypto()
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not token.startswith(MAGIC):
        raise EncryptionError("not a brain encryption token (bad magic header)")
    body = token[len(MAGIC):]
    if len(body) < NONCE_LEN + 16:
        raise EncryptionError("encryption token too short / truncated")
    nonce, ct = body[:NONCE_LEN], body[NONCE_LEN:]
    source = None
    if key is None:
        key, source = resolve_encryption_key()
    try:
        plaintext = AESGCM(key).decrypt(nonce, ct, MAGIC)
    except InvalidTag as exc:
        raise EncryptionError(
            "decryption failed: authentication tag mismatch (wrong key or tampered token)"
        ) from exc
    if source:
        _keystore.record_key_use("encryption", source)
    return plaintext
