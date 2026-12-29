"""TUF 1.0 release policy, private pilot enrollment, withdrawal, and rollback guards (RELEASE-11).

Separates release eligibility (fresh signed TUF 1.0 metadata: root -> timestamp ->
snapshot -> targets, pilot promotion gates, authenticated withdrawal, anti-replay,
and clock checks) from publisher attestation (``brain.security.attestation``).
"""
from __future__ import annotations

import datetime
import hmac
import json
import os
import re
import threading
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from ..atomic_temp import write_text_atomic
from ..lock import WriterLockBusy, writer_lock
from . import _tuf_core as _tuf
from ._recovery_files import clear_rotated_cache, finish_pending_root
from ._tuf_core import (
    TufVerificationError, canonical_json_bytes, check_target_withdrawal as _check_withdrawal,
    fetch_feed_bytes as _fetch_feed_bytes, format_utc, is_exact_int, is_hex64,
    merge_targets_withdrawals as _merge_targets_withdrawals, parse_state_floor,
    parse_state_high_water, parse_state_withdrawals, parse_strict_json, root_keys_changed,
    sha256_bytes, state_covers_withdrawals, targets_keys_changed, url_origin as _url_origin,
    validate_root_structure, validate_tuf_state, verify_role_signatures, verify_root_chain,
    verify_snapshot, verify_targets, verify_timestamp,
)

RELEASE_POLICY_LOCK_FILENAME = "release-policy.lock"
PILOT_ENROLLMENT_FILENAME = "pilot-enrollment.json"
TUF_CACHE_DIRNAME = "tuf-cache"
PILOT_DOWNLOADS_DIRNAME = "pilot-downloads"
POLICY_URL_ENV = "BRAIN_RELEASE_POLICY_URL"
PILOT_FEED_TOKEN_ENV = "BRAIN_PILOT_FEED_TOKEN"
POLICY_LOCK_TIMEOUT = 15.0
FEED_DEFAULT_TIMEOUT = 10.0
MAX_ARTIFACT_BYTES = 384 * 1024 * 1024

#: Live production TUF metadata hosting is not yet provisioned; live rollout stays
#: closed until production hosting is deployed and its root keys are embedded.
LIVE_METADATA_HOSTING_PROVISIONED = False

