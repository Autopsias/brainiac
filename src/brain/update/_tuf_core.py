"""TUF 1.0-conformant role metadata verification (root -> timestamp -> snapshot -> targets).

Uses ``cryptography`` Ed25519 primitives and strict canonical JSON (RFC 8785 subset:
sorted keys, compact separators, ASCII escaping, rejecting duplicate keys and
non-finite numbers). No custom signature algorithm or ad-hoc envelope is used.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import http.client
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, TypeGuard

SPEC_MAJOR = "1"
TUF_ROLES = ("root", "timestamp", "snapshot", "targets")
MAX_METADATA_BYTES = 1_048_576
MIN_DOWNLOAD_BYTES_PER_SECOND = 50_000  # more time only for the part of a file above the metadata limit
MAX_ROOT_ROTATIONS = 32
MAX_CLOCK_SKEW_SECONDS = 300.0

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
_SAFE_TARGET_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")


class TufVerificationError(ValueError):
    """Fail-closed TUF 1.0 verification error carrying a bounded reason code."""

    def __init__(self, message: str, *, reason_code: str = "feed_untrusted") -> None:
        super().__init__(message)
        self.reason_code = reason_code


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize ``obj`` to deterministic canonical JSON bytes for TUF signing/hashing."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise TufVerificationError(f"duplicate JSON key {key!r}", reason_code="lookup_malformed")
        out[key] = val
    return out


def _reject_constant(token: str) -> Any:
    raise TufVerificationError(f"unsupported JSON constant {token!r}", reason_code="lookup_malformed")


def parse_strict_json(raw: bytes | str) -> dict[str, Any]:
    """Parse a bounded UTF-8 JSON object rejecting duplicate keys and NaN/Infinity."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_METADATA_BYTES:
            raise TufVerificationError("metadata exceeds maximum size", reason_code="lookup_malformed")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TufVerificationError(f"invalid UTF-8 metadata: {exc}", reason_code="lookup_malformed") from exc
    else:
        if len(raw.encode("utf-8")) > MAX_METADATA_BYTES:
            raise TufVerificationError("metadata exceeds maximum size", reason_code="lookup_malformed")
        text = raw
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except TufVerificationError:
        raise
    except (ValueError, RecursionError) as exc:
        raise TufVerificationError(f"invalid JSON metadata: {exc}", reason_code="lookup_malformed") from exc
    if not isinstance(parsed, dict):
        raise TufVerificationError("TUF metadata must be a JSON object", reason_code="lookup_malformed")
    return parsed


def is_exact_int(val: Any) -> TypeGuard[int]:
    return isinstance(val, int) and not isinstance(val, bool)


def utc_now(now: datetime.datetime | None = None) -> datetime.datetime:
    dt = now or datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def format_utc(dt: datetime.datetime) -> str:
    return utc_now(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(raw: Any, *, field: str = "expires") -> datetime.datetime:
    if not isinstance(raw, str) or not _ISO_UTC_RE.fullmatch(raw.strip()):
        raise TufVerificationError(f"{field} must be a UTC ISO-8601 timestamp", reason_code="lookup_malformed")
    text = raw.strip()
    try:
        dt = datetime.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError as exc:
        raise TufVerificationError(f"invalid {field} timestamp: {exc}", reason_code="lookup_malformed") from exc
    if dt.tzinfo is None:
        raise TufVerificationError(f"{field} missing timezone", reason_code="lookup_malformed")
    return dt.astimezone(datetime.timezone.utc)


def is_hex64(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX64_RE.fullmatch(val))


def parse_state_high_water(state: dict[str, Any]) -> datetime.datetime | None:
    """Read optional UTC high-water mark from persisted TUF state, failing closed on corruption."""
    raw = state.get("high_water_utc")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TufVerificationError("corrupt high_water_utc watermark in state.json", reason_code="feed_untrusted")
    return parse_utc(raw, field="high_water_utc")


def parse_state_withdrawals(state: dict[str, Any]) -> dict[str, Any]:
    """Read optional withdrawn_versions map from persisted TUF state, failing closed on corruption."""
    raw = state.get("withdrawn_versions")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise TufVerificationError("corrupt withdrawn_versions mapping in state.json", reason_code="feed_untrusted")
    return dict(raw)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tuf_keyid(key_obj: dict[str, Any]) -> str:
    """Compute the standard TUF 1.0 keyid (SHA-256 of canonical key object)."""
    _validate_key_object(key_obj)
    return sha256_bytes(canonical_json_bytes(key_obj))


def _validate_key_object(key_obj: Any) -> str:
    """Validate a TUF 1.0 Ed25519 key object and return its 64-hex public key."""
    if not isinstance(key_obj, dict):
        raise TufVerificationError("TUF key entry must be an object", reason_code="feed_untrusted")
    if key_obj.get("keytype") != "ed25519" or key_obj.get("scheme") != "ed25519":
        raise TufVerificationError("only TUF ed25519 keys/schemes are supported", reason_code="feed_untrusted")
    keyval = key_obj.get("keyval")
    if not isinstance(keyval, dict) or set(keyval.keys()) != {"public"}:
        raise TufVerificationError("invalid TUF keyval object", reason_code="feed_untrusted")
    pub = keyval.get("public")
    if not isinstance(pub, str) or not _HEX64_RE.fullmatch(pub):
        raise TufVerificationError("TUF Ed25519 public key must be 64 lowercase hex chars", reason_code="feed_untrusted")
    extra = set(key_obj.keys()) - {"keytype", "scheme", "keyval"}
    if extra:
        raise TufVerificationError(f"unexpected fields in TUF key object: {sorted(extra)}", reason_code="feed_untrusted")
    return pub


def _verify_ed25519(pub_hex: str, payload: bytes, sig_hex: str) -> bool:
    if not _HEX64_RE.fullmatch(pub_hex) or not _HEX128_RE.fullmatch(sig_hex):
        return False
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex)).verify(bytes.fromhex(sig_hex), payload)
        return True
    except (InvalidSignature, ValueError):
        return False


