#!/usr/bin/env python3
"""Pilot isolation, outcome receipt validation, and signed promotion gating (RELEASE-10).

A clean pilot produces an eligible candidate for explicit release approval and never
authorizes an upload by itself. Both publication workflows (pypi-publish.yml and
npm-publish.yml) call this module to enforce strict stable tags and authenticated
pilot approval bound to exact candidate export, wheel, sdist, workspace-release,
and npm artifact digests.
"""
from __future__ import annotations

import argparse
import datetime
import re
import sys
import tarfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.release_artifacts import (  # noqa: E402
    NPM_PACKAGE_REL,
    PILOT_APPROVAL_REL,
    WITHDRAWAL_DECISION_REL,
    WORKSPACE_RELEASE_REL,
    canonicalize_tar_gz,
    canonicalize_wheel,
    collect_candidate_artifacts,
    compute_archive_content_sha256,
    compute_export_sha256,
    compute_npm_package_sha256,
    read_npm_package_version,
    read_pyproject_version,
    read_workspace_release_digests,
)
from tools.release_withdrawal import (  # noqa: E402
    AUTHORITY_PILOT_APPROVAL,
    AuthoritySeparationError,
    PromotionError,
    RELEASE_WITHDRAWAL_DECISION_ENV,
    SHA256_RE,
    assert_distinct_authorities,
    canonical_json_bytes,
    load_public_key_hex,
    parse_json_env_or_path,
    parse_strict_json,
    public_key_hex,
    resolve_env_or_arg,
    sha256_bytes,
    sha256_file,
    sign_ed25519,
    validate_iso_utc,
    validate_stable_tag,
    validate_stable_version,
    verify_ed25519,
    verify_withdrawal_record,
    withdrawal_record_matches_candidate,
)

PILOT_RECEIPT_SCHEMA = "release-pilot-receipt/1"
PILOT_APPROVAL_SCHEMA = "release-pilot-approval/1"
PILOT_APPROVAL_PUBKEY_ENV = "BRAINIAC_PILOT_APPROVAL_PUBLIC_KEY"
RELEASE_WITHDRAWAL_PUBKEY_ENV = "BRAINIAC_RELEASE_WITHDRAWAL_PUBLIC_KEY"

SUPPORTED_PLATFORMS = ("macos", "linux", "windows")
REQUIRED_SCENARIOS = ("clean_install", "previous_version_upgrade", "recovery")
REQUIRED_ARTIFACT_DIGESTS = (
    "export_sha256",
    "wheel_sha256",
    "sdist_sha256",
    "workspace_release_sha256",
    "workspace_archive_sha256",
    "npm_package_sha256",
)

FORBIDDEN_PRIVACY_KEYS = frozenset({
    "host_id", "host_id_sha256", "machine_id", "device_id", "persistent_device_id",
    "hardware_uuid", "serial_number", "mac_address", "hostname", "username",
    "user_email", "email", "vault_path", "note_content", "user_content", "body",
    "snippet", "query", "home_dir", "raw_note",
})
_PRIVATE_PATH_RE = re.compile(r"(?:/Users/|/home/|(?i:[A-Za-z]:[\\/]+Users[\\/]))")
_PARTICIPANT_TOKEN_RE = re.compile(r"^[0-9a-f]{16,64}$")


def _version_tuple(version: str) -> tuple[int, int, int]:
    validate_stable_version(version)
    a, b, c = version.split(".")
    return (int(a), int(b), int(c))


def _scan_privacy_faults(obj: Any, prefix: str = "") -> list[str]:
    faults: list[str] = []
    if isinstance(obj, str):
        if _PRIVATE_PATH_RE.search(obj):
            faults.append(f"{prefix or 'value'} leaks a raw user home path")
        return faults
    if isinstance(obj, dict):
        for k, v in obj.items():
            loc = f"{prefix}.{k}" if prefix else str(k)
            if str(k).strip().lower() in FORBIDDEN_PRIVACY_KEYS:
                faults.append(f"forbidden privacy or persistent-identity field {loc!r}")
            faults.extend(_scan_privacy_faults(v, loc))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            faults.extend(_scan_privacy_faults(item, f"{prefix}[{idx}]"))
    return faults


