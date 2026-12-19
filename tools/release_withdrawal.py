#!/usr/bin/env python3
"""Signed release eligibility / withdrawal model and authority separation (RELEASE-10).

Withdrawal is modeled strictly as a signed eligibility decision with narrow scope
and zero remote execution. The authority that stops a release is cryptographically
distinct from the authority that approves another.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

STABLE_TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
STABLE_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ED25519_PUB_RE = re.compile(r"^[0-9a-f]{64}$")
ED25519_SIG_RE = re.compile(r"^[0-9a-f]{128}$")
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")

AUTHORITY_PILOT_APPROVAL = "pilot-approval"
AUTHORITY_RELEASE_WITHDRAWAL = "release-withdrawal"
WITHDRAWAL_SCHEMA = "release-eligibility-decision/1"
WITHDRAWAL_STATE_SCHEMA = "release-withdrawal-state/1"
WITHDRAWAL_DECISION = "withdraw"
WITHDRAWAL_SCOPE = "eligibility_only"
RELEASE_WITHDRAWAL_DECISION_ENV = "BRAINIAC_RELEASE_WITHDRAWAL_DECISION"

ALLOWED_DIGEST_KEYS = frozenset({
    "export_sha256",
    "wheel_sha256",
    "wheel_content_sha256",
    "sdist_sha256",
    "sdist_content_sha256",
    "workspace_release_sha256",
    "workspace_archive_sha256",
    "npm_package_sha256",
    "npm_tarball_sha256",
    "npm_tarball_content_sha256",
})

FORBIDDEN_EXECUTION_KEYS = frozenset({
    "command", "cmd", "exec", "shell", "script", "hook", "hooks", "run",
    "uninstall", "downgrade_command", "download_url", "payload", "eval",
    "remote_command", "remediation_cmd",
})

_ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")


class PromotionError(ValueError):
    """Raised when pilot promotion, approval, or withdrawal verification fails closed."""


class AuthoritySeparationError(PromotionError):
    """Raised when approval and withdrawal authorities share a key or cross roles."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise PromotionError(f"duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _reject_json_constant(token: str) -> Any:
    raise PromotionError(f"unsupported JSON constant: {token!r}")


def parse_strict_json(raw: bytes | str) -> dict[str, Any]:
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    try:
        data = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise PromotionError(f"invalid JSON document: {exc}") from exc
    if not isinstance(data, dict):
        raise PromotionError("expected a JSON object")
    return data


def validate_stable_tag(tag: str) -> str:
    if not isinstance(tag, str) or not STABLE_TAG_RE.fullmatch(tag):
        raise PromotionError(f"tag must match ^v[0-9]+\\.[0-9]+\\.[0-9]+$, got {tag!r}")
    return tag[1:]


def validate_stable_version(version: str) -> str:
    if not isinstance(version, str) or not STABLE_VERSION_RE.fullmatch(version):
        raise PromotionError(f"version must match ^[0-9]+\\.[0-9]+\\.[0-9]+$, got {version!r}")
    return version


def validate_iso_utc(raw: Any, field: str) -> str:
    if not isinstance(raw, str) or not ISO_UTC_RE.fullmatch(raw):
        raise PromotionError(f"{field} must be a timezone-aware ISO-8601 UTC timestamp")
    try:
        dt = datetime.datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError as exc:
        raise PromotionError(f"{field} is not a valid timestamp: {exc}") from exc
    if dt.tzinfo is None:
        raise PromotionError(f"{field} must include timezone offset")
    return raw


def public_key_hex(private_key: Any) -> str:
    raw = private_key.public_key().public_bytes_raw()
    return raw.hex()


def sign_ed25519(private_key: Any, payload: bytes) -> str:
    return private_key.sign(payload).hex()