def _validate_envelope(meta: dict[str, Any], expected_type: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if set(meta.keys()) != {"signed", "signatures"}:
        raise TufVerificationError(
            f"{expected_type} metadata must have exactly 'signed' and 'signatures'",
            reason_code="lookup_malformed",
        )
    signed = meta.get("signed")
    sigs = meta.get("signatures")
    if not isinstance(signed, dict) or not isinstance(sigs, list):
        raise TufVerificationError(f"{expected_type} metadata has invalid envelope types", reason_code="lookup_malformed")
    if signed.get("_type") != expected_type:
        raise TufVerificationError(
            f"expected _type={expected_type!r}, got {signed.get('_type')!r}",
            reason_code="feed_untrusted",
        )
    spec = signed.get("spec_version")
    if not isinstance(spec, str) or not spec.startswith(f"{SPEC_MAJOR}."):
        raise TufVerificationError(f"unsupported TUF spec_version {spec!r}", reason_code="feed_untrusted")
    ver = signed.get("version")
    if not is_exact_int(ver) or ver < 1:
        raise TufVerificationError(f"{expected_type} version must be an integer >= 1", reason_code="lookup_malformed")
    parse_utc(signed.get("expires"), field=f"{expected_type}.expires")
    return signed, sigs


def verify_role_signatures(
    meta: dict[str, Any],
    *,
    role_name: str,
    keys: dict[str, dict[str, Any]],
    role_spec: dict[str, Any],
) -> dict[str, Any]:
    """Verify threshold distinct valid Ed25519 signatures for ``role_name``."""
    signed, sigs = _validate_envelope(meta, role_name)
    threshold = role_spec.get("threshold")
    authorized_ids = role_spec.get("keyids")
    if not is_exact_int(threshold) or threshold < 1 or not isinstance(authorized_ids, list) or not authorized_ids:
        raise TufVerificationError(f"invalid role definition for {role_name}", reason_code="feed_untrusted")
    authorized = set(authorized_ids)
    payload = canonical_json_bytes(signed)
    valid_keyids: set[str] = set()
    for entry in sigs:
        if not isinstance(entry, dict):
            continue
        kid = entry.get("keyid")
        sig = entry.get("sig")
        if not isinstance(kid, str) or not isinstance(sig, str):
            continue
        if kid not in authorized or kid in valid_keyids:
            continue
        key_obj = keys.get(kid)
        if key_obj is None:
            continue
        pub_hex = _validate_key_object(key_obj)
        if tuf_keyid(key_obj) != kid:
            continue
        if _verify_ed25519(pub_hex, payload, sig):
            valid_keyids.add(kid)
    if len(valid_keyids) < threshold:
        raise TufVerificationError(
            f"{role_name} threshold not met ({len(valid_keyids)}/{threshold} valid distinct signatures)",
            reason_code="feed_untrusted",
        )
    return signed


def validate_root_structure(meta: dict[str, Any]) -> dict[str, Any]:
    """Validate structural invariants of a TUF 1.0 root metadata object."""
    signed, _ = _validate_envelope(meta, "root")
    if type(signed.get("consistent_snapshot")) is not bool:
        raise TufVerificationError("root.consistent_snapshot must be boolean", reason_code="lookup_malformed")
    keys = signed.get("keys")
    roles = signed.get("roles")
    if not isinstance(keys, dict) or not keys or not isinstance(roles, dict):
        raise TufVerificationError("root missing keys or roles mapping", reason_code="feed_untrusted")
    for kid, key_obj in keys.items():
        if not isinstance(kid, str) or not _HEX64_RE.fullmatch(kid):
            raise TufVerificationError("root keyid must be 64 lowercase hex chars", reason_code="feed_untrusted")
        if tuf_keyid(key_obj) != kid:
            raise TufVerificationError(f"root keyid mismatch for {kid[:12]}", reason_code="feed_untrusted")
    for role_name in TUF_ROLES:
        rspec = roles.get(role_name)
        if not isinstance(rspec, dict):
            raise TufVerificationError(f"root missing role {role_name!r}", reason_code="feed_untrusted")
        thr = rspec.get("threshold")
        kids = rspec.get("keyids")
        if not is_exact_int(thr) or thr < 1:
            raise TufVerificationError(f"root role {role_name!r} invalid threshold", reason_code="feed_untrusted")
        if not isinstance(kids, list) or len(kids) != len(set(kids)) or len(kids) < thr:
            raise TufVerificationError(f"root role {role_name!r} has insufficient unique keyids", reason_code="feed_untrusted")
        if any(not isinstance(k, str) or k not in keys for k in kids):
            raise TufVerificationError(f"root role {role_name!r} references unknown keyid", reason_code="feed_untrusted")
    return signed


def _effective_expiry_clock(
    now: datetime.datetime, high_water: datetime.datetime | None,
) -> datetime.datetime:
    """Detect backward clock rollback and enforce monotonic expiry evaluation."""
    now_utc = utc_now(now)
    if high_water is None:
        return now_utc
    hw_utc = utc_now(high_water)
    if (hw_utc - now_utc).total_seconds() > MAX_CLOCK_SKEW_SECONDS:
        raise TufVerificationError(
            "system clock moved backward behind last verified policy watermark",
            reason_code="clock_error",
        )
    return max(now_utc, hw_utc)


def _check_not_expired(
    signed: dict[str, Any], *, role_name: str, now: datetime.datetime, high_water: datetime.datetime | None,
) -> datetime.datetime:
    effective = _effective_expiry_clock(now, high_water)
    expires = parse_utc(signed["expires"], field=f"{role_name}.expires")
    if effective >= expires:
        raise TufVerificationError(
            f"{role_name} metadata expired at {format_utc(expires)}",
            reason_code="feed_expired",
        )
    return expires


def _role_key_material(root_signed: dict[str, Any], roles_subset: tuple[str, ...]) -> dict[str, Any]:
    keys = root_signed["keys"]
    roles = root_signed["roles"]
    return {
        r: {
            "threshold": roles[r]["threshold"],
            "keys": {kid: keys[kid] for kid in sorted(roles[r]["keyids"])},
        }
        for r in roles_subset
    }


def root_keys_changed(old_root_signed: dict[str, Any], new_root_signed: dict[str, Any]) -> bool:
    """True when timestamp or snapshot key material or thresholds changed across root rotation."""
    return _role_key_material(old_root_signed, ("timestamp", "snapshot")) != _role_key_material(
        new_root_signed, ("timestamp", "snapshot")
    )


def targets_keys_changed(old_root_signed: dict[str, Any], new_root_signed: dict[str, Any]) -> bool:
    """True when targets key material or threshold changed across root rotation."""
    return _role_key_material(old_root_signed, ("targets",)) != _role_key_material(new_root_signed, ("targets",))


def verify_root_chain(
    bootstrap_root: dict[str, Any],
    *,
    fetch_next_root: Callable[[int], bytes | None],
    now: datetime.datetime,
    high_water: datetime.datetime | None = None,
    max_rotations: int | None = MAX_ROOT_ROTATIONS,
    check_expiry: bool = True,
    on_root_verified: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Verify explicit bootstrap root and incremental ``N -> N+1`` rotations (TUF 1.0 §5.3).

    Returns ``(final_root_meta, full_verified_chain, ts_or_snap_keys_rotated)``.
    Intermediate roots need not be unexpired; when ``check_expiry`` is True the
    final root MUST be unexpired. Set ``max_rotations=None`` only when walking a
    bounded local cache; network refreshes keep ``MAX_ROOT_ROTATIONS`` per run.
    When ``on_root_verified`` is supplied, it is invoked synchronously after each
    verified ``N -> N+1`` step before fetching ``N+2`` or checking final expiry so
    verified key revocations survive a later step failure.
    """
    if max_rotations is not None and (not is_exact_int(max_rotations) or max_rotations < 0):
        raise TufVerificationError("max_rotations must be a non-negative integer or None", reason_code="feed_untrusted")
    cur_meta = bootstrap_root
    cur_signed = validate_root_structure(cur_meta)
    verify_role_signatures(
        cur_meta,
        role_name="root",
        keys=cur_signed["keys"],
        role_spec=cur_signed["roles"]["root"],
    )
    chain: list[dict[str, Any]] = [cur_meta]
    any_rotated = False
    steps = 0

    while max_rotations is None or steps < max_rotations:
        steps += 1
        next_ver = int(cur_signed["version"]) + 1
        raw_next = fetch_next_root(next_ver)
        if raw_next is None:
            break
        next_meta = parse_strict_json(raw_next)
        next_signed = validate_root_structure(next_meta)
        if int(next_signed["version"]) != next_ver:
            raise TufVerificationError(
                f"root rotation version mismatch: expected {next_ver}, got {next_signed['version']}",
                reason_code="replay_rejected" if int(next_signed["version"]) < next_ver else "feed_untrusted",
            )
        verify_role_signatures(
            next_meta,
            role_name="root",
            keys=cur_signed["keys"],
            role_spec=cur_signed["roles"]["root"],
        )
        verify_role_signatures(
            next_meta,
            role_name="root",
            keys=next_signed["keys"],
            role_spec=next_signed["roles"]["root"],
        )
        prev_meta, prev_signed = cur_meta, cur_signed
        if root_keys_changed(prev_signed, next_signed):
            any_rotated = True
        cur_meta = next_meta
        cur_signed = next_signed
        chain.append(cur_meta)
        if on_root_verified is not None:
            on_root_verified(prev_meta, cur_meta)

    if check_expiry:
        _check_not_expired(cur_signed, role_name="root", now=now, high_water=high_water)
    return cur_meta, chain, any_rotated


def _validate_meta_file_entry(entry: Any, *, name: str, require_hash: bool = False) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise TufVerificationError(f"missing meta entry for {name}", reason_code="lookup_malformed")
    ver = entry.get("version")
    if not is_exact_int(ver) or ver < 1:
        raise TufVerificationError(f"invalid version in meta[{name!r}]", reason_code="lookup_malformed")
    length = entry.get("length")
    if length is not None and (not is_exact_int(length) or length <= 0 or length > MAX_METADATA_BYTES):
        raise TufVerificationError(f"invalid length in meta[{name!r}]", reason_code="lookup_malformed")
    hashes = entry.get("hashes")
    if hashes is not None:
        if not isinstance(hashes, dict) or not isinstance(hashes.get("sha256"), str) or not _HEX64_RE.fullmatch(hashes["sha256"]):
            raise TufVerificationError(f"invalid sha256 hash in meta[{name!r}]", reason_code="lookup_malformed")
    elif require_hash:
        raise TufVerificationError(f"meta[{name!r}] missing required sha256 hash", reason_code="lookup_malformed")
    return entry


def _verify_bytes_against_meta(raw: bytes, entry: dict[str, Any], *, name: str) -> None:
    if entry.get("length") is not None and len(raw) != entry["length"]:
        raise TufVerificationError(f"{name} length mismatch", reason_code="feed_untrusted")
    hashes = entry.get("hashes")
    if isinstance(hashes, dict) and "sha256" in hashes:
        if not hmac.compare_digest(sha256_bytes(raw), hashes["sha256"]):
            raise TufVerificationError(f"{name} SHA-256 mismatch", reason_code="feed_untrusted")


_STATE_FLOOR_KEYS = (
    "root_version",
    "timestamp_version",
    "snapshot_version",
    "targets_version",
    "min_snapshot_version",
    "min_targets_version",
)


def parse_state_floor(state: dict[str, Any], key: str) -> int:
    """Read a non-negative integer version floor from persisted TUF state, failing closed on corruption."""
    val = state.get(key)
    if val is None:
        return 0
    if not is_exact_int(val) or val < 0:
        raise TufVerificationError(f"corrupt TUF watermark {key!r} in state.json", reason_code="feed_untrusted")
    return int(val)


def validate_tuf_state(state: dict[str, Any]) -> dict[str, Any]:
    """Validate a persisted state.json object, failing closed on missing schema, floors, or withdrawals."""
    if not is_exact_int(state.get("schema_version")) or state["schema_version"] != 1:
        raise TufVerificationError("unsupported or missing schema_version in state.json", reason_code="feed_untrusted")
    parse_state_high_water(state)
    if not isinstance(state.get("withdrawn_versions"), dict):
        raise TufVerificationError("missing or corrupt withdrawn_versions mapping in state.json", reason_code="feed_untrusted")
    for key in _STATE_FLOOR_KEYS:
        if state.get(key) is None:
            raise TufVerificationError(f"missing TUF watermark {key!r} in state.json", reason_code="feed_untrusted")
        parse_state_floor(state, key)
    return state


def verify_timestamp(
    raw_bytes: bytes,
    root_signed: dict[str, Any],
    *,
    cached_timestamp: dict[str, Any] | None,
    now: datetime.datetime,
    high_water: datetime.datetime | None = None,
    min_version: int = 0,
    min_snapshot_version: int = 0,
) -> dict[str, Any]:
    """Verify TUF 1.0 timestamp metadata with anti-replay monotonicity and expiry."""
    meta = parse_strict_json(raw_bytes)
    signed = verify_role_signatures(
        meta,
        role_name="timestamp",
        keys=root_signed["keys"],
        role_spec=root_signed["roles"]["timestamp"],
    )
    meta_map = signed.get("meta")
    if not isinstance(meta_map, dict):
        raise TufVerificationError("timestamp missing meta mapping", reason_code="lookup_malformed")
    snap_entry = _validate_meta_file_entry(meta_map.get("snapshot.json"), name="snapshot.json")

    ts_ver = int(signed["version"])
    snap_ver = int(snap_entry["version"])
    if ts_ver < min_version:
        raise TufVerificationError(
            f"timestamp rollback rejected against state watermark ({ts_ver} < {min_version})",
            reason_code="replay_rejected",
        )
    if snap_ver < min_snapshot_version:
        raise TufVerificationError(
            f"timestamp snapshot version rollback rejected against state watermark ({snap_ver} < {min_snapshot_version})",
            reason_code="replay_rejected",
        )
    if cached_timestamp is not None:
        old_signed = cached_timestamp["signed"]
        if ts_ver < int(old_signed["version"]):
            raise TufVerificationError(
                f"timestamp rollback rejected ({ts_ver} < {old_signed['version']})",
                reason_code="replay_rejected",
            )
        old_snap_ver = int(old_signed["meta"]["snapshot.json"]["version"])
        if snap_ver < old_snap_ver:
            raise TufVerificationError(
                f"timestamp snapshot version rollback rejected ({snap_ver} < {old_snap_ver})",
                reason_code="replay_rejected",
            )

    _check_not_expired(signed, role_name="timestamp", now=now, high_water=high_water)
    return meta


def verify_snapshot(
    raw_bytes: bytes,
    root_signed: dict[str, Any],
    timestamp_signed: dict[str, Any],
    *,
    cached_snapshot: dict[str, Any] | None,
    now: datetime.datetime,
    high_water: datetime.datetime | None = None,
    min_version: int = 0,
    min_targets_version: int = 0,
) -> dict[str, Any]:
    """Verify TUF 1.0 snapshot metadata against timestamp, monotonicity, and expiry."""
    snap_entry = _validate_meta_file_entry(timestamp_signed["meta"].get("snapshot.json"), name="snapshot.json")
    _verify_bytes_against_meta(raw_bytes, snap_entry, name="snapshot.json")
    meta = parse_strict_json(raw_bytes)
    signed = verify_role_signatures(
        meta,
        role_name="snapshot",
        keys=root_signed["keys"],
        role_spec=root_signed["roles"]["snapshot"],
    )
    snap_ver = int(signed["version"])
    if snap_ver != int(snap_entry["version"]):
        raise TufVerificationError(
            f"snapshot version mismatch ({snap_ver} != {snap_entry['version']})",
            reason_code="replay_rejected" if snap_ver < int(snap_entry["version"]) else "feed_untrusted",
        )
    meta_map = signed.get("meta")
    if not isinstance(meta_map, dict) or "targets.json" not in meta_map:
        raise TufVerificationError("snapshot missing targets.json entry", reason_code="lookup_malformed")
    tgt_entry = _validate_meta_file_entry(meta_map["targets.json"], name="targets.json")
    if snap_ver < min_version:
        raise TufVerificationError(
            f"snapshot rollback rejected against state watermark ({snap_ver} < {min_version})",
            reason_code="replay_rejected",
        )
    if int(tgt_entry["version"]) < min_targets_version:
        raise TufVerificationError(
            f"snapshot targets version rollback rejected against state watermark ({tgt_entry['version']} < {min_targets_version})",
            reason_code="replay_rejected",
        )

    if cached_snapshot is not None:
        old_signed = cached_snapshot["signed"]
        if snap_ver < int(old_signed["version"]):
            raise TufVerificationError(
                f"snapshot rollback rejected ({snap_ver} < {old_signed['version']})",
                reason_code="replay_rejected",
            )
        old_meta = old_signed.get("meta") or {}
        for fname, old_entry in old_meta.items():
            if fname not in meta_map:
                raise TufVerificationError(f"snapshot dropped tracked role {fname!r}", reason_code="replay_rejected")
            new_entry = _validate_meta_file_entry(meta_map[fname], name=fname)
            if int(new_entry["version"]) < int(old_entry["version"]):
                raise TufVerificationError(
                    f"snapshot target role {fname!r} rollback ({new_entry['version']} < {old_entry['version']})",
                    reason_code="replay_rejected",
                )

    _check_not_expired(signed, role_name="snapshot", now=now, high_water=high_water)
    return meta


def verify_targets(
    raw_bytes: bytes,
    root_signed: dict[str, Any],
    snapshot_signed: dict[str, Any],
    *,
    now: datetime.datetime,
    high_water: datetime.datetime | None = None,
    min_version: int = 0,
) -> dict[str, Any]:
    """Verify TUF 1.0 targets metadata against snapshot, expiry, and target hash shape."""
    tgt_entry = _validate_meta_file_entry(snapshot_signed["meta"].get("targets.json"), name="targets.json")
    _verify_bytes_against_meta(raw_bytes, tgt_entry, name="targets.json")
    meta = parse_strict_json(raw_bytes)
    signed = verify_role_signatures(
        meta,
        role_name="targets",
        keys=root_signed["keys"],
        role_spec=root_signed["roles"]["targets"],
    )
    tgt_ver = int(signed["version"])
    if tgt_ver != int(tgt_entry["version"]):
        raise TufVerificationError(
            f"targets version mismatch ({tgt_ver} != {tgt_entry['version']})",
            reason_code="replay_rejected" if tgt_ver < int(tgt_entry["version"]) else "feed_untrusted",
        )
    if tgt_ver < min_version:
        raise TufVerificationError(
            f"targets rollback rejected against state watermark ({tgt_ver} < {min_version})",
            reason_code="replay_rejected",
        )
    _check_not_expired(signed, role_name="targets", now=now, high_water=high_water)
    targets = signed.get("targets")
    if not isinstance(targets, dict):
        raise TufVerificationError("targets metadata missing targets mapping", reason_code="lookup_malformed")
    for rel_path, info in targets.items():
        if not isinstance(rel_path, str) or ".." in rel_path.split("/") or not _SAFE_TARGET_RE.fullmatch(rel_path):
            raise TufVerificationError(f"unsafe target path {rel_path!r}", reason_code="feed_untrusted")
        if not isinstance(info, dict):
            raise TufVerificationError(f"target {rel_path!r} entry must be an object", reason_code="lookup_malformed")
        length = info.get("length")
        hashes = info.get("hashes")
        if not is_exact_int(length) or length <= 0:
            raise TufVerificationError(f"target {rel_path!r} invalid length", reason_code="lookup_malformed")
        if not isinstance(hashes, dict) or not isinstance(hashes.get("sha256"), str) or not _HEX64_RE.fullmatch(hashes["sha256"]):
            raise TufVerificationError(f"target {rel_path!r} missing valid sha256", reason_code="lookup_malformed")
    return meta


def url_origin(url: str) -> str:
    """Return canonical ``scheme://host:port`` origin (with IPv6 brackets when needed)."""
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    host_fmt = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_fmt}:{port}"


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, expected_origin: str) -> None:
        super().__init__()
        self._expected_origin = expected_origin

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if url_origin(resolved) != self._expected_origin:
            raise TufVerificationError("refusing cross-origin redirect on release feed", reason_code="feed_untrusted")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def fetch_feed_bytes(
    url: str,
    *,
    expected_origin: str,
    auth_token: str | None = None,
    timeout: float = 10.0,
    max_bytes: int = MAX_METADATA_BYTES,
    allow_404: bool = False,
) -> bytes | None:
    """Fetch bounded bytes within one limit for the whole answer. The socket timeout counts per read,
    so a server that sends a byte now and then could hold the caller and its locks without an end."""
    limit = timeout + max(0, max_bytes - MAX_METADATA_BYTES) / MIN_DOWNLOAD_BYTES_PER_SECOND
    done: list[tuple[bytes | None, BaseException | None]] = []

    def work() -> None:
        try:
            done.append((_fetch_feed_bytes_unbounded(
                url, expected_origin=expected_origin, auth_token=auth_token, timeout=timeout,
                max_bytes=max_bytes, allow_404=allow_404, deadline=time.monotonic() + limit), None))
        except BaseException as exc:  # noqa: BLE001 — raised again in the caller
            done.append((None, exc))

    # shortcut: a server that drips its headers or the body of a redirect keeps this one thread until the process ends;
    # the update job is short.
    worker = threading.Thread(target=work, name="feed-fetch", daemon=True)
    worker.start()
    worker.join(limit)
    if not done:
        raise TufVerificationError(f"feed timeout: no complete answer in {limit:g} s", reason_code="lookup_timeout")
    data, exc = done[0]
    if exc is not None:
        raise exc
    return data