#: Explicit embedded bootstrap root placeholder (production rollout closed until
#: live metadata hosting is provisioned and real offline root keys are generated).
EMBEDDED_BOOTSTRAP_ROOT: dict[str, Any] | None = None

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_CHANNELS = frozenset({"pilot", "stable"})
REQUIRED_PILOT_SCENARIOS = frozenset({"clean_install", "previous_version_upgrade", "recovery"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_FORBIDDEN_IDENTITY_KEYS = frozenset({
    "host_id", "host_id_sha256", "machine_id", "device_id", "persistent_device_id",
    "hardware_uuid", "serial_number", "mac_address", "hostname", "username",
    "user_email", "email", "vault_path", "home_dir",
})
_POLICY_THREAD_LOCK = threading.Lock()


def _assert_host_private(path: Path, label: str) -> None:
    if path.is_symlink():
        raise TufVerificationError(f"refusing symlinked {label}", reason_code="feed_untrusted")
    from .._support.mount_rules import HostPathUnsafe, proven_off_all_mounts

    try:
        resolved = proven_off_all_mounts(path, what=label)
    except HostPathUnsafe as exc:
        raise TufVerificationError(f"refusing mounted path for {label}: {exc}", reason_code="feed_untrusted") from exc
    if resolved != path.resolve():
        raise TufVerificationError(f"refusing redirected path for {label}", reason_code="feed_untrusted")


def _validate_feed_url(url: str) -> tuple[str, str]:
    """Validate an HTTPS or loopback feed base URL; return ``(normalized_base, origin)``."""
    if not isinstance(url, str) or not url.strip():
        raise TufVerificationError("feed URL is missing", reason_code="policy_missing")
    raw = url.strip()
    try:
        parsed = urllib.parse.urlparse(raw)
        _ = parsed.port
    except ValueError as exc:
        raise TufVerificationError(f"malformed feed URL: {exc}", reason_code="feed_untrusted") from exc
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise TufVerificationError("feed URL must not embed credentials", reason_code="feed_untrusted")
    if parsed.query or parsed.fragment or "?" in raw or "#" in raw:
        raise TufVerificationError("feed URL must not contain query or fragment", reason_code="feed_untrusted")
    host = (parsed.hostname or "").lower()
    if not host:
        raise TufVerificationError("feed URL missing host", reason_code="feed_untrusted")
    if parsed.scheme == "https":
        pass
    elif parsed.scheme == "http" and host in _LOOPBACK_HOSTS:
        pass
    else:
        raise TufVerificationError(f"untrusted feed URL scheme/host: {parsed.scheme}://{host}", reason_code="feed_untrusted")
    return raw.rstrip("/"), _url_origin(raw)


def _read_auth_token(enrollment: dict[str, Any] | None) -> str | None:
    env_tok = os.environ.get(PILOT_FEED_TOKEN_ENV, "").strip()
    if env_tok:
        return env_tok
    if not enrollment:
        return None
    tok_path_raw = enrollment.get("auth_token_file")
    if not isinstance(tok_path_raw, str) or not tok_path_raw.strip():
        return None
    tok_path = Path(tok_path_raw.strip())
    if tok_path.is_symlink() or not tok_path.is_file():
        raise TufVerificationError("configured pilot auth token file is missing or invalid", reason_code="feed_untrusted")
    token = tok_path.read_text(encoding="utf-8").strip()
    if not token or any(ch in token for ch in ("\r", "\n")):
        raise TufVerificationError("configured pilot auth token is empty or malformed", reason_code="feed_untrusted")
    return token


# ---------------------------------------------------------------------------
# Local-only private pilot enrollment (zero identity upload)
# ---------------------------------------------------------------------------

def pilot_enrollment_path(brainiac_home: Path) -> Path:
    return brainiac_home / PILOT_ENROLLMENT_FILENAME


def enroll_pilot(
    brainiac_home: Path,
    *,
    feed_url: str,
    bootstrap_root: dict[str, Any],
    auth_token_file: Path | str | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Enroll this host locally in a private pilot feed without uploading any identity."""
    base_url, _ = _validate_feed_url(feed_url)
    root_signed = validate_root_structure(bootstrap_root)
    verify_role_signatures(
        bootstrap_root,
        role_name="root",
        keys=root_signed["keys"],
        role_spec=root_signed["roles"]["root"],
    )
    brainiac_home.mkdir(parents=True, exist_ok=True)
    path = pilot_enrollment_path(brainiac_home)
    _assert_host_private(path, "pilot enrollment")
    record: dict[str, Any] = {
        "schema_version": 1,
        "enrolled": True,
        "channel": "pilot",
        "feed_url": base_url,
        "bootstrap_root": bootstrap_root,
        "opt_in_local_only": True,
        "uploads_identity": False,
        "enrolled_at": format_utc(_tuf.utc_now(now)),
    }
    if auth_token_file is not None:
        record["auth_token_file"] = str(Path(auth_token_file))
    write_text_atomic(path, json.dumps(record, sort_keys=True, indent=2) + "\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return record


def unenroll_pilot(brainiac_home: Path) -> bool:
    """Remove local pilot enrollment cleanly (host-local only)."""
    path = pilot_enrollment_path(brainiac_home)
    if not path.exists() and not path.is_symlink():
        return False
    path.unlink(missing_ok=True)
    return True


def read_pilot_enrollment(brainiac_home: Path) -> dict[str, Any] | None:
    """Read and validate local pilot enrollment, or return ``None`` if not enrolled."""
    path = pilot_enrollment_path(brainiac_home)
    if not path.exists() and not path.is_symlink():
        return None
    _assert_host_private(path, "pilot enrollment")
    data = parse_strict_json(path.read_bytes())
    if data.get("schema_version") != 1 or data.get("enrolled") is not True:
        return None
    if any(k.lower() in _FORBIDDEN_IDENTITY_KEYS for k in data):
        raise TufVerificationError("pilot enrollment contains forbidden identity field", reason_code="feed_untrusted")
    if data.get("uploads_identity") is not False or data.get("opt_in_local_only") is not True:
        raise TufVerificationError("pilot enrollment violates local-only privacy contract", reason_code="feed_untrusted")
    _validate_feed_url(str(data.get("feed_url") or ""))
    if not isinstance(data.get("bootstrap_root"), dict):
        raise TufVerificationError("pilot enrollment missing explicit bootstrap_root", reason_code="feed_untrusted")
    return data


def policy_configured(brainiac_home: Path) -> bool:
    """True when local pilot enrollment or explicit policy URL env var is active."""
    if os.environ.get(POLICY_URL_ENV, "").strip():
        return True
    p = pilot_enrollment_path(brainiac_home)
    return p.exists() or p.is_symlink()


def policy_source_fingerprint(brainiac_home: Path | None) -> str:
    """Stable lookup-cache key component for active pilot/policy configuration."""
    if brainiac_home is None:
        return ""
    env_url = os.environ.get(POLICY_URL_ENV, "").strip()
    p = pilot_enrollment_path(brainiac_home)
    if p.exists() or p.is_symlink():
        try:
            enr = read_pilot_enrollment(brainiac_home)
            if enr:
                root_sha = sha256_bytes(canonical_json_bytes(enr["bootstrap_root"]))[:12]
                return f"pilot:{enr['feed_url']}:{root_sha}"
        except TufVerificationError:
            return "pilot:corrupt"
    if env_url:
        return f"policy:{sha256_bytes(env_url.encode('utf-8'))[:16]}"
    return ""


# ---------------------------------------------------------------------------
# Host-lock serialized TUF 1.0 cache & verification
# ---------------------------------------------------------------------------

def _feed_cache_dir(brainiac_home: Path, feed_url: str) -> Path:
    feed_id = sha256_bytes(feed_url.encode("utf-8"))[:16]
    return brainiac_home / TUF_CACHE_DIRNAME / feed_id


def _read_cached_json(path: Path) -> dict[str, Any] | None:
    if path.is_symlink():
        raise TufVerificationError(f"refusing symlinked cache file {path.name}", reason_code="feed_untrusted")
    if not path.is_file():
        return None
    return parse_strict_json(path.read_bytes())


def _write_cached_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n")


def _load_verified_cached_root_chain(
    cache_dir: Path,
    bootstrap_root: dict[str, Any],
    *,
    now: datetime.datetime,
    high_water: datetime.datetime | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Verify any cached root chain strictly starting from explicit ``bootstrap_root``."""
    chain_dir = cache_dir / "root-chain"
    if chain_dir.is_symlink() or (chain_dir.exists() and not chain_dir.is_dir()):
        raise TufVerificationError("refusing invalid root-chain directory", reason_code="feed_untrusted")

    def _read_cached_next(ver: int) -> bytes | None:
        p = chain_dir / f"{ver}.root.json"
        if p.is_symlink():
            raise TufVerificationError(f"refusing symlinked cached root {ver}", reason_code="feed_untrusted")
        return p.read_bytes() if p.is_file() else None

    # Walk the full persisted local chain from explicit bootstrap_root (bounded by
    # actual entries on disk rather than the per-refresh network download cap).
    cached_cap = sum(1 for _ in chain_dir.iterdir()) if chain_dir.is_dir() else 0
    cur_meta, chain, _ = verify_root_chain(
        bootstrap_root,
        fetch_next_root=_read_cached_next,
        now=now,
        high_water=high_water,
        max_rotations=cached_cap,
        check_expiry=False,
    )
    # Reject stray/rogue root.json if someone planted an unchained implicit root in cache_dir. An
    # earlier root of this verified chain is what a crash between the two writes leaves behind.
    rogue = cache_dir / "root.json"
    if rogue.exists() or rogue.is_symlink():
        rogue_meta = _read_cached_json(rogue)
        known = {canonical_json_bytes(m) for m in (bootstrap_root, *chain, cur_meta)}
        if rogue_meta is None or canonical_json_bytes(rogue_meta) not in known:
            raise TufVerificationError("cached root.json does not match explicit bootstrap chain", reason_code="feed_untrusted")
    return cur_meta, chain


def _save_tuf_state(
    cache_dir: Path,
    prior_state: dict[str, Any],
    now_utc: datetime.datetime,
    *,
    advance_high_water: bool = True,
    **updates: Any,
) -> dict[str, Any]:
    prev_hw = parse_state_high_water(prior_state)
    hw_dt = max(now_utc, prev_hw) if (advance_high_water and prev_hw is not None) else (now_utc if advance_high_water else prev_hw)
    state = {
        "schema_version": 1,
        "high_water_utc": format_utc(hw_dt) if hw_dt is not None else None,
        "last_verified_at": prior_state.get("last_verified_at") or (format_utc(now_utc) if advance_high_water else None),
        "root_version": parse_state_floor(prior_state, "root_version"),
        "timestamp_version": parse_state_floor(prior_state, "timestamp_version"),
        "snapshot_version": parse_state_floor(prior_state, "snapshot_version"),
        "targets_version": parse_state_floor(prior_state, "targets_version"),
        "min_snapshot_version": parse_state_floor(prior_state, "min_snapshot_version"),
        "min_targets_version": parse_state_floor(prior_state, "min_targets_version"),
        "withdrawn_versions": parse_state_withdrawals(prior_state),
        **updates,
    }
    _write_cached_json(cache_dir / "state.json", state)
    return state


def _same_origin_pilot_token(
    enrollment: dict[str, Any] | None, origin: str, auth_token: str | None,
) -> str | None:
    """Return explicit ``auth_token`` or the enrolled pilot token only for the enrolled feed origin."""
    if auth_token is not None:
        return auth_token
    if enrollment is None or _url_origin(str(enrollment["feed_url"])) != origin:
        return None
    return _read_auth_token(enrollment)


def _persist_verified_root(
    cache_dir: Path,
    *,
    root_chain: list[dict[str, Any]],
    keys_rotated: bool,
    prior_state: dict[str, Any],
    now_utc: datetime.datetime,
) -> dict[str, Any]:
    """Persist verified root chain immediately (TUF 1.0 §5.3.10) so revocations survive later errors."""
    new_ver = max(parse_state_floor(prior_state, "root_version"), int(root_chain[-1]["signed"]["version"]))
    updates: dict[str, Any] = {"root_version": new_ver}
    if keys_rotated:
        clear_rotated_cache(cache_dir)
        updates.update(
            timestamp_version=0, snapshot_version=0, targets_version=0,
            min_snapshot_version=0, min_targets_version=0,
        )
    # One atomic write holds the new version and the root itself: after a crash the next run puts the
    # files back from it. A root file newer than the state counts as tampering and would block the feed.
    # Do not advance high_water_utc before downstream expiry succeeds so an expired
    # root rotation under a forward-skewed clock cannot permanently poison the watermark.
    state = _save_tuf_state(cache_dir, prior_state, now_utc, advance_high_water=False, pending_root=root_chain[-1], **updates)
    chain_dir = cache_dir / "root-chain"
    chain_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for rmeta in root_chain:
        ver = int(rmeta["signed"]["version"])
        dest = chain_dir / f"{ver}.root.json"
        if dest.is_symlink():
            raise TufVerificationError(f"refusing symlinked cached root {ver}", reason_code="feed_untrusted")
        if not dest.is_file():
            _write_cached_json(dest, rmeta)
    _write_cached_json(cache_dir / "root.json", root_chain[-1])
    return _save_tuf_state(cache_dir, state, now_utc, advance_high_water=False)  # the files are there: without the copy of the root


def _refresh_verified_root(
    cache_dir: Path, *, bootstrap_root: dict[str, Any], base_url: str, origin: str,
    auth_token: str | None, now_utc: datetime.datetime, high_water: datetime.datetime | None,
    state: dict[str, Any], fetch_fn: Callable[..., bytes | None],
) -> tuple[dict[str, Any], dict[str, Any], bool, bool]:
    """Advance root N->N+1 and persist each verified step before fetching N+2 or checking expiry."""
    finish_pending_root(cache_dir, state.get("pending_root"), parse_state_floor(state, "root_version"), _write_cached_json)
    prior_root, cached_chain = _load_verified_cached_root_chain(
        cache_dir, bootstrap_root, now=now_utc, high_water=high_water,
    )
    min_root_ver, persisted_chain = parse_state_floor(state, "root_version"), list(cached_chain)
    any_keys_rotated = any_targets_rotated = False
    if state and int(prior_root["signed"]["version"]) > min_root_ver:
        raise TufVerificationError("state.json root_version is behind cached root chain", reason_code="feed_untrusted")

    def _fetch_next_root(ver: int) -> bytes | None:
        return fetch_fn(f"{base_url}/metadata/{ver}.root.json", expected_origin=origin, auth_token=auth_token, allow_404=True)

    def _persist_step(prev_meta: dict[str, Any], next_meta: dict[str, Any]) -> None:
        nonlocal state, any_keys_rotated, any_targets_rotated
        persisted_chain.append(next_meta)
        next_ver = int(next_meta["signed"]["version"])
        if next_ver > min_root_ver:
            step_rotated = root_keys_changed(prev_meta["signed"], next_meta["signed"])
            step_tgt_rotated = targets_keys_changed(prev_meta["signed"], next_meta["signed"])
            any_keys_rotated = any_keys_rotated or step_rotated
            any_targets_rotated = any_targets_rotated or step_tgt_rotated
            if step_tgt_rotated and not step_rotated:
                (cache_dir / "targets.json").unlink(missing_ok=True)
            state = _persist_verified_root(
                cache_dir, root_chain=persisted_chain, keys_rotated=step_rotated, prior_state=state, now_utc=now_utc,
            )
            return
        chain_dir = cache_dir / "root-chain"
        chain_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_cached_json(chain_dir / f"{next_ver}.root.json", next_meta)

    final_root, _, _ = verify_root_chain(
        prior_root, fetch_next_root=_fetch_next_root, now=now_utc, high_water=high_water, on_root_verified=_persist_step,
    )
    final_root_ver = int(final_root["signed"]["version"])
    if final_root_ver < min_root_ver:
        raise TufVerificationError(
            f"root rollback rejected against state watermark ({final_root_ver} < {min_root_ver})",
            reason_code="replay_rejected",
        )
    if not (cache_dir / "root.json").is_file() or parse_state_floor(state, "root_version") < final_root_ver:
        state = _persist_verified_root(
            cache_dir, root_chain=persisted_chain, keys_rotated=False, prior_state=state, now_utc=now_utc,
        )
    return final_root, state, any_keys_rotated, any_targets_rotated


def _load_tuf_state(cache_dir: Path) -> dict[str, Any]:
    """Load persisted state.json; an empty state is allowed only when cache_dir has zero entries."""
    state = _read_cached_json(cache_dir / "state.json")
    if state is None:
        if any(cache_dir.iterdir()):
            raise TufVerificationError("missing state.json while cached TUF metadata exists", reason_code="feed_untrusted")
        return {}
    return validate_tuf_state(state)


def _verify_cached_roles(
    cache_dir: Path, root_signed: dict[str, Any], state: dict[str, Any], *, keys_rotated: bool, targets_rotated: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    cached_ts = None if keys_rotated else _verify_cached_role(cache_dir, "timestamp.json", "timestamp", root_signed)
    cached_snap = None if keys_rotated else _verify_cached_role(cache_dir, "snapshot.json", "snapshot", root_signed)
    cached_tgt = None if (keys_rotated or targets_rotated) else _verify_cached_role(cache_dir, "targets.json", "targets", root_signed)
    for role, meta, key in (("timestamp", cached_ts, "timestamp_version"), ("snapshot", cached_snap, "snapshot_version"), ("targets", cached_tgt, "targets_version")):
        if meta is not None and int(meta["signed"]["version"]) > parse_state_floor(state, key):
            raise TufVerificationError(f"state.json {key} is behind cached {role}.json", reason_code="feed_untrusted")
    if cached_tgt is not None and not state_covers_withdrawals(state, cached_tgt):
        raise TufVerificationError("state.json is missing withdrawals from cached targets.json", reason_code="feed_untrusted")
    return cached_ts, cached_snap


def _metadata_url(base_url: str, filename: str, *, version: int | None, consistent: bool) -> str:
    return f"{base_url}/metadata/{version}.{filename}" if (consistent and version is not None) else f"{base_url}/metadata/{filename}"


def _verify_cached_role(cache_dir: Path, filename: str, role_name: str, root_signed: dict[str, Any]) -> dict[str, Any] | None:
    meta = _read_cached_json(cache_dir / filename)
    if meta is not None:
        verify_role_signatures(meta, role_name=role_name, keys=root_signed["keys"], role_spec=root_signed["roles"][role_name])
    return meta


def refresh_tuf_metadata(
    brainiac_home: Path,
    *,
    feed_url: str,
    bootstrap_root: dict[str, Any],
    auth_token: str | None = None,
    now: datetime.datetime | None = None,
    fetcher: Callable[..., bytes | None] | None = None,
) -> dict[str, Any]:
    """Run host-locked TUF 1.0 verification (root -> timestamp -> snapshot -> targets)."""
    base_url, origin = _validate_feed_url(feed_url)
    if not isinstance(bootstrap_root, dict):
        raise TufVerificationError("explicit bootstrap_root is required (never implicit cached root)", reason_code="feed_untrusted")
    now_utc = _tuf.utc_now(now)
    fetch_fn = fetcher or _fetch_feed_bytes
    brainiac_home.mkdir(parents=True, exist_ok=True)
    cache_dir = _feed_cache_dir(brainiac_home, base_url)
    _assert_host_private(cache_dir, "TUF metadata cache")

    try:
        with _POLICY_THREAD_LOCK, writer_lock(
            brainiac_home / RELEASE_POLICY_LOCK_FILENAME,
            verb="release-policy",
            timeout=POLICY_LOCK_TIMEOUT,
        ):
            cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            state = _load_tuf_state(cache_dir)
            high_water = parse_state_high_water(state)
            final_root, state, keys_rotated, targets_rotated = _refresh_verified_root(
                cache_dir, bootstrap_root=bootstrap_root, base_url=base_url, origin=origin,
                auth_token=auth_token, now_utc=now_utc, high_water=high_water, state=state, fetch_fn=fetch_fn,
            )

            cached_ts, cached_snap = _verify_cached_roles(
                cache_dir, final_root["signed"], state, keys_rotated=keys_rotated, targets_rotated=targets_rotated,
            )
            min_ts_ver = parse_state_floor(state, "timestamp_version")
            min_snap_ver = max(parse_state_floor(state, "snapshot_version"), parse_state_floor(state, "min_snapshot_version"))
            min_tgt_ver = max(parse_state_floor(state, "targets_version"), parse_state_floor(state, "min_targets_version"))

            raw_ts = fetch_fn(f"{base_url}/metadata/timestamp.json", expected_origin=origin, auth_token=auth_token, allow_404=False)
            if raw_ts is None:
                raise TufVerificationError("timestamp.json missing from feed", reason_code="policy_missing")
            ts_meta = verify_timestamp(
                raw_ts, final_root["signed"], cached_timestamp=cached_ts, now=now_utc, high_water=high_water,
                min_version=min_ts_ver, min_snapshot_version=min_snap_ver,
            )
            snap_ver = int(ts_meta["signed"]["meta"]["snapshot.json"]["version"])
            state = _save_tuf_state(
                cache_dir, state, now_utc,
                timestamp_version=max(min_ts_ver, int(ts_meta["signed"]["version"])),
                min_snapshot_version=max(min_snap_ver, snap_ver),
            )
            _write_cached_json(cache_dir / "timestamp.json", ts_meta)

            consistent = bool(final_root["signed"]["consistent_snapshot"])
            raw_snap = fetch_fn(
                _metadata_url(base_url, "snapshot.json", version=snap_ver, consistent=consistent),
                expected_origin=origin, auth_token=auth_token, allow_404=False,
            )
            if raw_snap is None:
                raise TufVerificationError("snapshot.json missing from feed", reason_code="policy_missing")
            snap_meta = verify_snapshot(
                raw_snap, final_root["signed"], ts_meta["signed"], cached_snapshot=cached_snap, now=now_utc,
                high_water=high_water, min_version=max(min_snap_ver, snap_ver), min_targets_version=min_tgt_ver,
            )
            tgt_ver = int(snap_meta["signed"]["meta"]["targets.json"]["version"])
            state = _save_tuf_state(
                cache_dir, state, now_utc,
                snapshot_version=max(min_snap_ver, int(snap_meta["signed"]["version"])),
                min_targets_version=max(min_tgt_ver, tgt_ver),
            )
            _write_cached_json(cache_dir / "snapshot.json", snap_meta)

            raw_tgt = fetch_fn(
                _metadata_url(base_url, "targets.json", version=tgt_ver, consistent=consistent),
                expected_origin=origin, auth_token=auth_token, allow_404=False,
            )
            if raw_tgt is None:
                raise TufVerificationError("targets.json missing from feed", reason_code="policy_missing")
            tgt_meta = verify_targets(
                raw_tgt, final_root["signed"], snap_meta["signed"], now=now_utc, high_water=high_water,
                min_version=max(min_tgt_ver, tgt_ver),
            )
            state = _save_tuf_state(
                cache_dir, state, now_utc,
                targets_version=max(min_tgt_ver, int(tgt_meta["signed"]["version"])),
                last_verified_at=format_utc(now_utc),
                withdrawn_versions=_merge_targets_withdrawals(tgt_meta, state),
            )
            _write_cached_json(cache_dir / "targets.json", tgt_meta)
            return {
                "root": final_root, "timestamp": ts_meta, "snapshot": snap_meta, "targets": tgt_meta,
                "state": state, "keys_rotated": keys_rotated, "feed_url": base_url, "origin": origin,
            }
    except WriterLockBusy as exc:
        raise TufVerificationError(
            f"release policy cache busy (pid={exc.holder.get('pid')})",
            reason_code="lookup_timeout",
        ) from exc


# ---------------------------------------------------------------------------
# Release eligibility, pilot promotion gate, and withdrawal evaluation
# ---------------------------------------------------------------------------

def evaluate_pilot_gate(pilot_gate: Any) -> tuple[bool, str]:
    """Fail closed unless all required independent pilot scenarios passed with zero errors/skips."""
    if not isinstance(pilot_gate, dict):
        return False, "stable promotion missing pilot_gate evidence"
    if pilot_gate.get("passed") is not True:
        return False, "pilot gate did not pass"
    failed = pilot_gate.get("failed_scenarios")
    if not isinstance(failed, list):
        return False, "pilot gate failed_scenarios must be a list"
    if failed:
        return False, f"pilot scenario failed: {', '.join(str(x) for x in failed[:3])}"
    for key in ("errors", "skipped"):
        if key not in pilot_gate:
            return False, f"pilot gate missing {key}"
        val = pilot_gate.get(key)
        if not is_exact_int(val) or val != 0:
            return False, f"pilot gate recorded {key}={val!r}"
    completed = pilot_gate.get("completed_scenarios")
    if not isinstance(completed, list) or not all(isinstance(x, str) and x.strip() for x in completed):
        return False, "pilot gate completed_scenarios must be a list of scenario names"
    missing = sorted(REQUIRED_PILOT_SCENARIOS - {x.strip() for x in completed})
    if missing:
        return False, f"pilot gate missing required scenarios: {', '.join(missing)}"
    return True, "pilot scenarios passed"


def _target_matches_channel(
    info: Any, *, channel: str, requested_version: str | None = None,
) -> bool:
    if not isinstance(info, dict):
        return False
    tcustom = info.get("custom")
    if not isinstance(tcustom, dict):
        return False
    if tcustom.get("artifact_kind") != "wheel" or tcustom.get("channel") != channel:
        return False
    ver = tcustom.get("version")
    if not isinstance(ver, str) or not ver.strip():
        return False
    return requested_version is None or ver.strip() == requested_version


def _validate_channel_pointer(
    targets: dict[str, Any], ch_entry: dict[str, Any], *, channel: str, active_target: Any,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(active_target, str) or active_target not in targets:
        raise TufVerificationError(f"channel {channel!r} active target missing", reason_code="feed_untrusted")
    info = targets[active_target]
    if not _target_matches_channel(info, channel=channel, requested_version=None):
        raise TufVerificationError(
            f"channel {channel!r} active target {active_target!r} does not match channel wheel contract",
            reason_code="feed_untrusted",
        )
    active_ver = ch_entry.get("active_version")
    if active_ver is not None and str(active_ver).strip() != str(info["custom"]["version"]).strip():
        raise TufVerificationError("channel active_version disagrees with target version", reason_code="feed_untrusted")
    return active_target, info


def _find_channel_wheel_target(
    targets_signed: dict[str, Any], *, channel: str, requested_version: str | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    targets = targets_signed.get("targets") or {}
    custom = targets_signed.get("custom") or {}
    channels = custom.get("channels") if isinstance(custom, dict) else None
    ch_entry = channels.get(channel) if isinstance(channels, dict) else None
    if isinstance(ch_entry, dict) and ch_entry.get("target") is not None:
        ptr_ver = ch_entry.get("active_version")
        if requested_version is None or (ptr_ver is not None and str(ptr_ver).strip() == requested_version):
            return _validate_channel_pointer(targets, ch_entry, channel=channel, active_target=ch_entry["target"])
    matches = [
        (rel_path, info) for rel_path, info in sorted(targets.items())
        if _target_matches_channel(info, channel=channel, requested_version=requested_version)
    ]
    if requested_version is not None and len(matches) > 1:
        raise TufVerificationError(f"ambiguous wheel targets for {channel} {requested_version}", reason_code="feed_untrusted")
    return matches[0] if matches else (None, None)


def _resolve_explicit_feed(
    feed_url: str, enrollment: dict[str, Any] | None, *,
    bootstrap_root: dict[str, Any] | None, channel: str | None, auth_token: str | None,
) -> tuple[str, dict[str, Any], str, str | None]:
    base_url, req_origin = _validate_feed_url(feed_url)
    same_pilot_origin = enrollment is not None and _url_origin(str(enrollment["feed_url"])) == req_origin
    eff_channel = channel or ("pilot" if same_pilot_origin else "stable")
    use_enrollment = same_pilot_origin and eff_channel == "pilot"
    eff_root = bootstrap_root if bootstrap_root is not None else (
        enrollment["bootstrap_root"] if use_enrollment and enrollment is not None else EMBEDDED_BOOTSTRAP_ROOT
    )
    eff_tok = _same_origin_pilot_token(enrollment, req_origin, auth_token) if use_enrollment else auth_token
    if eff_root is None:
        raise TufVerificationError("explicit bootstrap_root required; live rollout is closed", reason_code="policy_missing")
    return base_url, eff_root, eff_channel, eff_tok


def _resolve_active_feed_config(
    brainiac_home: Path, *, feed_url: str | None = None,
    bootstrap_root: dict[str, Any] | None = None, channel: str | None = None, auth_token: str | None = None,
) -> tuple[str, dict[str, Any], str, str | None]:
    if channel is not None and (not isinstance(channel, str) or channel not in _ALLOWED_CHANNELS):
        raise TufVerificationError(f"unsupported release channel {channel!r}", reason_code="feed_untrusted")
    enrollment = None if channel == "stable" else read_pilot_enrollment(brainiac_home)
    if feed_url is not None:
        return _resolve_explicit_feed(feed_url, enrollment, bootstrap_root=bootstrap_root, channel=channel, auth_token=auth_token)
    if enrollment is not None:
        enr_base, enr_origin = _validate_feed_url(str(enrollment["feed_url"]))
        return enr_base, enrollment["bootstrap_root"], "pilot", _same_origin_pilot_token(enrollment, enr_origin, auth_token)
    if channel == "pilot":
        raise TufVerificationError("host is not enrolled in a private pilot feed", reason_code="policy_missing")
    env_url = os.environ.get(POLICY_URL_ENV, "").strip()
    if env_url:
        eff_root = bootstrap_root if bootstrap_root is not None else EMBEDDED_BOOTSTRAP_ROOT
        if eff_root is None:
            raise TufVerificationError("BRAIN_RELEASE_POLICY_URL set without an explicit bootstrap_root (live hosting not provisioned)", reason_code="policy_missing")
        return env_url, eff_root, "stable", auth_token
    raise TufVerificationError("no release policy or pilot enrollment configured", reason_code="policy_missing")


def _ineligible(reason_code: str, detail: str, *, channel: str = "stable", version: str | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "eligible": False,
        "channel": channel,
        "version": version,
        "reason_code": reason_code,
        "detail": detail,
        "artifact": None,
        "workspace_target": None,
        "metadata_versions": None,
        "keys_rotated": False,
        "offline_repair_allowed": True,
    }


def _resolve_workspace_spec(
    targets_signed: dict[str, Any], state: dict[str, Any], tcustom: dict[str, Any],
    *, version: str, channel: str, bundle: dict[str, Any],
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    ws_ref = tcustom.get("workspace_target")
    if ws_ref is None:
        return None, None
    ws_info = (targets_signed.get("targets") or {}).get(ws_ref) if isinstance(ws_ref, str) else None
    ws_c = ws_info.get("custom") if isinstance(ws_info, dict) else None
    ws_ver = ws_c.get("version") if isinstance(ws_c, dict) else None
    if (
        not isinstance(ws_ref, str) or not isinstance(ws_info, dict) or not isinstance(ws_c, dict)
        or ws_c.get("artifact_kind") != "workspace_archive"
        or not isinstance(ws_ver, str) or ws_ver.strip() != version
        or ws_c.get("channel") not in (None, channel)
    ):
        return None, ("feed_untrusted", f"workspace target {ws_ref!r} does not match {channel} {version}")
    ws_sha = ws_info["hashes"]["sha256"]
    w_hit, w_reason = _check_withdrawal(targets_signed, state, version=version, artifact_sha256=ws_sha, tcustom=ws_c)
    if w_hit:
        return None, ("release_withdrawn", w_reason)
    if "eligibility" in ws_c:
        raw_elig = ws_c["eligibility"]
        if not isinstance(raw_elig, str) or raw_elig.strip().lower() != "eligible":
            return None, ("feed_untrusted", f"workspace target {ws_ref!r} eligibility must be 'eligible', got {raw_elig!r}")
    return {
        "target": ws_ref, "sha256": ws_sha, "size": int(ws_info["length"]),
        "url": f"{bundle['feed_url']}/targets/{ws_ref}", "origin": bundle["origin"],
    }, None


def _check_target_eligibility(
    targets_signed: dict[str, Any], state: dict[str, Any], *,
    version: str, wheel_sha: str, tcustom: dict[str, Any], channel: str, expected_sha256: str | None,
) -> tuple[str, str] | None:
    w_hit, w_reason = _check_withdrawal(targets_signed, state, version=version, artifact_sha256=wheel_sha, tcustom=tcustom, expected_sha256=expected_sha256)
    if w_hit:
        return "release_withdrawn", w_reason
    if expected_sha256 is not None and not hmac.compare_digest(wheel_sha, expected_sha256):
        return "feed_untrusted", f"release {version} artifact digest changed (replacement artifact rejected)"
    raw_elig = tcustom.get("eligibility")
    if not isinstance(raw_elig, str) or raw_elig.strip().lower() != "eligible":
        return "feed_untrusted", f"release {version} eligibility must be 'eligible', got {raw_elig!r}"
    if channel == "stable":
        gate_ok, gate_detail = evaluate_pilot_gate(tcustom.get("pilot_gate"))
        if not gate_ok:
            return "pilot_check_failed", gate_detail
    return None


def evaluate_release_eligibility(
    brainiac_home: Path,
    *,
    requested_version: str | None = None,
    expected_sha256: str | None = None,
    feed_url: str | None = None,
    bootstrap_root: dict[str, Any] | None = None,
    channel: str | None = None,
    auth_token: str | None = None,
    now: datetime.datetime | None = None,
    fetcher: Callable[..., bytes | None] | None = None,
) -> dict[str, Any]:
    """Verify fresh signed TUF 1.0 release eligibility for this host.

    Fail closed on stale, missing, replayed, clock-skewed, invalid, withdrawn,
    digest-mismatched, or failed-pilot policy while preserving working installs
    and offline repairs.
    """
    eff_channel = channel if isinstance(channel, str) and channel in _ALLOWED_CHANNELS else "stable"
    if expected_sha256 is not None and not is_hex64(expected_sha256):
        return _ineligible("feed_untrusted", "expected_sha256 must be 64 lowercase hex chars", channel=eff_channel, version=requested_version)
    try:
        eff_url, eff_root, eff_channel, eff_tok = _resolve_active_feed_config(
            brainiac_home,
            feed_url=feed_url,
            bootstrap_root=bootstrap_root,
            channel=channel,
            auth_token=auth_token,
        )
        bundle = refresh_tuf_metadata(
            brainiac_home,
            feed_url=eff_url,
            bootstrap_root=eff_root,
            auth_token=eff_tok,
            now=now,
            fetcher=fetcher,
        )
    except TufVerificationError as exc:
        return _ineligible(exc.reason_code, str(exc), channel=eff_channel, version=requested_version)
    except OSError as exc:
        return _ineligible("feed_untrusted", f"policy storage error: {exc}", channel=eff_channel, version=requested_version)

    targets_signed = bundle["targets"]["signed"]
    meta_versions = {
        "root": int(bundle["root"]["signed"]["version"]),
        "timestamp": int(bundle["timestamp"]["signed"]["version"]),
        "snapshot": int(bundle["snapshot"]["signed"]["version"]),
        "targets": int(targets_signed["version"]),
    }
    try:
        rel_path, target_info = _find_channel_wheel_target(
            targets_signed, channel=eff_channel, requested_version=requested_version,
        )
    except TufVerificationError as exc:
        return {
            **_ineligible(exc.reason_code, str(exc), channel=eff_channel, version=requested_version),
            "metadata_versions": meta_versions,
            "keys_rotated": bundle["keys_rotated"],
        }
    if rel_path is None or target_info is None:
        if requested_version or expected_sha256:
            w_hit, w_reason = _check_withdrawal(
                targets_signed, bundle["state"], version=requested_version or "", artifact_sha256=None, tcustom={}, expected_sha256=expected_sha256,
            )
            if w_hit:
                return {**_ineligible("release_withdrawn", w_reason, channel=eff_channel, version=requested_version), "metadata_versions": meta_versions}
        return {
            **_ineligible("policy_missing", f"no eligible {eff_channel} target for {requested_version or 'latest'}", channel=eff_channel, version=requested_version),
            "metadata_versions": meta_versions,
        }

    tcustom = target_info.get("custom") or {}
    version = str(tcustom.get("version") or "").strip()
    wheel_sha = target_info["hashes"]["sha256"]
    deny = _check_target_eligibility(
        targets_signed, bundle["state"], version=version, wheel_sha=wheel_sha,
        tcustom=tcustom, channel=eff_channel, expected_sha256=expected_sha256,
    )
    if deny is not None:
        return {**_ineligible(deny[0], deny[1], channel=eff_channel, version=version), "metadata_versions": meta_versions, "keys_rotated": bundle["keys_rotated"]}
    ws_spec, ws_deny = _resolve_workspace_spec(
        targets_signed, bundle["state"], tcustom, version=version, channel=eff_channel, bundle=bundle,
    )
    if ws_deny is not None:
        return {**_ineligible(ws_deny[0], ws_deny[1], channel=eff_channel, version=version), "metadata_versions": meta_versions, "keys_rotated": bundle["keys_rotated"]}

    return {
        "ok": True,
        "eligible": True,
        "channel": eff_channel,
        "version": version,
        "reason_code": "ok_eligible",
        "detail": f"verified {eff_channel} candidate {version}",
        "artifact": {
            "filename": Path(rel_path).name,
            "target": rel_path,
            "url": f"{bundle['feed_url']}/targets/{rel_path}",
            "sha256": wheel_sha,
            "length": int(target_info["length"]),
            "origin": bundle["origin"],
        },
        "workspace_target": ws_spec,
        "metadata_versions": meta_versions,
        "keys_rotated": bundle["keys_rotated"],
        "tuf_verified": True,
        "feed_url": bundle["feed_url"],
        "offline_repair_allowed": True,
    }


def fetch_registry_or_pilot_candidate(
    brainiac_home: Path | None,
    *,
    dist_name: str = "brainiac-cli",
    timeout: float = FEED_DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Pilot/policy-aware registry lookup wired from ``brain.doctor.staging``."""
    if brainiac_home is not None and policy_configured(brainiac_home):
        verdict = evaluate_release_eligibility(brainiac_home)
        if not verdict["eligible"]:
            return {
                "ok": False,
                "version": None,
                "reason_code": verdict["reason_code"],
                "detail": verdict["detail"],
                "source": "pilot-feed" if verdict["channel"] == "pilot" else "pypi",
                "policy_verdict": verdict,
            }
        return {
            "ok": True,
            "version": verdict["version"],
            "reason_code": "ok",
            "detail": verdict["detail"],
            "source": "pilot-feed" if verdict["channel"] == "pilot" else "pypi",
            "policy_verdict": verdict,
        }
    from ..doctor.staging import fetch_pypi_latest_version_detailed

    return fetch_pypi_latest_version_detailed(dist_name=dist_name, timeout=timeout)


# ---------------------------------------------------------------------------
# Authenticated private wheel & workspace archive acquisition
# ---------------------------------------------------------------------------

def acquire_policy_wheel(
    brainiac_home: Path,
    policy_verdict: dict[str, Any],
    *,
    auth_token: str | None = None,
    fetcher: Callable[..., bytes | None] | None = None,
) -> dict[str, str]:
    """Download and SHA-256-verify a private pilot wheel; return an ATTESTED_ARTIFACT_KEYS dict."""
    art = policy_verdict.get("artifact")
    if not isinstance(art, dict) or not policy_verdict.get("tuf_verified"):
        raise TufVerificationError("missing verified policy wheel target", reason_code="feed_untrusted")
    fname = str(art.get("filename") or "").strip()
    expected_sha = str(art.get("sha256") or "").strip()
    expected_len = art.get("length")
    url = str(art.get("url") or "").strip()
    origin = str(art.get("origin") or "")
    if not fname.endswith(".whl") or Path(fname).name != fname or not _HEX64_RE.fullmatch(expected_sha):
        raise TufVerificationError("malformed wheel target descriptor", reason_code="feed_untrusted")
    if not is_exact_int(expected_len) or expected_len <= 0 or expected_len > MAX_ARTIFACT_BYTES:
        raise TufVerificationError("invalid wheel target length", reason_code="feed_untrusted")

    dl_root = brainiac_home / PILOT_DOWNLOADS_DIRNAME / expected_sha[:16]
    _assert_host_private(dl_root, "pilot wheel cache")
    dl_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = dl_root / fname
    if target.is_file() and not target.is_symlink():
        cached_bytes = target.read_bytes()
        if len(cached_bytes) == expected_len and hmac.compare_digest(sha256_bytes(cached_bytes), expected_sha):
            return {"filename": fname, "url": target.as_uri(), "sha256": expected_sha, "local_path": str(target)}

    url, parsed_origin = _validate_feed_url(url)
    if not origin or parsed_origin != origin:
        raise TufVerificationError("wheel target URL left declared feed origin", reason_code="feed_untrusted")
    enrollment = read_pilot_enrollment(brainiac_home) if policy_verdict.get("channel") == "pilot" else None
    tok = _same_origin_pilot_token(enrollment, origin, auth_token)
    fetch_fn = fetcher or _fetch_feed_bytes
    raw = fetch_fn(url, expected_origin=origin, auth_token=tok, max_bytes=expected_len, allow_404=False)
    if raw is None or len(raw) != expected_len:
        raise TufVerificationError("downloaded wheel length mismatch", reason_code="feed_untrusted")
    if not hmac.compare_digest(sha256_bytes(raw), expected_sha):
        raise TufVerificationError("downloaded wheel SHA-256 mismatch", reason_code="feed_untrusted")
    with tempfile.TemporaryDirectory(prefix=".whl-", dir=dl_root) as tmp:
        part = Path(tmp) / fname
        part.write_bytes(raw)
        os.replace(part, target)
    return {"filename": fname, "url": target.as_uri(), "sha256": expected_sha, "local_path": str(target)}


def resolve_workspace_archive(
    brainiac_home: Path,
    manifest: dict[str, Any],
    *,
    now: datetime.datetime | None = None,
    fetcher: Callable[..., bytes | None] | None = None,
) -> dict[str, Any] | None:
    """Resolve an authenticated private pilot workspace archive URL bound to ``manifest``.

    Returns ``None`` when the host is not enrolled in a private pilot feed.
    Fails closed (raises ValueError) if enrolled and the TUF target disagrees
    with ``manifest['sha256']`` or ``manifest['size']``.
    """
    if not policy_configured(brainiac_home):
        return None
    enrollment = read_pilot_enrollment(brainiac_home)
    if enrollment is None:
        return None
    raw_ver = manifest.get("version") if isinstance(manifest, dict) else None
    version = raw_ver.strip() if isinstance(raw_ver, str) else ""
    manifest_sha = manifest.get("sha256") if isinstance(manifest, dict) else None
    manifest_size = manifest.get("size") if isinstance(manifest, dict) else None
    if not version or not is_hex64(manifest_sha) or not is_exact_int(manifest_size) or manifest_size <= 0:
        raise ValueError("Workspace archive manifest missing valid version, sha256, or size")
    verdict = evaluate_release_eligibility(
        brainiac_home, requested_version=version, channel="pilot", now=now, fetcher=fetcher,
    )
    if not verdict["eligible"]:
        raise ValueError(f"Workspace archive refused by release policy ({verdict['reason_code']}): {verdict['detail']}")
    ws = verdict.get("workspace_target")
    if not isinstance(ws, dict):
        raise ValueError(f"Private pilot policy lists no workspace archive for {version}")
    assert isinstance(manifest_sha, str)
    if not hmac.compare_digest(str(ws["sha256"]), manifest_sha) or ws["size"] != manifest_size:
        raise ValueError("Private pilot workspace archive digest/size disagrees with signed wheel manifest")
    tok = _same_origin_pilot_token(enrollment, str(ws["origin"]), None)
    headers = {"Authorization": f"Bearer {tok}"} if tok else {}
    return {
        "url": ws["url"],
        "origin": ws["origin"],
        "headers": headers,
        "sha256": ws["sha256"],
        "size": ws["size"],
    }


# Compatible snapshot & irreversible migration helpers live in ``_rollback_compat.py``
# and are re-exported here so policy and rollback callers share one surface.
from ._rollback_compat import (  # noqa: E402,F401
    MIGRATION_BARRIER_FILENAME as MIGRATION_BARRIER_FILENAME,
    check_rollback_compatibility as check_rollback_compatibility,
    read_migration_barrier as read_migration_barrier,
    record_irreversible_migration as record_irreversible_migration,
    snapshot_compatibility_fields as snapshot_compatibility_fields,
)


def _register_host_resolvers() -> None:
    from .._support import workspace_release
    from ..doctor import staging

    workspace_release.register_private_archive_resolver(resolve_workspace_archive)
    staging.register_release_candidate_resolver(fetch_registry_or_pilot_candidate)


_register_host_resolvers()
