"""Ed25519 signed hash-chain audit log on the write path (CORE-03).

Ported FROM SCRATCH from the owner vault's ``_audit_chain.py`` *pattern* (JSONL
entries, sha256 prev_hash linkage, domain-separated canonical payload, byte
authentication of the last entry). It is independent code — no vault import.

KEY CUSTODY (ADR-0017): the signing key lives in an owner-only key file under
the app-data folder, the same on every operating system. If no key resolves,
signing FAILS CLOSED (a write is refused rather than written unsigned).

Resolution precedence (first hit wins):
  1. ``$BRAIN_AUDIT_KEY_PEM``  — literal PEM (unattended / Cowork sandbox / tests)
  2. ``$BRAIN_AUDIT_KEY_CMD``  — shell command whose stdout is the PEM
     (1 and 2 are ignored in managed mode)
  3. the key file             — ``<app-data base>/keys/audit-signing-key.pem``
  4. one-time legacy import   — macOS Keychain / Windows Credential Manager,
     copied into the key file when no file exists, then never consulted again
"""
from __future__ import annotations

import base64 as base64
import shutil as shutil  # re-exported: callers patch `brain.audit.shutil`
import subprocess as subprocess
import sys as sys
from datetime import datetime as datetime, timezone as timezone
from pathlib import Path as Path

# The chain class, key custody and the drift-disposition triage live in their
# own modules (2026-08-16 size ratchet); re-exported so every
# `brain.audit.<name>` caller (core, conftest, tests) is unchanged.
from .auditing import keys as _keys
from .auditing.chain import AuditChain as AuditChain
from .auditing.drift import (  # noqa: F401  (facade re-export)
    DRIFT_DISPOSITIONS_FILENAME as DRIFT_DISPOSITIONS_FILENAME,
    drift_dispositions_path as drift_dispositions_path,
    drift_summary as drift_summary,
    legacy_drift_dispositions_path as legacy_drift_dispositions_path,
    load_drift_dispositions as load_drift_dispositions,
    match_disposition as match_disposition,
    migrate_drift_dispositions as migrate_drift_dispositions,
)
from .auditing.keys import (  # noqa: F401  (facade re-export)
    JSONL_FORMAT as JSONL_FORMAT,
    KEYCHAIN_SERVICE_DEFAULT as KEYCHAIN_SERVICE_DEFAULT,
    NULL_PREV_HASH as NULL_PREV_HASH,
    AuditError as AuditError,
    KeyUnavailable as KeyUnavailable,
    _OPTIONAL_KEYS as _OPTIONAL_KEYS,
    _REQUIRED_KEYS as _REQUIRED_KEYS,
    _canonical as _canonical,
    _exclusive_lock as _exclusive_lock,
    _pem_from_cmd as _pem_from_cmd,
    _pem_from_credential_manager as _pem_from_credential_manager,
    _pem_from_keychain as _pem_from_keychain,
    _public_pem_of as _public_pem_of,
    _require_crypto as _require_crypto,
    _sha256 as _sha256,
    resolve_signing_key as resolve_signing_key,
)


def generate_key_pem() -> tuple[bytes, bytes]:
    """Return (private_pem, public_pem) for a fresh Ed25519 keypair (setup/tests)."""
    _require_crypto()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv_pem, pub_pem


def provision_signing_key() -> dict:
    """Create-if-absent the audit signing key in the key file (host setup).

    Idempotent: an existing resolvable key is NEVER touched — rotation would
    make the whole signed chain read as tampered. Returns ``status`` ``created`` or
    ``present`` (with ``source``), or ``refused`` (with ``reason``) when a key exists
    but is unusable, or a chain already has entries. Never writes the OS store.
    """
    try:
        # The keys module is the one resolver AuditChain signs with, so a caller
        # that overrides it there moves signing and the public key together.
        _, source = _keys.resolve_signing_key()
        return {"status": "present", "source": source}
    except _keys.NoKeyFound:
        pass
    except KeyUnavailable as exc:
        return {"status": "refused", "reason": str(exc)}
    return _keys.mint_key_file(generate_key_pem()[0])


def public_key_pem(*, allow_legacy_import: bool = True) -> bytes:
    """Public PEM derived from the resolved signing key (for verify/distribution)."""
    key, _ = _keys.resolve_signing_key(allow_legacy_import=allow_legacy_import)
    return _public_pem_of(key)