def _read_body(resp: Any, max_bytes: int, deadline: float) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := resp.read1(65536):  # read1 returns after each packet, so the reader sees the deadline
        if time.monotonic() > deadline:
            raise TufVerificationError("feed timeout: the answer took too long", reason_code="lookup_timeout")
        total += len(chunk)
        if total > max_bytes:
            raise TufVerificationError("feed response exceeded size limit", reason_code="lookup_malformed")
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_feed_bytes_unbounded(
    url: str, *, expected_origin: str, auth_token: str | None, timeout: float, max_bytes: int, allow_404: bool,
    deadline: float,
) -> bytes | None:
    """Fetch bounded bytes from one verified origin with cross-origin redirect blocking."""
    if url_origin(url) != expected_origin:
        raise TufVerificationError("request URL left verified feed origin", reason_code="feed_untrusted")
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _SameOriginRedirectHandler(expected_origin),
    )
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            if url_origin(resp.geturl()) != expected_origin:
                raise TufVerificationError("response URL left verified feed origin", reason_code="feed_untrusted")
            return _read_body(resp, max_bytes, deadline)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if allow_404 and code == 404:
            return None
        raise TufVerificationError(f"feed HTTP {code}", reason_code="lookup_http_error") from exc
    except TufVerificationError:
        raise
    except (TimeoutError, socket.timeout) as exc:
        raise TufVerificationError(f"feed timeout: {exc}", reason_code="lookup_timeout") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise TufVerificationError(f"feed timeout: {exc}", reason_code="lookup_timeout") from exc
        raise TufVerificationError(f"feed network error: {exc}", reason_code="lookup_network_error") from exc