def _require_expected_artifacts(expected_artifacts: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in REQUIRED_ARTIFACT_DIGESTS:
        val = expected_artifacts.get(key)
        if not isinstance(val, str) or not SHA256_RE.fullmatch(val):
            raise PromotionError(f"candidate missing valid {key} digest")
        out[key] = val
    return out


def create_pilot_receipt(
    *,
    version: str,
    platform: str,
    scenario: str,
    participant_token: str,
    artifacts: dict[str, Any],
    signer: Any,
    from_version: str = "",
    install_or_upgrade_passed: bool = True,
    known_read_passed: bool = True,
    unexpected_interruptions: int = 0,
    restore_verified: bool | None = None,
    skipped_checks: int = 0,
    errors: int = 0,
    rehearsal: bool = False,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Create a signed, privacy-safe pilot outcome receipt from a consenting machine."""
    validate_stable_version(version)
    if platform not in SUPPORTED_PLATFORMS:
        raise PromotionError(f"unsupported pilot platform: {platform!r}")
    if scenario not in REQUIRED_SCENARIOS:
        raise PromotionError(f"unsupported pilot scenario: {scenario!r}")
    if not isinstance(participant_token, str) or not _PARTICIPANT_TOKEN_RE.fullmatch(participant_token):
        raise PromotionError("participant_token must be an ephemeral 16-64 hex token")
    digests = _require_expected_artifacts(artifacts)
    ts = recorded_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    validate_iso_utc(ts, "recorded_at")
    payload: dict[str, Any] = {
        "schema": PILOT_RECEIPT_SCHEMA,
        "version": version,
        "rehearsal": bool(rehearsal),
        "platform": platform,
        "scenario": scenario,
        "from_version": from_version,
        "participant_token": participant_token,
        "consent": {
            "explicit": True,
            "scope": "pilot_receipt_only",
            "transmits_user_content": False,
            "transmits_persistent_device_id": False,
        },
        "artifacts": digests,
        "outcomes": {
            "install_or_upgrade_passed": install_or_upgrade_passed,
            "known_read_passed": known_read_passed,
            "unexpected_interruptions": unexpected_interruptions,
            "restore_verified": restore_verified,
            "skipped_checks": skipped_checks,
            "errors": errors,
        },
        "recorded_at": ts,
        "pilot_public_key": public_key_hex(signer),
    }
    signature = sign_ed25519(signer, canonical_json_bytes(payload))
    return {**payload, "signature": signature}


def _check_receipt_consent_and_version(
    receipt: dict[str, Any], expected_version: str, allow_rehearsal: bool,
) -> list[str]:
    faults: list[str] = []
    if receipt.get("schema") != PILOT_RECEIPT_SCHEMA:
        faults.append(f"unexpected receipt schema {receipt.get('schema')!r}")
    if receipt.get("version") != expected_version:
        faults.append(f"receipt version {receipt.get('version')!r} != {expected_version!r}")
    if type(receipt.get("rehearsal")) is not bool:
        faults.append("receipt rehearsal field must be boolean")
    elif receipt["rehearsal"] and not allow_rehearsal:
        faults.append("disposable rehearsal receipt refused for release promotion")
    consent = receipt.get("consent")
    expected_consent = {
        "explicit": True,
        "scope": "pilot_receipt_only",
        "transmits_user_content": False,
        "transmits_persistent_device_id": False,
    }
    if consent != expected_consent:
        faults.append("receipt consent metadata missing or violates zero-content/zero-device-id policy")
    return faults


def _check_receipt_from_version(receipt: dict[str, Any], scenario: Any, expected_version: str) -> list[str]:
    from_ver = receipt.get("from_version")
    if scenario == "clean_install":
        return [] if from_ver == "" else ["clean_install receipt must declare empty from_version"]
    if scenario in ("previous_version_upgrade", "recovery"):
        if not isinstance(from_ver, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", from_ver):
            return [f"{scenario} receipt must declare stable from_version"]
        if _version_tuple(from_ver) >= _version_tuple(expected_version):
            return [f"{scenario} from_version {from_ver!r} must be older than {expected_version!r}"]
    return []


def _check_receipt_outcomes(receipt: dict[str, Any], scenario: Any, expected_version: str) -> list[str]:
    faults = _check_receipt_from_version(receipt, scenario, expected_version)
    outcomes = receipt.get("outcomes")
    if not isinstance(outcomes, dict):
        return [*faults, "receipt outcomes missing"]
    for flag in ("install_or_upgrade_passed", "known_read_passed"):
        if outcomes.get(flag) is not True:
            faults.append(f"{flag} must be true")
    for zero_key in ("unexpected_interruptions", "skipped_checks", "errors"):
        if type(outcomes.get(zero_key)) is not int or outcomes[zero_key] != 0:
            faults.append(f"{zero_key} must be 0")
    restored = outcomes.get("restore_verified")
    if scenario == "recovery":
        if restored is not True:
            faults.append("recovery receipt requires explicit restore_verified=true")
    elif restored is not None and restored is not True:
        faults.append("restore_verified must be true or null")
    return faults


def _normalize_participant_roster(consented_pilot_keys: Any) -> dict[str, str]:
    """Require an explicit non-empty participant_token -> Ed25519 pubkey roster with unique keys."""
    if not isinstance(consented_pilot_keys, dict) or not consented_pilot_keys:
        raise PromotionError(
            "consented_pilot_keys must be a non-empty participant roster mapping participant_token to Ed25519 public key"
        )
    roster: dict[str, str] = {}
    seen_pubkeys: set[str] = set()
    for token, raw_key in consented_pilot_keys.items():
        if not isinstance(token, str) or not _PARTICIPANT_TOKEN_RE.fullmatch(token):
            raise PromotionError(f"invalid participant_token in consented roster: {token!r}")
        pub = load_public_key_hex(raw_key)
        if pub in seen_pubkeys:
            raise PromotionError("consented participant roster must assign distinct public keys per participant")
        seen_pubkeys.add(pub)
        roster[token] = pub
    return roster


def _check_receipt_signature_and_artifacts(
    receipt: dict[str, Any],
    expected_digests: dict[str, str],
    roster: dict[str, str],
) -> list[str]:
    faults: list[str] = []
    arts = receipt.get("artifacts")
    if not isinstance(arts, dict):
        faults.append("receipt artifacts missing")
    else:
        for key, expected_val in expected_digests.items():
            if arts.get(key) != expected_val:
                faults.append(f"artifact digest mismatch for {key}")
    token = receipt.get("participant_token")
    pub = str(receipt.get("pilot_public_key") or "").lower()
    if not isinstance(token, str) or not _PARTICIPANT_TOKEN_RE.fullmatch(token):
        return [*faults, "invalid ephemeral participant_token"]
    allowed = roster.get(token)
    if not allowed or allowed != pub:
        return [*faults, f"participant {token!r} not signed by consented pilot key"]
    sig = str(receipt.get("signature") or "")
    unsigned = {k: v for k, v in receipt.items() if k != "signature"}
    try:
        verify_ed25519(pub, canonical_json_bytes(unsigned), sig)
    except PromotionError as exc:
        faults.append(str(exc))
    return faults


def validate_pilot_receipt(
    receipt: dict[str, Any],
    *,
    expected_version: str,
    expected_artifacts: dict[str, Any],
    consented_pilot_keys: dict[str, str],
    allow_rehearsal: bool = False,
) -> list[str]:
    """Validate one pilot receipt; empty list means valid, consented, and bound."""
    if not isinstance(receipt, dict):
        return ["receipt must be a JSON object"]
    roster = _normalize_participant_roster(consented_pilot_keys)
    expected_digests = _require_expected_artifacts(expected_artifacts)
    faults = _scan_privacy_faults(receipt)
    faults.extend(_check_receipt_consent_and_version(receipt, expected_version, allow_rehearsal))
    platform = receipt.get("platform")
    scenario = receipt.get("scenario")
    if platform not in SUPPORTED_PLATFORMS:
        faults.append(f"unknown platform {platform!r}")
    if scenario not in REQUIRED_SCENARIOS:
        faults.append(f"unknown scenario {scenario!r}")
    try:
        validate_iso_utc(receipt.get("recorded_at"), "recorded_at")
    except PromotionError as exc:
        faults.append(str(exc))
    faults.extend(_check_receipt_outcomes(receipt, scenario, expected_version))
    faults.extend(_check_receipt_signature_and_artifacts(receipt, expected_digests, roster))
    return faults


def evaluate_pilot_receipts(
    receipts: list[dict[str, Any]],
    *,
    expected_version: str,
    expected_artifacts: dict[str, Any],
    consented_pilot_keys: dict[str, str],
    required_participants: set[str] | None = None,
    required_platforms: tuple[str, ...] | list[str] | None = None,
    allow_rehearsal: bool = False,
) -> dict[str, Any]:
    """Evaluate all pilot receipts; passing produces a candidate and NEVER authorizes upload."""
    validate_stable_version(expected_version)
    eff_platforms = SUPPORTED_PLATFORMS if required_platforms is None else tuple(dict.fromkeys(required_platforms))
    if not eff_platforms or any(p not in SUPPORTED_PLATFORMS for p in eff_platforms):
        raise PromotionError(f"invalid required_platforms: {eff_platforms!r}")
    roster = _normalize_participant_roster(consented_pilot_keys)
    expected_digests = _require_expected_artifacts(expected_artifacts)
    faults: list[str] = []
    covered_slots: set[tuple[str, str]] = set()
    seen_participants: set[str] = set()
    seen_slot_tokens: set[tuple[str, str, str]] = set()
    receipt_hashes: list[str] = []
    for idx, rec in enumerate(receipts):
        rec_faults = validate_pilot_receipt(
            rec,
            expected_version=expected_version,
            expected_artifacts=expected_digests,
            consented_pilot_keys=roster,
            allow_rehearsal=allow_rehearsal,
        )
        if rec_faults:
            faults.extend(f"receipt[{idx}]: {msg}" for msg in rec_faults)
            continue
        slot = (str(rec["platform"]), str(rec["scenario"]))
        tok = str(rec["participant_token"])
        slot_tok = (*slot, tok)
        if slot_tok in seen_slot_tokens:
            faults.append(f"receipt[{idx}]: duplicate receipt for {slot}/{tok}")
            continue
        seen_slot_tokens.add(slot_tok)
        covered_slots.add(slot)
        seen_participants.add(tok)
        receipt_hashes.append(sha256_bytes(canonical_json_bytes(rec)))
    required_slots = [(p, s) for p in eff_platforms for s in REQUIRED_SCENARIOS]
    missing_slots = [f"{p}:{s}" for p, s in required_slots if (p, s) not in covered_slots]
    if missing_slots:
        faults.append(f"missing required platform/scenario receipts: {', '.join(missing_slots)}")
    expected_parts = set(roster.keys()) | (set(required_participants) if required_participants is not None else set())
    missing_parts = sorted(expected_parts - seen_participants)
    if missing_parts:
        faults.append(f"missing consenting pilot participant(s): {', '.join(missing_parts)}")
    return {
        "eligible": not faults,
        "authorizes_upload": False,
        "version": expected_version,
        "rehearsal": bool(allow_rehearsal),
        "covered_slots": sorted(f"{p}:{s}" for p, s in covered_slots),
        "missing_slots": missing_slots,
        "missing_participants": missing_parts,
        "receipt_sha256s": sorted(receipt_hashes),
        "faults": faults,
    }


def create_pilot_approval(
    *,
    version: str,
    artifacts: dict[str, Any],
    receipts: list[dict[str, Any]],
    consented_pilot_keys: dict[str, str],
    approver_signer: Any,
    approver_note: str,
    source_date_epoch: int,
    required_participants: set[str] | None = None,
    approved_platforms: tuple[str, ...] | list[str] | None = None,
    scope_waiver_reason: str | None = None,
    withdrawal_public_key: str | None = None,
    rehearsal: bool = False,
    approved_at: str | None = None,
) -> dict[str, Any]:
    """Sign explicit release approval only after re-evaluating a complete passing pilot."""
    validate_stable_version(version)
    if not isinstance(approver_note, str) or not approver_note.strip():
        raise PromotionError("approver_note must be a non-empty explicit approval rationale")
    if type(source_date_epoch) is not int or source_date_epoch < 315532800:
        raise PromotionError("source_date_epoch must be a valid integer UNIX timestamp >= 315532800")
    eff_platforms = SUPPORTED_PLATFORMS if approved_platforms is None else tuple(dict.fromkeys(approved_platforms))
    if not eff_platforms or any(p not in SUPPORTED_PLATFORMS for p in eff_platforms):
        raise PromotionError(f"invalid approved_platforms: {eff_platforms!r}")
    is_partial_scope = set(eff_platforms) != set(SUPPORTED_PLATFORMS)
    if is_partial_scope and (not isinstance(scope_waiver_reason, str) or not scope_waiver_reason.strip()):
        raise PromotionError("partial approved_platforms requires a non-empty scope_waiver_reason")
    evaluation = evaluate_pilot_receipts(
        receipts,
        expected_version=version,
        expected_artifacts=artifacts,
        consented_pilot_keys=consented_pilot_keys,
        required_participants=required_participants,
        required_platforms=eff_platforms,
        allow_rehearsal=rehearsal,
    )
    if not evaluation["eligible"]:
        raise PromotionError(f"pilot is not eligible for approval: {'; '.join(evaluation['faults'])}")
    app_pub = public_key_hex(approver_signer)
    if withdrawal_public_key is not None:
        assert_distinct_authorities(app_pub, withdrawal_public_key)
    for req_key in ("wheel_filename", "wheel_content_sha256", "sdist_filename", "sdist_content_sha256"):
        if not isinstance(artifacts.get(req_key), str) or not artifacts[req_key].strip():
            raise PromotionError(f"approval artifacts missing {req_key}")
    ts = approved_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    validate_iso_utc(ts, "approved_at")
    pilot_summary: dict[str, Any] = {
        "platforms": list(eff_platforms),
        "scenarios": list(REQUIRED_SCENARIOS),
        "receipt_count": len(evaluation["receipt_sha256s"]),
        "receipt_sha256s": evaluation["receipt_sha256s"],
        "all_passed": True,
    }
    if is_partial_scope and scope_waiver_reason is not None:
        pilot_summary["scope_waiver_reason"] = scope_waiver_reason.strip()
    payload: dict[str, Any] = {
        "schema": PILOT_APPROVAL_SCHEMA,
        "authority_role": AUTHORITY_PILOT_APPROVAL,
        "rehearsal": bool(rehearsal),
        "version": version,
        "tag": f"v{version}",
        "source_date_epoch": source_date_epoch,
        "approved_at": ts,
        "approver_note": approver_note.strip(),
        "artifacts": dict(artifacts),
        "pilot_summary": pilot_summary,
        "public_key": app_pub,
    }
    sig = sign_ed25519(approver_signer, canonical_json_bytes(payload))
    return {**payload, "signature": sig}


def _verify_pilot_summary(summary: Any) -> None:
    if not isinstance(summary, dict) or summary.get("all_passed") is not True:
        raise PromotionError("pilot approval summary does not attest all_passed=true")
    raw_platforms = summary.get("platforms")
    if (
        not isinstance(raw_platforms, list)
        or not raw_platforms
        or any(not isinstance(p, str) or p not in SUPPORTED_PLATFORMS for p in raw_platforms)
        or len(set(raw_platforms)) != len(raw_platforms)
    ):
        raise PromotionError("pilot approval summary platforms list is invalid")
    if set(raw_platforms) != set(SUPPORTED_PLATFORMS):
        waiver = summary.get("scope_waiver_reason")
        if not isinstance(waiver, str) or not waiver.strip():
            raise PromotionError("pilot approval summary does not cover all supported platforms")
    if set(summary.get("scenarios") or ()) != set(REQUIRED_SCENARIOS):
        raise PromotionError("pilot approval summary does not cover all required scenarios")
    hashes = summary.get("receipt_sha256s")
    min_receipts = len(set(raw_platforms)) * len(REQUIRED_SCENARIOS)
    valid_hashes = (
        isinstance(hashes, list)
        and len(hashes) == summary.get("receipt_count")
        and all(isinstance(h, str) and SHA256_RE.fullmatch(h) for h in hashes)
    )
    if type(summary.get("receipt_count")) is not int or summary["receipt_count"] < min_receipts or not valid_hashes:
        raise PromotionError("pilot approval summary receipt count or hashes invalid")


def _verify_approval_envelope(
    approval: dict[str, Any],
    *,
    expected_tag: str,
    trusted_pub: str,
    withdrawal_public_key: str | None,
    allow_rehearsal: bool,
) -> tuple[str, dict[str, Any]]:
    version = validate_stable_tag(expected_tag)
    if withdrawal_public_key is not None:
        assert_distinct_authorities(trusted_pub, withdrawal_public_key)
    if not isinstance(approval, dict) or approval.get("schema") != PILOT_APPROVAL_SCHEMA:
        raise PromotionError("unexpected pilot approval schema")
    if approval.get("authority_role") != AUTHORITY_PILOT_APPROVAL:
        raise AuthoritySeparationError("pilot approval must carry authority_role='pilot-approval'")
    if type(approval.get("rehearsal")) is not bool or (approval["rehearsal"] and not allow_rehearsal):
        raise PromotionError("disposable rehearsal approval cannot authorize release promotion")
    if approval.get("tag") != expected_tag or approval.get("version") != version:
        raise PromotionError(f"pilot approval tag/version {approval.get('tag')!r} != {expected_tag!r}")
    if str(approval.get("public_key") or "").lower() != trusted_pub:
        raise PromotionError("pilot approval public_key does not match trusted approval authority key")
    if not isinstance(approval.get("approver_note"), str) or not approval["approver_note"].strip():
        raise PromotionError("pilot approval missing approver_note")
    if type(approval.get("source_date_epoch")) is not int or approval["source_date_epoch"] < 315532800:
        raise PromotionError("pilot approval missing valid source_date_epoch")
    validate_iso_utc(approval.get("approved_at"), "approved_at")
    _verify_pilot_summary(approval.get("pilot_summary"))
    sig = str(approval.get("signature") or "")
    unsigned = {k: v for k, v in approval.items() if k != "signature"}
    verify_ed25519(trusted_pub, canonical_json_bytes(unsigned), sig)
    arts = approval.get("artifacts")
    if not isinstance(arts, dict):
        raise PromotionError("pilot approval missing artifacts mapping")
    _require_expected_artifacts(arts)
    return version, arts


def _verify_repo_bindings(repo_root: Path, version: str, arts: dict[str, Any], workflow: str | None) -> None:
    py_ver = read_pyproject_version(repo_root)
    if py_ver != version:
        raise PromotionError(f"pyproject.toml version {py_ver!r} != approved {version!r}")
    if workflow == "npm" or (repo_root / NPM_PACKAGE_REL / "package.json").is_file():
        npm_ver = read_npm_package_version(repo_root)
        if npm_ver != version:
            raise PromotionError(f"npm package.json version {npm_ver!r} != approved {version!r}")
    actual_export = compute_export_sha256(repo_root)
    if actual_export != arts["export_sha256"]:
        raise PromotionError(
            f"candidate export_sha256 mismatch: actual {actual_export[:16]} != approved {arts['export_sha256'][:16]}"
        )
    ws_rel_sha, ws_arch_sha = read_workspace_release_digests(repo_root, version)
    if ws_rel_sha != arts["workspace_release_sha256"]:
        raise PromotionError("workspace-release.json SHA-256 differs from pilot-approved digest")
    if ws_arch_sha != arts["workspace_archive_sha256"]:
        raise PromotionError("workspace archive SHA-256 differs from pilot-approved digest")
    actual_npm = compute_npm_package_sha256(repo_root / NPM_PACKAGE_REL)
    if actual_npm != arts["npm_package_sha256"]:
        raise PromotionError("npm package tree SHA-256 differs from pilot-approved digest")


def _verify_wheel_canonical_envelope(wheel: Path, source_date_epoch: int | None) -> None:
    raw_wheel = wheel.read_bytes()
    if len(raw_wheel) < 22 or not raw_wheel.startswith(b"PK\x03\x04") or raw_wheel[-22:-18] != b"PK\x05\x06":
        raise PromotionError("built wheel has non-canonical leading/trailing bytes")
    if source_date_epoch is not None:
        from tools.release_artifacts import _zip_date_time
        import zipfile as _zipfile
        expected_dt = _zip_date_time(source_date_epoch)
        with _zipfile.ZipFile(wheel, "r") as _zf:
            if any(info.date_time != expected_dt for info in _zf.infolist() if not info.is_dir()):
                raise PromotionError("built wheel timestamps are not canonicalized to pilot-approved epoch")


def _verify_dist_bindings(
    dist_dir: Path,
    arts: dict[str, Any],
    *,
    strict_dist_dir: bool = False,
    source_date_epoch: int | None = None,
    workflow: str | None = None,
) -> None:
    if strict_dist_dir:
        raw_entries = sorted(dist_dir.iterdir()) if dist_dir.is_dir() else []
        if any(p.is_symlink() or not p.is_file() for p in raw_entries):
            raise PromotionError(f"symlinks and subdirectories forbidden in {dist_dir}")
        entries = [p for p in raw_entries if p.name != ".gitignore"]  # uv build writes dist/.gitignore
        if len(entries) != 2:
            raise PromotionError(f"expected exactly 2 regular files (1 wheel and 1 sdist) in {dist_dir}")
        wheels = [p for p in entries if p.suffix == ".whl"]
        sdists = [p for p in entries if p.name.endswith(".tar.gz")]
    else:
        wheels = sorted(dist_dir.glob("*.whl"))
        sdists = sorted(dist_dir.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise PromotionError(f"expected exactly 1 wheel and 1 sdist in {dist_dir}")
    wheel, sdist = wheels[0], sdists[0]
    if wheel.name != arts.get("wheel_filename"):
        raise PromotionError(f"wheel filename {wheel.name!r} != approved {arts.get('wheel_filename')!r}")
    if sdist.name != arts.get("sdist_filename"):
        raise PromotionError(f"sdist filename {sdist.name!r} != approved {arts.get('sdist_filename')!r}")
    if workflow is None and sha256_file(wheel) != arts["wheel_sha256"]:
        raise PromotionError("built wheel SHA-256 differs from pilot-approved wheel bytes")
    _verify_wheel_canonical_envelope(wheel, source_date_epoch)
    if compute_archive_content_sha256(wheel) != arts.get("wheel_content_sha256"):
        raise PromotionError("built wheel contents differ from pilot-approved wheel")
    if sha256_file(sdist) != arts["sdist_sha256"]:
        raise PromotionError("built sdist SHA-256 differs from pilot-approved sdist bytes")
    if compute_archive_content_sha256(sdist) != arts.get("sdist_content_sha256"):
        raise PromotionError("built sdist contents differ from pilot-approved sdist")


def _verify_npm_tarball_binding(tarball: Path, version: str, arts: dict[str, Any]) -> None:
    if not tarball.is_file():
        raise PromotionError(f"npm tarball missing: {tarball}")
    for req_key in ("npm_tarball_filename", "npm_tarball_sha256", "npm_tarball_content_sha256"):
        if not isinstance(arts.get(req_key), str) or not arts[req_key].strip():
            raise PromotionError(f"pilot approval missing required {req_key} for npm tarball verification")
    if tarball.name != arts["npm_tarball_filename"]:
        raise PromotionError(f"npm tarball filename {tarball.name!r} != approved {arts['npm_tarball_filename']!r}")
    if sha256_file(tarball) != arts["npm_tarball_sha256"]:
        raise PromotionError("packed npm tarball SHA-256 differs from pilot-approved tarball bytes")
    if compute_archive_content_sha256(tarball) != arts["npm_tarball_content_sha256"]:
        raise PromotionError("packed npm tarball contents differ from pilot-approved tarball")
    with tarfile.open(tarball, "r:gz") as tf:
        try:
            member = tf.getmember("package/package.json")
        except KeyError as exc:
            raise PromotionError("npm tarball missing package/package.json") from exc
        fh = tf.extractfile(member)
        if fh is None:
            raise PromotionError("npm tarball package/package.json unreadable")
        pkg = parse_strict_json(fh.read())
    if pkg.get("version") != version:
        raise PromotionError(f"npm tarball version {pkg.get('version')!r} != approved {version!r}")


def _verify_withdrawals_for_candidate(
    *,
    expected_tag: str,
    version: str,
    arts: dict[str, Any],
    trusted_pub: str,
    withdrawal_public_key: str | None,
    independent_records: list[dict[str, Any]],
    repo_root: Path | None,
    require_withdrawal_check: bool,
) -> None:
    if require_withdrawal_check:
        if not withdrawal_public_key:
            raise PromotionError("missing trusted release withdrawal public key")
        if not independent_records:
            raise PromotionError(
                "missing current signed withdrawal decision/state independent of the release tag"
            )
    records = list(independent_records)
    if repo_root is not None:
        wpath = repo_root / WITHDRAWAL_DECISION_REL
        if wpath.is_file():
            records.append(parse_strict_json(wpath.read_bytes()))
    if not records:
        return
    if not withdrawal_public_key:
        raise PromotionError("withdrawal decision present but withdrawal public key is not configured")
    for raw_record in records:
        verified = verify_withdrawal_record(
            raw_record,
            trusted_withdrawal_public_key=withdrawal_public_key,
            approval_public_key=trusted_pub,
        )
        matched = withdrawal_record_matches_candidate(verified, version=version, digests=arts)
        if matched is not None:
            raise PromotionError(
                f"candidate {expected_tag} is withdrawn by signed eligibility decision seq={matched['seq']}"
            )


def verify_pilot_approval(
    approval: dict[str, Any],
    *,
    expected_tag: str,
    trusted_approval_public_key: str,
    repo_root: Path | None = None,
    dist_dir: Path | None = None,
    npm_tarball: Path | None = None,
    withdrawal_public_key: str | None = None,
    withdrawal_decision: dict[str, Any] | None = None,
    withdrawal_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    require_withdrawal_check: bool = False,
    allow_rehearsal: bool = False,
    workflow: str | None = None,
    strict_dist_dir: bool = False,
    deny_only_withdrawals: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> dict[str, Any]:
    """Verify an authenticated pilot approval against exact tag, withdrawal state, and artifact digests."""
    trusted_pub = load_public_key_hex(trusted_approval_public_key)
    version, arts = _verify_approval_envelope(
        approval,
        expected_tag=expected_tag,
        trusted_pub=trusted_pub,
        withdrawal_public_key=withdrawal_public_key,
        allow_rehearsal=allow_rehearsal,
    )
    independent: list[dict[str, Any]] = []
    if withdrawal_decision is not None:
        independent.append(withdrawal_decision)
    if withdrawal_decisions:
        independent.extend(withdrawal_decisions)
    _verify_withdrawals_for_candidate(
        expected_tag=expected_tag,
        version=version,
        arts=arts,
        trusted_pub=trusted_pub,
        withdrawal_public_key=withdrawal_public_key,
        independent_records=independent,
        repo_root=repo_root,
        require_withdrawal_check=require_withdrawal_check,
    )
    if deny_only_withdrawals:
        _verify_withdrawals_for_candidate(
            expected_tag=expected_tag,
            version=version,
            arts=arts,
            trusted_pub=trusted_pub,
            withdrawal_public_key=withdrawal_public_key,
            independent_records=list(deny_only_withdrawals),
            repo_root=None,
            require_withdrawal_check=False,
        )
    if repo_root is not None:
        _verify_repo_bindings(repo_root, version, arts, workflow)
    if dist_dir is not None:
        _verify_dist_bindings(
            dist_dir,
            arts,
            strict_dist_dir=strict_dist_dir,
            source_date_epoch=approval.get("source_date_epoch"),
            workflow=workflow,
        )
    if npm_tarball is not None:
        _verify_npm_tarball_binding(npm_tarball, version, arts)
    return approval


def _cmd_canonicalize_dist(args: argparse.Namespace) -> int:
    approval = parse_strict_json(Path(args.approval).read_bytes())
    epoch = approval.get("source_date_epoch")
    if type(epoch) is not int or epoch < 315532800:
        raise PromotionError("approval missing valid source_date_epoch")
    dist_dir = Path(args.dist_dir)
    for whl in sorted(dist_dir.glob("*.whl")):
        canonicalize_wheel(whl, epoch)
    for sdist in sorted(dist_dir.glob("*.tar.gz")):
        canonicalize_tar_gz(sdist, epoch)
    return 0


def _cmd_canonicalize_npm(args: argparse.Namespace) -> int:
    approval = parse_strict_json(Path(args.approval).read_bytes())
    epoch = approval.get("source_date_epoch")
    if type(epoch) is not int or epoch < 315532800:
        raise PromotionError("approval missing valid source_date_epoch")
    canonicalize_tar_gz(Path(args.tarball), epoch)
    return 0


def _assert_outside_repo_root(path: Path, repo_root: Path, label: str) -> None:
    resolved = path.resolve()
    if resolved.is_relative_to(repo_root.resolve()):
        raise PromotionError(f"{label} must live outside candidate repo-root (cannot rely on the release tag)")
    verifier_root = Path(__file__).resolve().parent.parent
    if resolved.is_relative_to(verifier_root):
        raise PromotionError(f"{label} must live outside pinned verifier checkout (cannot use stale bundled state)")


def _collect_independent_withdrawals(args: argparse.Namespace, repo_root: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if args.withdrawal_decision:
        wpath = Path(args.withdrawal_decision).expanduser()
        _assert_outside_repo_root(wpath, repo_root, "--withdrawal-decision")
        if not wpath.is_file():
            raise PromotionError(f"withdrawal decision file missing: {wpath}")
        records.append(parse_strict_json(wpath.read_bytes()))
    env_raw = resolve_env_or_arg(None, args.withdrawal_decision_env)
    if env_raw:
        if not env_raw.startswith("{"):
            _assert_outside_repo_root(Path(env_raw).expanduser(), repo_root, f"${args.withdrawal_decision_env}")
        records.append(parse_json_env_or_path(env_raw))
    return records


def _cmd_verify_workflow(args: argparse.Namespace) -> int:
    pub = resolve_env_or_arg(args.public_key, args.public_key_env)
    if not pub:
        raise PromotionError(
            f"missing trusted pilot approval public key (--public-key or ${args.public_key_env})"
        )
    wdr_pub = resolve_env_or_arg(args.withdrawal_key, args.withdrawal_key_env)
    if not wdr_pub:
        raise PromotionError(
            f"missing trusted release withdrawal public key (--withdrawal-key or ${args.withdrawal_key_env})"
        )
    repo_root = Path(args.repo_root)
    approval_path = Path(args.approval)
    if not approval_path.is_file():
        raise PromotionError(f"pilot approval file missing: {approval_path}")
    approval = parse_strict_json(approval_path.read_bytes())
    independent_wdr = _collect_independent_withdrawals(args, repo_root)
    verified = verify_pilot_approval(
        approval,
        expected_tag=args.tag,
        trusted_approval_public_key=pub,
        repo_root=repo_root,
        dist_dir=Path(args.dist_dir) if args.dist_dir else None,
        npm_tarball=Path(args.npm_tarball) if args.npm_tarball else None,
        withdrawal_public_key=wdr_pub,
        withdrawal_decisions=independent_wdr,
        require_withdrawal_check=True,
        allow_rehearsal=False,
        workflow=args.workflow,
        strict_dist_dir=True,
    )
    if args.print_source_date_epoch:
        print(verified["source_date_epoch"])
    else:
        print(
            f"OK: pilot approval verified for {verified['tag']} "
            f"(export={verified['artifacts']['export_sha256'][:12]} "
            f"wheel={verified['artifacts']['wheel_sha256'][:12]})"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    vw = sub.add_parser("verify-workflow", help="Verify tag and pilot approval for CI publication")
    vw.add_argument("--workflow", choices=("pypi", "npm"), required=True)
    vw.add_argument("--tag", required=True)
    vw.add_argument("--repo-root", default=".")
    vw.add_argument("--approval", default=PILOT_APPROVAL_REL)
    vw.add_argument("--public-key", default=None)
    vw.add_argument("--public-key-env", default=PILOT_APPROVAL_PUBKEY_ENV)
    vw.add_argument("--withdrawal-key", default=None)
    vw.add_argument("--withdrawal-key-env", default=RELEASE_WITHDRAWAL_PUBKEY_ENV)
    vw.add_argument("--withdrawal-decision", default=None)
    vw.add_argument("--withdrawal-decision-env", default=RELEASE_WITHDRAWAL_DECISION_ENV)
    vw.add_argument("--dist-dir", default=None)
    vw.add_argument("--npm-tarball", default=None)
    vw.add_argument("--print-source-date-epoch", action="store_true")

    cd = sub.add_parser("canonicalize-dist", help="Canonicalize built wheel and sdist using approved epoch")
    cd.add_argument("--dist-dir", required=True)
    cd.add_argument("--approval", default=PILOT_APPROVAL_REL)

    cn = sub.add_parser("canonicalize-npm", help="Canonicalize packed npm tarball using approved epoch")
    cn.add_argument("--tarball", required=True)
    cn.add_argument("--approval", default=PILOT_APPROVAL_REL)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "verify-workflow":
            return _cmd_verify_workflow(args)
        if args.cmd == "canonicalize-dist":
            return _cmd_canonicalize_dist(args)
        if args.cmd == "canonicalize-npm":
            return _cmd_canonicalize_npm(args)
        return 2
    except PromotionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


__all__ = [
    "AUTHORITY_PILOT_APPROVAL",
    "AuthoritySeparationError",
    "NPM_PACKAGE_REL",
    "PILOT_APPROVAL_PUBKEY_ENV",
    "PILOT_APPROVAL_REL",
    "PILOT_APPROVAL_SCHEMA",
    "PILOT_RECEIPT_SCHEMA",
    "PromotionError",
    "RELEASE_WITHDRAWAL_DECISION_ENV",
    "RELEASE_WITHDRAWAL_PUBKEY_ENV",
    "REQUIRED_SCENARIOS",
    "SUPPORTED_PLATFORMS",
    "WITHDRAWAL_DECISION_REL",
    "WORKSPACE_RELEASE_REL",
    "canonicalize_tar_gz",
    "canonicalize_wheel",
    "collect_candidate_artifacts",
    "compute_archive_content_sha256",
    "compute_export_sha256",
    "compute_npm_package_sha256",
    "create_pilot_approval",
    "create_pilot_receipt",
    "evaluate_pilot_receipts",
    "validate_pilot_receipt",
    "verify_pilot_approval",
]

if __name__ == "__main__":
    raise SystemExit(main())