def load_public_key_hex(value_or_path: str | Path) -> str:
    if isinstance(value_or_path, Path):
        text = value_or_path.read_text(encoding="utf-8").strip()
    else:
        raw = str(value_or_path).strip()
        candidate = Path(raw)
        text = candidate.read_text(encoding="utf-8").strip() if raw and candidate.is_file() else raw
    low = text.lower()
    if not ED25519_PUB_RE.fullmatch(low):
        raise PromotionError("trusted Ed25519 public key must be 64 lowercase hex characters")
    return low


def _verify_ed25519_via_openssl(pub_bytes: bytes, payload: bytes, sig_bytes: bytes) -> bool:
    if not shutil.which("openssl"):
        return False
    spki_der = _ED25519_SPKI_PREFIX + pub_bytes
    with tempfile.TemporaryDirectory(prefix="ed25519-verify-") as tmp:
        root = Path(tmp)
        key_p, msg_p, sig_p = root / "pub.der", root / "msg.bin", root / "sig.bin"
        key_p.write_bytes(spki_der)
        msg_p.write_bytes(payload)
        sig_p.write_bytes(sig_bytes)
        proc = subprocess.run(
            [
                "openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER",
                "-inkey", str(key_p), "-rawin", "-in", str(msg_p), "-sigfile", str(sig_p),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc.returncode == 0


def _verify_ed25519_via_node(pub_hex: str, payload: bytes, sig_hex: str) -> bool:
    if not shutil.which("node"):
        return False
    script = (
        "const crypto = require('node:crypto');"
        "const spki = Buffer.from(process.argv[1], 'hex');"
        "const sig = Buffer.from(process.argv[2], 'hex');"
        "const msg = require('node:fs').readFileSync(0);"
        "const key = crypto.createPublicKey({key: spki, format: 'der', type: 'spki'});"
        "process.exit(crypto.verify(null, msg, key, sig) ? 0 : 1);"
    )
    spki_hex = (_ED25519_SPKI_PREFIX + bytes.fromhex(pub_hex)).hex()
    proc = subprocess.run(
        ["node", "-e", script, spki_hex, sig_hex],
        input=payload,
        capture_output=True,
        timeout=15,
    )
    return proc.returncode == 0


def verify_ed25519(public_key_hex_str: str, payload: bytes, signature_hex: str) -> None:
    pub = public_key_hex_str.strip().lower()
    sig = signature_hex.strip().lower()
    if not ED25519_PUB_RE.fullmatch(pub):
        raise PromotionError("invalid Ed25519 public key format")
    if not ED25519_SIG_RE.fullmatch(sig):
        raise PromotionError("invalid Ed25519 signature format")
    pub_bytes, sig_bytes = bytes.fromhex(pub), bytes.fromhex(sig)
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        if _verify_ed25519_via_openssl(pub_bytes, payload, sig_bytes):
            return
        if _verify_ed25519_via_node(pub, payload, sig):
            return
        raise PromotionError("Ed25519 signature verification failed")
    try:
        Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, payload)
    except (InvalidSignature, ValueError) as exc:
        raise PromotionError("Ed25519 signature verification failed") from exc


def assert_distinct_authorities(approval_public_key: str, withdrawal_public_key: str) -> None:
    app_key = load_public_key_hex(approval_public_key)
    wdr_key = load_public_key_hex(withdrawal_public_key)
    if app_key == wdr_key:
        raise AuthoritySeparationError(
            "release withdrawal authority key must be distinct from pilot approval authority key"
        )


def _find_forbidden_keys(obj: Any, forbidden: frozenset[str], prefix: str = "") -> list[str]:
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_low = str(k).strip().lower()
            loc = f"{prefix}.{k}" if prefix else str(k)
            if key_low in forbidden:
                hits.append(loc)
            hits.extend(_find_forbidden_keys(v, forbidden, loc))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(_find_forbidden_keys(item, forbidden, f"{prefix}[{idx}]"))
    return hits


def _validate_affected_digests(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict) or not raw:
        raise PromotionError("withdrawal decision must specify at least one affected_digests SHA-256")
    out: dict[str, str] = {}
    for key, val in raw.items():
        if key not in ALLOWED_DIGEST_KEYS:
            raise PromotionError(f"unsupported withdrawal digest key: {key!r}")
        if not isinstance(val, str) or not SHA256_RE.fullmatch(val):
            raise PromotionError(f"withdrawal digest {key!r} must be a 64-hex SHA-256")
        out[key] = val
    return out


def create_withdrawal_decision(
    *,
    version: str,
    affected_digests: dict[str, str],
    seq: int,
    reason: str,
    signer: Any,
    issued_at: str | None = None,
    approval_public_key: str | None = None,
    superseding_version: str | None = None,
) -> dict[str, Any]:
    """Create a signed, narrow-scope, non-executing release withdrawal decision."""
    validate_stable_version(version)
    clean_digests = _validate_affected_digests(affected_digests)
    if type(seq) is not int or seq < 1:
        raise PromotionError("withdrawal seq must be a positive integer")
    if not isinstance(reason, str) or not reason.strip():
        raise PromotionError("withdrawal reason must be a non-empty string")
    if superseding_version is not None:
        validate_stable_version(superseding_version)
    wdr_pub = public_key_hex(signer)
    if approval_public_key is not None:
        assert_distinct_authorities(approval_public_key, wdr_pub)
    ts = issued_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    validate_iso_utc(ts, "issued_at")
    payload: dict[str, Any] = {
        "schema": WITHDRAWAL_SCHEMA,
        "authority_role": AUTHORITY_RELEASE_WITHDRAWAL,
        "decision": WITHDRAWAL_DECISION,
        "scope": WITHDRAWAL_SCOPE,
        "remote_execution": False,
        "seq": seq,
        "version": version,
        "affected_digests": clean_digests,
        "issued_at": ts,
        "reason": reason.strip(),
        "superseding_version": superseding_version,
        "public_key": wdr_pub,
    }
    signature = sign_ed25519(signer, canonical_json_bytes(payload))
    return {**payload, "signature": signature}


def verify_withdrawal_decision(
    record: dict[str, Any],
    *,
    trusted_withdrawal_public_key: str,
    approval_public_key: str | None = None,
    min_seq: int = 1,
) -> dict[str, Any]:
    """Verify a signed withdrawal decision fail-closed (no remote execution, distinct authority)."""
    if not isinstance(record, dict):
        raise PromotionError("withdrawal decision must be a JSON object")
    trusted_pub = load_public_key_hex(trusted_withdrawal_public_key)
    if approval_public_key is not None:
        assert_distinct_authorities(approval_public_key, trusted_pub)
    forbidden = _find_forbidden_keys(record, FORBIDDEN_EXECUTION_KEYS)
    if forbidden:
        raise PromotionError(f"withdrawal decision forbids execution fields: {forbidden}")
    if record.get("schema") != WITHDRAWAL_SCHEMA:
        raise PromotionError(f"unexpected withdrawal schema: {record.get('schema')!r}")
    if record.get("authority_role") != AUTHORITY_RELEASE_WITHDRAWAL:
        raise AuthoritySeparationError("withdrawal decision must carry release-withdrawal authority_role")
    if record.get("decision") != WITHDRAWAL_DECISION:
        raise AuthoritySeparationError("withdrawal authority may only emit decision='withdraw'")
    if record.get("scope") != WITHDRAWAL_SCOPE or record.get("remote_execution") is not False:
        raise PromotionError("withdrawal decision must declare scope='eligibility_only' and remote_execution=false")
    seq = record.get("seq")
    if type(seq) is not int or seq < 1 or seq < min_seq:
        raise PromotionError(f"withdrawal seq {seq!r} violates monotonic floor {min_seq}")
    validate_stable_version(str(record.get("version") or ""))
    _validate_affected_digests(record.get("affected_digests"))
    validate_iso_utc(record.get("issued_at"), "issued_at")
    if not isinstance(record.get("reason"), str) or not record["reason"].strip():
        raise PromotionError("withdrawal reason must be non-empty")
    if record.get("superseding_version") is not None:
        validate_stable_version(str(record["superseding_version"]))
    if str(record.get("public_key") or "").lower() != trusted_pub:
        raise PromotionError("withdrawal public_key does not match trusted withdrawal authority key")
    sig = str(record.get("signature") or "")
    unsigned = {k: v for k, v in record.items() if k != "signature"}
    verify_ed25519(trusted_pub, canonical_json_bytes(unsigned), sig)
    return record


def withdrawal_matches_candidate(
    decision: dict[str, Any],
    *,
    version: str,
    digests: dict[str, str] | None = None,
) -> bool:
    if decision.get("version") == version:
        return True
    affected = decision.get("affected_digests") or {}
    for key, val in (digests or {}).items():
        if key in affected and affected[key] == val:
            return True
    return False


def create_withdrawal_state(
    *,
    seq: int,
    signer: Any,
    decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    issued_at: str | None = None,
    approval_public_key: str | None = None,
) -> dict[str, Any]:
    """Sign a tag-independent current withdrawal state containing 0+ verified withdrawal decisions."""
    if type(seq) is not int or seq < 1:
        raise PromotionError("withdrawal state seq must be a positive integer")
    wdr_pub = public_key_hex(signer)
    if approval_public_key is not None:
        assert_distinct_authorities(approval_public_key, wdr_pub)
    ts = issued_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    validate_iso_utc(ts, "issued_at")
    verified_decisions = [
        verify_withdrawal_decision(
            item,
            trusted_withdrawal_public_key=wdr_pub,
            approval_public_key=approval_public_key,
        )
        for item in decisions
    ]
    payload: dict[str, Any] = {
        "schema": WITHDRAWAL_STATE_SCHEMA,
        "authority_role": AUTHORITY_RELEASE_WITHDRAWAL,
        "scope": WITHDRAWAL_SCOPE,
        "remote_execution": False,
        "seq": seq,
        "issued_at": ts,
        "decisions": verified_decisions,
        "public_key": wdr_pub,
    }
    sig = sign_ed25519(signer, canonical_json_bytes(payload))
    return {**payload, "signature": sig}


def verify_withdrawal_state(
    record: dict[str, Any],
    *,
    trusted_withdrawal_public_key: str,
    approval_public_key: str | None = None,
    min_seq: int = 1,
) -> dict[str, Any]:
    """Verify a signed withdrawal state fail-closed (no remote execution, distinct authority)."""
    if not isinstance(record, dict):
        raise PromotionError("withdrawal state must be a JSON object")
    trusted_pub = load_public_key_hex(trusted_withdrawal_public_key)
    if approval_public_key is not None:
        assert_distinct_authorities(approval_public_key, trusted_pub)
    forbidden = _find_forbidden_keys(record, FORBIDDEN_EXECUTION_KEYS)
    if forbidden:
        raise PromotionError(f"withdrawal state forbids execution fields: {forbidden}")
    if record.get("schema") != WITHDRAWAL_STATE_SCHEMA:
        raise PromotionError(f"unexpected withdrawal state schema: {record.get('schema')!r}")
    if record.get("authority_role") != AUTHORITY_RELEASE_WITHDRAWAL:
        raise AuthoritySeparationError("withdrawal state must carry release-withdrawal authority_role")
    if record.get("scope") != WITHDRAWAL_SCOPE or record.get("remote_execution") is not False:
        raise PromotionError("withdrawal state must declare scope='eligibility_only' and remote_execution=false")
    seq = record.get("seq")
    if type(seq) is not int or seq < 1 or seq < min_seq:
        raise PromotionError(f"withdrawal state seq {seq!r} violates monotonic floor {min_seq}")
    validate_iso_utc(record.get("issued_at"), "issued_at")
    if str(record.get("public_key") or "").lower() != trusted_pub:
        raise PromotionError("withdrawal state public_key does not match trusted withdrawal authority key")
    decisions = record.get("decisions")
    if not isinstance(decisions, list):
        raise PromotionError("withdrawal state decisions must be a list")
    for entry in decisions:
        verify_withdrawal_decision(
            entry,
            trusted_withdrawal_public_key=trusted_pub,
            approval_public_key=approval_public_key,
        )
    sig = str(record.get("signature") or "")
    unsigned = {k: v for k, v in record.items() if k != "signature"}
    verify_ed25519(trusted_pub, canonical_json_bytes(unsigned), sig)
    return record


def verify_withdrawal_record(
    record: dict[str, Any],
    *,
    trusted_withdrawal_public_key: str,
    approval_public_key: str | None = None,
    min_seq: int = 1,
) -> dict[str, Any]:
    """Verify either a single withdrawal decision or a signed withdrawal state."""
    if not isinstance(record, dict):
        raise PromotionError("withdrawal record must be a JSON object")
    schema = record.get("schema")
    if schema == WITHDRAWAL_SCHEMA:
        return verify_withdrawal_decision(
            record,
            trusted_withdrawal_public_key=trusted_withdrawal_public_key,
            approval_public_key=approval_public_key,
            min_seq=min_seq,
        )
    if schema == WITHDRAWAL_STATE_SCHEMA:
        return verify_withdrawal_state(
            record,
            trusted_withdrawal_public_key=trusted_withdrawal_public_key,
            approval_public_key=approval_public_key,
            min_seq=min_seq,
        )
    raise PromotionError(f"unexpected withdrawal schema: {schema!r}")


def withdrawal_record_matches_candidate(
    record: dict[str, Any],
    *,
    version: str,
    digests: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Return the matching withdrawal decision if a verified decision or state blocks the candidate."""
    if record.get("schema") == WITHDRAWAL_STATE_SCHEMA:
        for entry in record.get("decisions") or ():
            if withdrawal_matches_candidate(entry, version=version, digests=digests):
                return entry
        return None
    if withdrawal_matches_candidate(record, version=version, digests=digests):
        return record
    return None


def parse_json_env_or_path(raw: str) -> dict[str, Any]:
    """Parse strict JSON either inline (starting with '{') or from a file path."""
    text = raw.strip()
    if not text:
        raise PromotionError("empty JSON input")
    if text.startswith("{"):
        return parse_strict_json(text)
    path = Path(text).expanduser()
    if not path.is_file():
        raise PromotionError(f"JSON file not found: {path}")
    return parse_strict_json(path.read_bytes())


def _legacy_client_response(
    installed_version: str, candidate_version: str | None, withdrawn: bool,
) -> dict[str, Any]:
    if withdrawn:
        return {
            "client_generation": "legacy",
            "installed_version": installed_version,
            "candidate_version": candidate_version,
            "eligible": False,
            "action": "registry_side_yank_and_supersede",
            "relies_on_client_policy": False,
            "registry_actions_required": [
                "yank_pypi_release",
                "deprecate_npm_version",
                "publish_superseding_patch_after_pilot",
            ],
            "installed_version_action": "preserve_data_until_superseding_stable_patch",
            "remote_execution": False,
            "preserves_user_data": True,
        }
    return {
        "client_generation": "legacy",
        "installed_version": installed_version,
        "candidate_version": candidate_version,
        "eligible": False,
        "action": "isolated_from_pilot_feed",
        "relies_on_client_policy": False,
        "registry_actions_required": ["keep_pilot_off_public_stable_index"],
        "installed_version_action": "remain_on_current_stable",
        "remote_execution": False,
        "preserves_user_data": True,
    }


def _offline_client_response(
    *,
    installed_version: str,
    candidate_version: str | None,
    candidate_digests: dict[str, str] | None,
    cached_decision: dict[str, Any] | None,
    trusted_withdrawal_public_key: str | None,
    approval_public_key: str | None,
    last_seen_seq: int,
) -> dict[str, Any]:
    if cached_decision is not None:
        if not trusted_withdrawal_public_key:
            raise PromotionError("trusted_withdrawal_public_key is required to verify cached decision")
        verified = verify_withdrawal_decision(
            cached_decision,
            trusted_withdrawal_public_key=trusted_withdrawal_public_key,
            approval_public_key=approval_public_key,
            min_seq=max(1, last_seen_seq),
        )
        if candidate_version and withdrawal_matches_candidate(
            verified, version=candidate_version, digests=candidate_digests,
        ):
            return {
                "client_generation": "modern",
                "online": False,
                "installed_version": installed_version,
                "candidate_version": candidate_version,
                "eligible": False,
                "freshness_verified": False,
                "action": "block_install_from_cached_withdrawal",
                "recheck_on_reconnect": True,
                "remote_execution": False,
                "preserves_user_data": True,
            }
    return {
        "client_generation": "modern",
        "online": False,
        "installed_version": installed_version,
        "candidate_version": candidate_version,
        "eligible": False,
        "freshness_verified": False,
        "action": "defer_until_online_recheck",
        "recheck_on_reconnect": True,
        "installed_version_action": "keep_working_local_install",
        "remote_execution": False,
        "preserves_user_data": True,
    }


def evaluate_client_withdrawal_response(
    *,
    client_generation: str,
    installed_version: str,
    candidate_version: str | None = None,
    candidate_digests: dict[str, str] | None = None,
    online: bool = True,
    decision: dict[str, Any] | None = None,
    cached_decision: dict[str, Any] | None = None,
    trusted_withdrawal_public_key: str | None = None,
    approval_public_key: str | None = None,
    last_seen_seq: int = 0,
) -> dict[str, Any]:
    """Define the deterministic withdrawal response for modern, offline, and legacy clients."""
    if client_generation == "legacy":
        is_withdrawn = decision is not None or cached_decision is not None
        return _legacy_client_response(installed_version, candidate_version, is_withdrawn)
    if client_generation != "modern":
        raise PromotionError(f"unsupported client_generation: {client_generation!r}")
    if not online:
        return _offline_client_response(
            installed_version=installed_version,
            candidate_version=candidate_version,
            candidate_digests=candidate_digests,
            cached_decision=cached_decision,
            trusted_withdrawal_public_key=trusted_withdrawal_public_key,
            approval_public_key=approval_public_key,
            last_seen_seq=last_seen_seq,
        )
    if decision is not None:
        if not trusted_withdrawal_public_key:
            raise PromotionError("trusted_withdrawal_public_key is required to verify decision")
        verified = verify_withdrawal_decision(
            decision,
            trusted_withdrawal_public_key=trusted_withdrawal_public_key,
            approval_public_key=approval_public_key,
            min_seq=max(1, last_seen_seq),
        )
        if candidate_version and withdrawal_matches_candidate(
            verified, version=candidate_version, digests=candidate_digests,
        ):
            installed_hit = installed_version == verified["version"]
            return {
                "client_generation": "modern",
                "online": True,
                "installed_version": installed_version,
                "candidate_version": candidate_version,
                "eligible": False,
                "freshness_verified": True,
                "action": "block_install",
                "installed_version_action": (
                    "preserve_data_and_notify_operator_once" if installed_hit else "keep_current_install"
                ),
                "auto_downgrade": False,
                "remote_execution": False,
                "preserves_user_data": True,
                "seq": verified["seq"],
            }
    return {
        "client_generation": "modern",
        "online": True,
        "installed_version": installed_version,
        "candidate_version": candidate_version,
        "eligible": True,
        "freshness_verified": True,
        "action": "allow_normal_eligibility_checks",
        "remote_execution": False,
        "preserves_user_data": True,
    }


def resolve_env_or_arg(explicit: str | None, env_var: str) -> str | None:
    if explicit and explicit.strip():
        return explicit.strip()
    env_val = os.environ.get(env_var, "").strip()
    return env_val or None