def _entry_digests(entry: Any) -> set[str]:
    if not isinstance(entry, dict):
        return set()
    digests: set[str] = set()
    if isinstance(entry.get("sha256"), str) and entry["sha256"]:
        digests.add(entry["sha256"])
    raw_digests = entry.get("digests")
    if isinstance(raw_digests, list):
        digests.update(d for d in raw_digests if isinstance(d, str) and d)
    return digests


def merge_withdrawn_entry(existing: Any, incoming: Any) -> dict[str, Any]:
    prev = existing if isinstance(existing, dict) else {}
    cur = incoming if isinstance(incoming, dict) else {"reason": str(incoming)}
    digests = _entry_digests(prev) | _entry_digests(cur)
    merged: dict[str, Any] = {**prev, **cur}
    if digests:
        merged["digests"] = sorted(digests)
    elif not isinstance(merged.get("digests"), list):
        merged.pop("digests", None)
    return merged


def merge_targets_withdrawals(targets_meta: dict[str, Any], prior_state: dict[str, Any]) -> dict[str, Any]:
    withdrawn = parse_state_withdrawals(prior_state)
    custom = targets_meta["signed"].get("custom") or {}
    if isinstance(custom, dict) and "withdrawn_versions" in custom and custom["withdrawn_versions"] is not None:
        if not isinstance(custom["withdrawn_versions"], dict):
            raise TufVerificationError("targets custom.withdrawn_versions must be an object", reason_code="lookup_malformed")
        for ver, info in custom["withdrawn_versions"].items():
            withdrawn[str(ver)] = merge_withdrawn_entry(withdrawn.get(str(ver)), info)
    targets = targets_meta["signed"].get("targets")
    if not isinstance(targets, dict):
        return withdrawn
    for info in targets.values():
        tcustom = info.get("custom") if isinstance(info, dict) else None
        if isinstance(tcustom, dict) and str(tcustom.get("eligibility") or "").strip().lower() in ("withdrawn", "paused", "revoked"):
            hashes = info.get("hashes") if isinstance(info, dict) else None
            sha = hashes.get("sha256") if isinstance(hashes, dict) else None
            if not is_hex64(sha):
                raise TufVerificationError("withdrawn target missing valid sha256", reason_code="lookup_malformed")
            assert isinstance(sha, str)
            raw_ver = tcustom.get("version")
            key = raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else f"digest:{sha[:16]}"
            withdrawn[key] = merge_withdrawn_entry(
                withdrawn.get(key),
                {"reason": str(tcustom.get("withdrawn_reason") or "withdrawn by signed policy"), "sha256": sha},
            )
    return withdrawn


