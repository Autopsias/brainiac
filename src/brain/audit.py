"""Ed25519 signed hash-chain audit log on the write path (CORE-03).

Ported FROM SCRATCH from the owner vault's ``_audit_chain.py`` *pattern* (JSONL
entries, sha256 prev_hash linkage, domain-separated canonical payload, byte
authentication of the last entry). It is independent code — no vault import.

KEY CUSTODY (CORE-03 hardening): the signing key is resolved from the OS secret
store — macOS **Keychain** / Windows **Credential Manager** — or an injected env
PEM for unattended/sandbox runs. There is **no file fallback**: if no key
resolves, signing FAILS CLOSED (a write is refused rather than written unsigned).

Resolution precedence (first hit wins, all yield identical PEM bytes):
  1. ``$BRAIN_AUDIT_KEY_PEM``  — literal PEM (unattended / Cowork sandbox / tests)
  2. ``$BRAIN_AUDIT_KEY_CMD``  — shell command whose stdout is the PEM
  3. macOS Keychain           — ``security find-generic-password -s <svc> -a <acct> -w``
  4. Windows Credential Manager — via the ``keyring`` package if installed
  (NO bare-file fallback — by design, unlike the vault's transition shim.)
"""
from __future__ import annotations

import base64 as base64
import os
import shutil
import subprocess
import sys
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
    """Create-if-absent the audit signing key in the OS secret store (host setup).

    Idempotent: an existing resolvable key is NEVER touched — rotation would
    make the whole signed chain read as tampered. The PEM is stored hex-encoded
    (single line; the read path in ``_pem_from_keychain`` hex-decodes). Returns
    ``{"status": "present", "source": ...}`` or
    ``{"status": "created", "store": ...}``. Raises KeyUnavailable when no OS
    secret store is available to write to.
    """
    try:
        # The keys module is the one resolver AuditChain signs with, so a caller
        # that overrides it there moves signing and the public key together.
        _, source = _keys.resolve_signing_key()
        return {"status": "present", "source": source}
    except KeyUnavailable:
        pass

    service = os.environ.get("BRAIN_AUDIT_KEYCHAIN_SERVICE", KEYCHAIN_SERVICE_DEFAULT)
    account = (
        os.environ.get("BRAIN_AUDIT_KEYCHAIN_ACCOUNT")
        or os.environ.get("USER")
        or os.environ.get("USERNAME")
        or "default"
    )
    priv_pem, _pub = generate_key_pem()

    if sys.platform == "darwin" and shutil.which("security"):
        # `-w` with NO value and placed LAST makes `security` read the secret
        # from stdin instead of argv (its own help text: "Use of the -p or -w
        # options is insecure. Specify -w as the last option to be
        # prompted."). Passing the value as an argument (the old form) put
        # the private key in plain sight of any local user via `ps`. The
        # non-interactive stdin prompt asks for the secret TWICE (entry +
        # retype confirmation) — probed 2026-09-04 against a scratch
        # keychain: one line of stdin makes the retype read empty and the
        # confirmation silently fails ("passwords don't match"); the secret
        # must be written twice.
        secret_stdin = f"{priv_pem.hex()}\n{priv_pem.hex()}\n".encode("utf-8")
        try:
            out = subprocess.run(
                ["security", "add-generic-password",
                 "-s", service, "-a", account, "-w"],
                input=secret_stdin, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise KeyUnavailable(f"keychain store failed to run: {exc}") from exc
        if out.returncode != 0:
            # exit 45 = item already exists (raced/ACL-hidden) — never overwrite.
            raise KeyUnavailable(
                f"keychain store failed (exit {out.returncode}): "
                f"{out.stderr.decode('utf-8', 'replace').strip()}"
            )
        return {"status": "created", "store": f"keychain:{service}"}

    if sys.platform.startswith("win"):
        try:
            import keyring  # type: ignore

            keyring.set_password(service, account, priv_pem.decode("utf-8"))
            return {"status": "created", "store": f"credential-manager:{service}"}
        except Exception as exc:
            raise KeyUnavailable(f"Credential Manager store failed: {exc}") from exc

    raise KeyUnavailable(
        "no OS secret store available to write to (need macOS Keychain or "
        "Windows Credential Manager). For a custom custody backend set "
        "BRAIN_AUDIT_KEY_PEM or BRAIN_AUDIT_KEY_CMD instead."
    )


def public_key_pem() -> bytes:
    """Public PEM derived from the resolved signing key (for verify/distribution)."""
    key, _ = _keys.resolve_signing_key()
    return _public_pem_of(key)