def state_covers_withdrawals(state: dict[str, Any], targets_meta: dict[str, Any]) -> bool:
    """True when every withdrawn version and digest in ``targets_meta`` is recorded in ``state``."""
    required = merge_targets_withdrawals(targets_meta, {})
    if not required:
        return True
    recorded = parse_state_withdrawals(state)
    return all(ver in recorded and _entry_digests(entry) <= _entry_digests(recorded[ver]) for ver, entry in required.items())


def _find_withdrawn_digest(maps: tuple[Any, ...], check_digests: list[str]) -> str | None:
    for map_obj in maps:
        if not isinstance(map_obj, dict):
            continue
        for ver_k, entry in map_obj.items():
            if any(hmac.compare_digest(cand, d) for cand in _entry_digests(entry) for d in check_digests):
                return str(ver_k)
    return None


def check_target_withdrawal(
    targets_signed: dict[str, Any],
    state: dict[str, Any],
    *,
    version: str,
    artifact_sha256: str | None,
    tcustom: dict[str, Any],
    expected_sha256: str | None = None,
) -> tuple[bool, str]:
    """Check whether a wheel or workspace target is withdrawn by status, version, or digest."""
    raw_elig = tcustom.get("eligibility")
    elig = raw_elig.strip().lower() if isinstance(raw_elig, str) else ""
    if elig in ("withdrawn", "paused", "revoked"):
        return True, str(tcustom.get("withdrawn_reason") or f"release {version} is {elig}")
    custom = targets_signed.get("custom") or {}
    withdrawn_map = custom.get("withdrawn_versions") if isinstance(custom, dict) else None
    cached_w = state.get("withdrawn_versions") or {}
    if version:
        for map_obj, default_msg in (
            (withdrawn_map, f"release {version} withdrawn"),
            (cached_w, f"release {version} previously withdrawn"),
        ):
            if isinstance(map_obj, dict) and version in map_obj:
                entry = map_obj[version]
                reason = entry.get("reason") if isinstance(entry, dict) else str(entry)
                return True, str(reason or default_msg)
    check_digests = [d for d in (artifact_sha256, expected_sha256) if isinstance(d, str) and d]
    hit_ver = _find_withdrawn_digest((withdrawn_map, cached_w), check_digests) if check_digests else None
    if hit_ver is not None:
        return True, f"artifact digest withdrawn under {hit_ver}"
    return False, ""
