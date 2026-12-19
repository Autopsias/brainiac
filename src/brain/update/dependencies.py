"""Verified multi-target dependency release checks, inventory diffing, and planning (RELEASE-09).

Runtime counterpart to ``tools/check_dependency_updates.py``: verifies signed
release data and attested wheel bindings without a source tree, inspects
existing venv inventories, preserves extras across dependency graph changes,
enforces strict vetting and Python 3.10 visibility, and prepares hash-pinned
dependency installations for replacement venv staging.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
import subprocess
from typing import Any, Callable
import zipfile

from ._dep_metadata import (
    ATTESTED_ARTIFACT_KEYS as ATTESTED_ARTIFACT_KEYS,
    ATTESTED_WHEEL_HOST as ATTESTED_WHEEL_HOST,
    COWORK_VM_ABI as COWORK_VM_ABI,
    COWORK_VM_PYTHON as COWORK_VM_PYTHON,
    DEFAULT_GUIDE_SKILL as DEFAULT_GUIDE_SKILL,
    EXTRAS_RECORD_FILENAME as EXTRAS_RECORD_FILENAME,
    MANIFEST_WHEEL_PATH as MANIFEST_WHEEL_PATH,
    MAX_DEP_WHEEL_BYTES as MAX_DEP_WHEEL_BYTES,
    NON_RUNTIME_EXTRAS as NON_RUNTIME_EXTRAS,
    PLATFORM_BY_ID as PLATFORM_BY_ID,
    PRIMARY_PACKAGE_NAME as PRIMARY_PACKAGE_NAME,
    RELEASE_PAYLOAD_KEYS as RELEASE_PAYLOAD_KEYS,
    REQUIRED_VETTING_GATES as REQUIRED_VETTING_GATES,
    SUPPORTED_PLATFORMS as SUPPORTED_PLATFORMS,
    SUPPORTED_PYTHONS as SUPPORTED_PYTHONS,
    TRUST_ANCHOR_KEYS as TRUST_ANCHOR_KEYS,
    DependencyUpdateError as DependencyUpdateError,
    StageOptions as StageOptions,
    _HEX64_RE,
    acquire_attested_wheel as acquire_attested_wheel,
    advisory_payload_list as _advisory_payload_list,
    canonical_json_bytes as canonical_json_bytes,
    canonical_name as canonical_name,
    compare_dependency_revisions as compare_dependency_revisions,
    compute_blocked_triples as _compute_blocked_triples,
    extract_wheel_metadata,
    inspect_env_distributions as inspect_env_distributions,
    is_attested_wheel_artifact as is_attested_wheel_artifact,
    normalize_advisories as _normalize_advisories,
    open_verified_zip as open_verified_zip,
    packaging_imports as _packaging_imports,
    parse_wheel_info,
    read_installed_release_state as read_installed_release_state,
    sha256_regular_file as sha256_regular_file,
    sync_advisory_ids as _sync_advisory_ids,
    target_key,  # noqa: F401
    validate_safe_id as validate_safe_id,
    validate_stage_options as validate_stage_options,
    verify_ed25519_envelope as _verify_ed25519_envelope,
    verify_manifest_targets as _verify_manifest_targets,
    verify_real_dependency_closure as verify_real_dependency_closure,
    wheel_compatible_with_target as wheel_compatible_with_target,
    wheel_direct_requirements as _wheel_direct_requirements,
)

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

_PLATFORM_ALIASES: dict[tuple[str, str], str] = {
    ("darwin", "arm64"): "macos-arm64",
    ("darwin", "aarch64"): "macos-arm64",
    ("darwin", "x86_64"): "macos-x86_64",
    ("darwin", "amd64"): "macos-x86_64",
    ("linux", "x86_64"): "linux-x86_64",
    ("linux", "amd64"): "linux-x86_64",
    ("linux", "aarch64"): "linux-arm64",
    ("linux", "arm64"): "linux-arm64",
    ("win32", "amd64"): "windows-amd64",
    ("win32", "x86_64"): "windows-amd64",
}


def pip_user_refusal(old_version: str, channel: str) -> dict[str, Any]:
    """Fail closed on CHANNEL_PIP_USER unattended/dependency updates with attended notice."""
    return {
        "ok": False,
        "old_version": old_version,
        "new_version": old_version,
        "channel": channel,
        "refusal_code": "pip_user_no_isolated_rollback",
        "action_required": "Run `brain update` interactively to update a pip --user installation.",
        "detail": (
            f"nothing installed: unattended update refused on {channel}: "
            "no isolated environment to switch back to; run `brain update` interactively"
        ),
    }


def resolve_platform_id(sys_platform: str, machine: str) -> str:
    plat = (sys_platform or "").strip().lower()
    if plat.startswith("linux"):
        plat = "linux"
    arch = (machine or "").strip().lower()
    pid = _PLATFORM_ALIASES.get((plat, arch))
    if not pid:
        raise DependencyUpdateError(
            f"Unsupported platform or architecture: {sys_platform}/{machine}",
            code="unsupported_platform",
        )
    return pid


def detect_runtime_target(
    env_python: Path | None,
    run: Runner | None = None,
    *,
    python_version: str | None = None,
    platform_id: str | None = None,
) -> dict[str, Any]:
    """Identify and validate the target runtime interpreter and platform fail-closed."""
    py_ver, pid = python_version, platform_id
    if py_ver is None or pid is None:
        if env_python is None or run is None:
            raise DependencyUpdateError("Cannot detect runtime target without interpreter", code="unsupported_python")
        probe_code = (
            "import json, platform, sys; "
            "print(json.dumps({'python': f'{sys.version_info[0]}.{sys.version_info[1]}', "
            "'sys_platform': sys.platform, 'machine': platform.machine()}))"
        )
        try:
            proc = run([str(env_python), "-I", "-S", "-c", probe_code], timeout=60)
            if proc.returncode != 0:
                raise DependencyUpdateError("Interpreter probe failed", code="unsupported_python")
            probed = json.loads(proc.stdout or "{}")
        except DependencyUpdateError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise DependencyUpdateError(f"Interpreter probe error: {exc}", code="unsupported_python") from exc
        py_ver = py_ver or str(probed.get("python") or "")
        pid = pid or resolve_platform_id(str(probed.get("sys_platform") or ""), str(probed.get("machine") or ""))
    if py_ver not in SUPPORTED_PYTHONS:
        raise DependencyUpdateError(
            f"Unsupported or untested Python interpreter: {py_ver}",
            code="unsupported_python",
        )
    if pid not in PLATFORM_BY_ID:
        raise DependencyUpdateError(f"Unsupported or untested platform: {pid}", code="unsupported_platform")
    return {
        "python": py_ver,
        "platform": pid,
        "abi": f"cp{py_ver.replace('.', '')}",
        "cowork_cp310": py_ver == COWORK_VM_PYTHON,
    }


def _validate_support_decisions(
    decisions: Any,
    *,
    blocked_triples: set[tuple[str, str, str]],
) -> tuple[list[dict[str, Any]], set[tuple[str, str, str]]]:
    if decisions is None:
        return [], set()
    if not isinstance(decisions, list):
        raise DependencyUpdateError("support_decisions must be a list", code="support_decision_required")
    decided: set[tuple[str, str, str]] = set()
    for item in decisions:
        if not isinstance(item, dict) or item.get("support_narrowed") is not False:
            raise DependencyUpdateError(
                "Support decision must explicitly keep support_narrowed=False (never drop Python 3.10)",
                code="support_decision_required",
            )
        py = str(item.get("python") or "")
        pkg = canonical_name(str(item.get("package") or ""))
        adv_id = str(item.get("advisory_id") or "").strip()
        if (
            py not in SUPPORTED_PYTHONS
            or not pkg
            or not adv_id
            or not str(item.get("decision") or "").strip()
            or not str(item.get("rationale") or "").strip()
        ):
            raise DependencyUpdateError(
                "Support decision requires valid python, package, advisory_id, decision, and rationale",
                code="support_decision_required",
            )
        triple = (adv_id, pkg, py)
        if triple not in blocked_triples:
            raise DependencyUpdateError(
                f"Support decision ({adv_id}, {pkg}, py{py}) does not match an active unfixable advisory on Python {py}",
                code="support_decision_required",
            )
        if triple in decided:
            raise DependencyUpdateError(
                f"Duplicate support decision for ({adv_id}, {pkg}, py{py})",
                code="support_decision_required",
            )
        decided.add(triple)
    return decisions, decided


def _resolve_blocked_triples(
    raw_decisions: Any,
    blocked_pythons: set[str] | None,
    advisories: Any,
    manifest_targets: dict[str, Any] | None,
) -> tuple[set[tuple[str, str, str]], set[str]]:
    if raw_decisions is not None and not isinstance(raw_decisions, list):
        raise DependencyUpdateError("support_decisions must be a list", code="support_decision_required")
    parsed_advisories = _normalize_advisories(advisories)
    declared_blocked = set(blocked_pythons or set())
    invalid_blocked = sorted(declared_blocked - set(SUPPORTED_PYTHONS))
    if invalid_blocked:
        raise DependencyUpdateError(f"Invalid blocked_pythons: {invalid_blocked}", code="support_decision_required")
    needs_advisory_proof = bool(declared_blocked or raw_decisions or parsed_advisories)
    if not needs_advisory_proof:
        return set(), set()
    if manifest_targets is None:
        raise DependencyUpdateError(
            "Support decisions and blocked Pythons require manifest_targets for advisory verification",
            code="support_decision_required",
        )
    if (declared_blocked or raw_decisions) and not parsed_advisories:
        raise DependencyUpdateError(
            "Support decisions and blocked Pythons require advisory records proving an unavailable compatible fix",
            code="support_decision_required",
        )
    blocked_triples = _compute_blocked_triples(parsed_advisories, manifest_targets)
    computed_pythons = {py for _, _, py in blocked_triples}
    if blocked_pythons is not None and declared_blocked != computed_pythons:
        raise DependencyUpdateError(
            f"Declared blocked_pythons {sorted(declared_blocked)} disagrees with advisory-blocked Pythons {sorted(computed_pythons)}",
            code="support_decision_required",
        )
    return blocked_triples, computed_pythons


def vet_dependency_candidate(
    vetting: Any,
    *,
    required_pythons: set[str] | tuple[str, ...] = SUPPORTED_PYTHONS,
    blocked_pythons: set[str] | None = None,
    advisories: list[dict[str, Any]] | None = None,
    manifest_targets: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Require maintenance, adoption, provenance, compatibility, and advisory-bound support decisions."""
    if not isinstance(vetting, dict):
        raise DependencyUpdateError("Dependency candidate is missing vetting record", code="vetting_incomplete")
    missing_gates = [
        gate for gate in REQUIRED_VETTING_GATES
        if not isinstance(vetting.get(gate), dict) or vetting[gate].get("verified") is not True
    ]
    if missing_gates:
        raise DependencyUpdateError(
            f"Dependency candidate failed required vetting gates: {', '.join(missing_gates)}",
            code="vetting_incomplete",
        )
    blocked_triples, computed_pythons = _resolve_blocked_triples(
        vetting.get("support_decisions"), blocked_pythons, advisories, manifest_targets,
    )
    decisions, decided_triples = _validate_support_decisions(
        vetting.get("support_decisions"), blocked_triples=blocked_triples,
    )
    undecided_triples = sorted(blocked_triples - decided_triples)
    if undecided_triples:
        undecided_pys = sorted({py for _, _, py in undecided_triples})
        raise DependencyUpdateError(
            f"Unavailable fix requires a recorded support decision (never implicit removal) for Python {', '.join(undecided_pys)}",
            code="support_decision_required",
        )
    tested_raw = (vetting.get("compatibility") or {}).get("tested_pythons")
    tested = {str(p) for p in tested_raw} if isinstance(tested_raw, (list, tuple, set)) else set()
    # Only Pythons with advisory-proven unfixable triples (all explicitly decided) may be exempted.
    exempt = {py for py in computed_pythons if all(t in decided_triples for t in blocked_triples if t[2] == py)}
    untested = sorted((set(required_pythons) - exempt) - tested)
    if untested:
        raise DependencyUpdateError(
            f"Dependency candidate missing compatibility testing for Python {', '.join(untested)}",
            code="vetting_incomplete",
        )
    return {
        "verified": True,
        "gates": list(REQUIRED_VETTING_GATES),
        "tested_pythons": sorted(tested),
        "blocked_pythons": sorted(computed_pythons),
        "support_decisions": decisions,
    }


def create_dependency_only_release(
    wheel_path: Path,
    manifest_record: dict[str, Any],
    version: str,
    *,
    dependency_revision: str,
    vetting: dict[str, Any],
    signer: Any,
    advisory_ids: list[str] | None = None,
    advisories: list[dict[str, Any]] | None = None,
    blocked_pythons: set[str] | None = None,
) -> dict[str, Any]:
    """Create an Ed25519-signed binding for an explicit dependency-only release."""
    rev = validate_safe_id(dependency_revision, "dependency_revision")
    parsed_advisories = _normalize_advisories(advisories)
    adv_list = _sync_advisory_ids(advisory_ids, parsed_advisories)
    blocked = sorted(blocked_pythons or set())
    if blocked and not parsed_advisories:
        raise DependencyUpdateError(
            "Blocked Python support decision requires advisory records on dependency-only release",
            code="support_decision_required",
        )
    manifest_pub = str(manifest_record.get("public_key") or "")
    manifest = _verify_ed25519_envelope(manifest_record, payload_key="manifest", label="Manifest", trusted_public_key=manifest_pub)
    with open_verified_zip(wheel_path) as (zf, wheel_sha, wheel_size):
        try:
            wheel_reqs, wheel_extras = extract_wheel_metadata(zf, expected_name=PRIMARY_PACKAGE_NAME, expected_version=version)
        except DependencyUpdateError:
            raise
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise DependencyUpdateError(f"Corrupt primary wheel: {exc}", code="bad_wheel_hash") from exc
    _verify_manifest_targets(manifest, wheel_reqs, wheel_extras, version)
    norm_adv_payload = _advisory_payload_list(parsed_advisories)
    vet_dependency_candidate(
        vetting,
        blocked_pythons=set(blocked),
        advisories=norm_adv_payload if norm_adv_payload else None,
        manifest_targets=manifest["targets"],
    )
    payload = {
        "format": 1,
        "release_kind": "dependency-only",
        "version": version,
        "base_version": version,
        "dependency_revision": rev,
        "advisory_ids": adv_list,
        "blocked_pythons": blocked,
        "vetting": vetting,
        "primary_wheel": {"filename": wheel_path.name, "sha256": wheel_sha, "size": wheel_size},
        "dependency_manifest": {
            "filename": "dependency-manifest.json",
            "sha256": hashlib.sha256(canonical_json_bytes(manifest_record)).hexdigest(),
            "public_key": manifest_pub,
            "signature": str(manifest_record["signature"]),
        },
    }
    if norm_adv_payload:
        payload["advisories"] = norm_adv_payload
    pub_hex = signer.public_key().public_bytes_raw().hex()
    sig_hex = signer.sign(canonical_json_bytes(payload)).hex()
    return {"binding": payload, "public_key": pub_hex, "signature": sig_hex}


def _verify_bound_wheel(
    wheel_path: Path,
    binding: dict[str, Any],
    manifest_record: dict[str, Any],
    *,
    version: str,
    release_kind: str,
    expected_wheel_sha256: str | None,
) -> tuple[str, list[Any], set[str]]:
    pw = binding.get("primary_wheel") or {}
    dm = binding.get("dependency_manifest") or {}
    bound_sha = str(pw.get("sha256", ""))
    if pw.get("filename") != wheel_path.name or not _HEX64_RE.fullmatch(bound_sha):
        raise DependencyUpdateError("Primary wheel filename or digest missing in release binding", code="bad_wheel_hash")
    if expected_wheel_sha256 is not None and (
        not _HEX64_RE.fullmatch(expected_wheel_sha256) or not hmac.compare_digest(bound_sha, expected_wheel_sha256)
    ):
        raise DependencyUpdateError("Primary wheel digest mismatch against attested artifact", code="bad_wheel_hash")
    with open_verified_zip(wheel_path, expected_sha256=bound_sha, hash_code="bad_wheel_hash") as (zf, wheel_sha, wheel_size):
        if wheel_size != pw.get("size"):
            raise DependencyUpdateError("Primary wheel size mismatch against release binding", code="bad_wheel_hash")
        try:
            wheel_reqs, wheel_extras = extract_wheel_metadata(zf, expected_name=PRIMARY_PACKAGE_NAME, expected_version=version)
            if release_kind == "full":
                if MANIFEST_WHEEL_PATH not in zf.namelist():
                    raise DependencyUpdateError(f"Wheel missing embedded {MANIFEST_WHEEL_PATH}", code="incomplete_closure")
                raw_embedded = zf.read(MANIFEST_WHEEL_PATH)
                if hashlib.sha256(raw_embedded).hexdigest() != dm.get("sha256") or json.loads(raw_embedded) != manifest_record:
                    raise DependencyUpdateError("Embedded manifest differs from bound dependency manifest", code="bad_signature")
        except DependencyUpdateError:
            raise
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise DependencyUpdateError(f"Corrupt primary wheel: {exc}", code="bad_wheel_hash") from exc
    return wheel_sha, wheel_reqs, wheel_extras


def _verify_dependency_only_binding(
    binding: dict[str, Any],
    manifest: dict[str, Any],
    manifest_record: dict[str, Any],
    version: str,
    dm: dict[str, Any],
) -> None:
    if binding.get("base_version") != version:
        raise DependencyUpdateError("Dependency-only release missing valid base_version", code="invalid_release_kind")
    validate_safe_id(binding.get("dependency_revision"), "dependency_revision")
    if hashlib.sha256(canonical_json_bytes(manifest_record)).hexdigest() != dm.get("sha256"):
        raise DependencyUpdateError("Dependency-only manifest digest mismatch against binding", code="bad_signature")
    raw_blocked = binding.get("blocked_pythons")
    if raw_blocked is not None and not isinstance(raw_blocked, list):
        raise DependencyUpdateError("blocked_pythons must be a list", code="support_decision_required")
    blocked = {str(p) for p in (raw_blocked or [])}
    parsed_advisories = _normalize_advisories(binding.get("advisories"))
    raw_adv_ids = binding.get("advisory_ids")
    if raw_adv_ids is not None and not isinstance(raw_adv_ids, list):
        raise DependencyUpdateError("advisory_ids must be a list", code="support_decision_required")
    _sync_advisory_ids(raw_adv_ids, parsed_advisories)
    norm_adv = _advisory_payload_list(parsed_advisories)
    vet_dependency_candidate(
        binding.get("vetting"),
        blocked_pythons=blocked,
        advisories=norm_adv if norm_adv else None,
        manifest_targets=manifest["targets"],
    )


def verify_authenticated_release(
    wheel_path: Path,
    manifest_record: dict[str, Any],
    release_binding: dict[str, Any],
    *,
    version: str,
    trusted_public_key: str,
    expected_wheel_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify Ed25519-signed release binding, wheel digest, metadata, and transitive closure."""
    binding = _verify_ed25519_envelope(
        release_binding, payload_key="binding", label="Release binding", trusted_public_key=trusted_public_key,
    )
    release_kind = str(binding.get("release_kind") or "full")
    if binding.get("format") != 1 or binding.get("version") != version or release_kind not in ("full", "dependency-only"):
        raise DependencyUpdateError("Invalid release binding header or release_kind", code="invalid_release_kind")
    dm = binding.get("dependency_manifest") or {}
    bound_pub = dm.get("public_key")
    if (
        not isinstance(bound_pub, str)
        or not _HEX64_RE.fullmatch(bound_pub)
        or not isinstance(manifest_record, dict)
        or not isinstance(manifest_record.get("public_key"), str)
        or not hmac.compare_digest(bound_pub, manifest_record["public_key"])
        or dm.get("signature") != manifest_record.get("signature")
    ):
        raise DependencyUpdateError("Dependency manifest key or signature disagrees with release binding", code="bad_signature")
    manifest = _verify_ed25519_envelope(manifest_record, payload_key="manifest", label="Manifest", trusted_public_key=bound_pub)
    wheel_sha, wheel_reqs, wheel_extras = _verify_bound_wheel(
        wheel_path, binding, manifest_record, version=version, release_kind=release_kind,
        expected_wheel_sha256=expected_wheel_sha256,
    )
    _verify_manifest_targets(manifest, wheel_reqs, wheel_extras, version)
    if release_kind == "dependency-only":
        _verify_dependency_only_binding(binding, manifest, manifest_record, version, dm)
    return {
        "manifest": manifest,
        "binding": binding,
        "release_kind": release_kind,
        "dependency_revision": binding.get("dependency_revision"),
        "wheel_sha256": wheel_sha,
        "manifest_sha256": str(dm["sha256"]),
        "wheel_provides_extras": sorted(wheel_extras),
        "wheel_requires_dist": wheel_reqs,
    }


def verify_attested_wheel_release(
    wheel_path: Path,
    *,
    version: str,
    expected_wheel_sha256: str,
) -> dict[str, Any]:
    """Verify an A-03 PEP-740 attested wheel and its embedded signed dependency manifest."""
    if not isinstance(expected_wheel_sha256, str) or not _HEX64_RE.fullmatch(expected_wheel_sha256):
        raise DependencyUpdateError("Attested wheel release requires a 64-hex SHA-256", code="bad_wheel_hash")
    with open_verified_zip(wheel_path, expected_sha256=expected_wheel_sha256, hash_code="bad_wheel_hash") as (
        zf, wheel_sha, wheel_size,
    ):
        try:
            wheel_reqs, wheel_extras = extract_wheel_metadata(zf, expected_name=PRIMARY_PACKAGE_NAME, expected_version=version)
            if MANIFEST_WHEEL_PATH not in zf.namelist():
                raise DependencyUpdateError(
                    f"Attested wheel missing embedded {MANIFEST_WHEEL_PATH}",
                    code="incomplete_closure",
                )
            raw_embedded = zf.read(MANIFEST_WHEEL_PATH)
            manifest_record = json.loads(raw_embedded)
        except DependencyUpdateError:
            raise
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise DependencyUpdateError(f"Corrupt attested wheel or manifest: {exc}", code="bad_wheel_hash") from exc
    if not isinstance(manifest_record, dict) or not isinstance(manifest_record.get("public_key"), str):
        raise DependencyUpdateError("Embedded dependency manifest is malformed", code="bad_signature")
    manifest = _verify_ed25519_envelope(
        manifest_record, payload_key="manifest", label="Manifest", trusted_public_key=manifest_record["public_key"],
    )
    _verify_manifest_targets(manifest, wheel_reqs, wheel_extras, version)
    manifest_sha = hashlib.sha256(raw_embedded).hexdigest()
    return {
        "manifest": manifest,
        "binding": {
            "format": 1,
            "release_kind": "full",
            "version": version,
            "trust_anchor": "attested_wheel",
            "primary_wheel": {"filename": wheel_path.name, "sha256": wheel_sha, "size": wheel_size},
            "dependency_manifest": {
                "filename": "dependency-manifest.json",
                "sha256": manifest_sha,
                "public_key": manifest_record["public_key"],
                "signature": manifest_record["signature"],
            },
        },
        "release_kind": "full",
        "dependency_revision": None,
        "wheel_sha256": wheel_sha,
        "manifest_sha256": manifest_sha,
        "wheel_provides_extras": sorted(wheel_extras),
        "wheel_requires_dist": wheel_reqs,
    }


def resolve_attested_dependency_release(
    pin_version: str,
    pin_artifact: dict[str, Any],
    brainiac_home: Path,
    *,
    offline: bool = False,
    urlopen_fn: Any = None,
) -> dict[str, Any]:
    """Acquire an attested PyPI wheel; reject any unexpected unsigned control keys in ``pin_artifact``."""
    extra_keys = sorted(set(pin_artifact) - ATTESTED_ARTIFACT_KEYS)
    if extra_keys:
        raise DependencyUpdateError(
            f"Unexpected control key(s) in pin_artifact: {', '.join(extra_keys)}", code="invalid_release_kind",
        )
    wheel_path = acquire_attested_wheel(
        pin_artifact, brainiac_home / "release-cache", offline=offline, urlopen_fn=urlopen_fn,
    )
    return {"version": pin_version, "wheel_path": wheel_path}


def inspect_env_inventory(env_dir: Path) -> dict[str, str]:
    """Read installed distribution versions directly from dist-info METADATA fail-closed."""
    dists = inspect_env_distributions(env_dir)
    return {name: str(info["version"]) for name, info in sorted(dists.items())}


def _direct_pkg_names(raw_reqs: list[str]) -> set[str]:
    Requirement, _, _, _, _ = _packaging_imports()
    return {canonical_name(Requirement(r).name) for r in raw_reqs}


def _recorded_extras(env_dir: Path, allowed: set[str]) -> set[str]:
    state = read_installed_release_state(env_dir)
    preserved = {"core"}
    for item in state["extras"]:
        norm = canonical_name(str(item))
        if norm in allowed:
            preserved.add(norm)
    return preserved


def detect_installed_extras(
    env_dir: Path,
    manifest: dict[str, Any],
    *,
    python_version: str,
    platform_id: str,
    explicit_extras: tuple[str, ...] | list[str] | None = None,
) -> tuple[str, ...]:
    """Preserve extras already present in ``env_dir`` even when their dependency sets change."""
    allowed = set(manifest["matrix"]["extras"])
    if explicit_extras is not None:
        chosen = sorted({canonical_name(e) for e in explicit_extras if str(e).strip()} | {"core"})
        unknown = sorted(set(chosen) - allowed)
        if unknown:
            raise DependencyUpdateError(f"Unsupported extra(s): {', '.join(unknown)}", code="unsupported_extra")
        return tuple(chosen)
    preserved = _recorded_extras(env_dir, allowed)
    dists = inspect_env_distributions(env_dir)
    installed = set(dists)
    primary_info = dists.get(canonical_name(PRIMARY_PACKAGE_NAME))
    old_reqs = primary_info.get("requires_dist", []) if primary_info else []
    old_extras = primary_info.get("provides_extras", set()) if primary_info else set()
    old_core_direct = (
        {canonical_name(r.name) for r in _wheel_direct_requirements(old_reqs, python_version, platform_id, "core")}
        if old_reqs else set()
    )
    new_core_direct = _direct_pkg_names(
        manifest["targets"][target_key(python_version, platform_id, "core")]["direct_requirements"]
    )
    for extra in sorted(allowed - preserved):
        if extra in old_extras and old_reqs:
            old_extra_direct = {
                canonical_name(r.name) for r in _wheel_direct_requirements(old_reqs, python_version, platform_id, extra)
            } - old_core_direct
            if old_extra_direct and old_extra_direct <= installed:
                preserved.add(extra)
                continue
        entry = manifest["targets"][target_key(python_version, platform_id, extra)]
        new_extra_direct = _direct_pkg_names(entry["direct_requirements"]) - new_core_direct
        if new_extra_direct and new_extra_direct <= installed:
            preserved.add(extra)
    return tuple(sorted(preserved))


def select_target_packages(
    verified_release: dict[str, Any],
    *,
    python_version: str,
    platform_id: str,
    extras: tuple[str, ...] | list[str] = ("core",),
) -> dict[str, Any]:
    """Select and merge exact hash-pinned packages for ``(python, platform, extras)``."""
    if python_version not in SUPPORTED_PYTHONS:
        raise DependencyUpdateError(f"Unsupported Python interpreter: {python_version}", code="unsupported_python")
    if platform_id not in PLATFORM_BY_ID:
        raise DependencyUpdateError(f"Unsupported platform: {platform_id}", code="unsupported_platform")
    manifest = verified_release["manifest"]
    allowed = set(manifest["matrix"]["extras"])
    norm_extras = tuple(sorted({canonical_name(e) for e in extras if str(e).strip()} | {"core"}))
    unknown = sorted(set(norm_extras) - allowed)
    if unknown:
        raise DependencyUpdateError(f"Unsupported extra(s): {', '.join(unknown)}", code="unsupported_extra")
    merged: dict[str, dict[str, Any]] = {}
    targets_used: list[str] = []
    for extra in norm_extras:
        key = target_key(python_version, platform_id, extra)
        targets_used.append(key)
        for pkg, spec in manifest["targets"][key]["packages"].items():
            if pkg not in merged:
                merged[pkg] = {
                    "version": spec["version"],
                    "hashes": list(spec["hashes"]),
                    "requires": list(spec["requires"]),
                }
                continue
            if merged[pkg]["version"] != spec["version"]:
                raise DependencyUpdateError(
                    f"Extra conflict for {pkg}: {merged[pkg]['version']} vs {spec['version']}",
                    code="extra_conflict",
                )
            shared_hashes = [h for h in merged[pkg]["hashes"] if h in set(spec["hashes"])]
            if not shared_hashes:
                raise DependencyUpdateError(f"Extra hash conflict for {pkg}", code="extra_conflict")
            merged[pkg]["hashes"] = shared_hashes
            merged[pkg]["requires"] = sorted(set(merged[pkg]["requires"]) | set(spec["requires"]))
    lines = [
        f"{name}=={spec['version']} {' '.join(f'--hash={h}' for h in spec['hashes'])}"
        for name, spec in sorted(merged.items())
    ]
    return {
        "targets": targets_used,
        "python": python_version,
        "platform": platform_id,
        "extras": list(norm_extras),
        "packages": dict(sorted(merged.items())),
        "requirements_text": "\n".join(lines) + "\n",
    }


def _same_version_action(
    *,
    target_version: str,
    release_kind: str,
    dependency_revision: str | None,
    installed_release_kind: str | None,
    installed_dependency_revision: str | None,
    needs_dep_change: bool,
) -> str:
    """Choose the same-engine action while refusing regressions of an installed dependency revision."""
    has_installed_rev = installed_release_kind == "dependency-only" or bool(installed_dependency_revision)
    if has_installed_rev:
        if release_kind == "full":
            raise DependencyUpdateError(
                f"Refusing same-version full release {target_version!r}: installed env carries "
                f"dependency-only revision {installed_dependency_revision!r}",
                code="dependency_revision_downgrade",
            )
        inc_rev = validate_safe_id(dependency_revision, "dependency_revision")
        if installed_dependency_revision:
            cmp_rev = compare_dependency_revisions(inc_rev, installed_dependency_revision)
            if cmp_rev < 0:
                raise DependencyUpdateError(
                    f"Refusing dependency-only revision downgrade {installed_dependency_revision!r} -> {inc_rev!r}",
                    code="dependency_revision_downgrade",
                )
            if cmp_rev > 0:
                return "dependency_only_release"
            return "same_engine_dependency_repair" if needs_dep_change else "already_current"
        return "dependency_only_release"
    if release_kind == "dependency-only":
        return "dependency_only_release"
    return "same_engine_dependency_repair" if needs_dep_change else "already_current"


def plan_dependency_update(
    installed_inventory: dict[str, str],
    selected: dict[str, Any],
    *,
    target_version: str,
    release_kind: str = "full",
    dependency_revision: str | None = None,
    installed_release_kind: str | None = None,
    installed_dependency_revision: str | None = None,
) -> dict[str, Any]:
    """Compare installed versions and dependency revision against the verified target set."""
    installed_engine = installed_inventory.get(canonical_name(PRIMARY_PACKAGE_NAME))
    if release_kind == "dependency-only" and installed_engine != target_version:
        raise DependencyUpdateError(
            f"Dependency-only release targets engine {target_version!r}, but installed engine is {installed_engine!r}",
            code="invalid_release_kind",
        )
    missing: dict[str, str] = {}
    drifted: dict[str, dict[str, str]] = {}
    matching: dict[str, str] = {}
    for pkg, spec in selected["packages"].items():
        expected = spec["version"]
        actual = installed_inventory.get(pkg)
        if actual is None:
            missing[pkg] = expected
        elif actual != expected:
            drifted[pkg] = {"installed": actual, "expected": expected}
        else:
            matching[pkg] = actual
    needs_dep_change = bool(missing or drifted)
    if installed_engine != target_version:
        action = "engine_and_dependency_update"
    else:
        action = _same_version_action(
            target_version=target_version, release_kind=release_kind,
            dependency_revision=dependency_revision,
            installed_release_kind=installed_release_kind,
            installed_dependency_revision=installed_dependency_revision,
            needs_dep_change=needs_dep_change,
        )
    return {
        "action": action, "needs_change": action != "already_current",
        "installed_engine": installed_engine, "target_engine": target_version,
        "release_kind": release_kind, "dependency_revision": dependency_revision,
        "installed_release_kind": installed_release_kind,
        "installed_dependency_revision": installed_dependency_revision,
        "missing": missing, "drifted": drifted, "matching": matching,
        "target_count": len(selected["packages"]),
    }


def _version_in_spec(
    version_str: str | None, spec: Any, version_cls: Any, invalid_cls: Any, *, label: str,
) -> bool:
    if not version_str:
        return False
    try:
        return version_cls(version_str) in spec
    except invalid_cls as exc:
        raise DependencyUpdateError(f"Invalid version for {label}: {exc}", code="support_decision_required") from exc


def assess_advisories_against_env(
    advisories: list[dict[str, Any]],
    verified_release: dict[str, Any],
    *,
    installed_inventory: dict[str, str],
    python_version: str,
    platform_id: str,
    extras: tuple[str, ...] | list[str] = ("core",),
    support_decisions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate advisories against installed packages and all supported Python markers + extras."""
    _, _, _, _, (Version, InvalidVersion) = _packaging_imports()
    parsed_advisories = _normalize_advisories(advisories)
    selected = select_target_packages(verified_release, python_version=python_version, platform_id=platform_id, extras=extras)
    per_py_selected = {
        py: select_target_packages(verified_release, python_version=py, platform_id=platform_id, extras=extras)["packages"]
        for py in SUPPORTED_PYTHONS
    }
    decision_index = {
        (canonical_name(str(d.get("package", ""))), str(d.get("python", "")), str(d.get("advisory_id", ""))): d
        for d in (support_decisions or [])
        if isinstance(d, dict) and d.get("support_narrowed") is False and str(d.get("decision") or "").strip()
    }
    findings: list[dict[str, Any]] = []
    for adv in parsed_advisories:
        pkg, spec = adv["package"], adv["affected_spec"]
        fixed_ver, fixed_py = adv["fixed_version"], adv["fixed_py"]
        inst_ver = installed_inventory.get(pkg)
        target_ver = (selected["packages"].get(pkg) or {}).get("version")
        per_python: dict[str, dict[str, Any]] = {}
        blocked_pythons: list[str] = []
        for py in SUPPORTED_PYTHONS:
            pin = per_py_selected[py].get(pkg)
            ver_str = pin["version"] if pin else None
            affected = _version_in_spec(ver_str, spec, Version, InvalidVersion, label=f"{pkg} on Python {py}")
            fix_ok = bool(fixed_ver and (fixed_py is None or Version(f"{py}.0") in fixed_py))
            if affected and not fix_ok:
                blocked_pythons.append(py)
            per_python[py] = {
                "version": ver_str,
                "affected": affected,
                "fix_compatible": fix_ok,
                "cowork_cp310": py == COWORK_VM_PYTHON,
                "support_decision_recorded": (pkg, py, adv["id"]) in decision_index,
                "support_narrowed": False,
            }
        inst_affected = _version_in_spec(inst_ver, spec, Version, InvalidVersion, label=f"installed {pkg}")
        target_affected = _version_in_spec(target_ver, spec, Version, InvalidVersion, label=f"target {pkg}")
        findings.append({
            "id": adv["id"],
            "package": pkg,
            "installed_version": inst_ver,
            "installed_affected": inst_affected,
            "target_version": target_ver,
            "target_affected": target_affected,
            "fixed_version": fixed_ver,
            "fixed_requires_python": adv["fixed_py_str"],
            "per_python": per_python,
            "blocked_pythons": blocked_pythons,
            "support_decision_required": any(
                not per_python[py]["support_decision_recorded"] for py in blocked_pythons
            ),
            "python_310_visible": COWORK_VM_PYTHON in per_python,
            "support_narrowed": False,
        })
    return {
        "python": python_version,
        "platform": platform_id,
        "extras": list(selected["extras"]),
        "supported_pythons": list(SUPPORTED_PYTHONS),
        "findings": findings,
    }


def _scan_wheelhouse(wheelhouse_dir: Path) -> dict[tuple[str, str], list[Path]]:
    if wheelhouse_dir.is_symlink() or not wheelhouse_dir.is_dir():
        raise DependencyUpdateError(
            f"Offline wheelhouse directory is missing or symlinked: {wheelhouse_dir}",
            code="offline_missing_artifact",
        )
    by_pkg_ver: dict[tuple[str, str], list[Path]] = {}
    for entry in sorted(wheelhouse_dir.iterdir()):
        if not entry.name.endswith(".whl"):
            continue
        if entry.is_symlink():
            raise DependencyUpdateError(f"Refusing symlinked wheel in wheelhouse: {entry.name}", code="bad_dependency_hash")
        parsed = parse_wheel_info(entry.name)
        if parsed is not None:
            by_pkg_ver.setdefault((parsed[0], parsed[1]), []).append(entry)
    return by_pkg_ver


def _verify_candidate_wheel(
    cand: Path,
    *,
    pkg: str,
    version: str,
    allowed_hashes: set[str],
    dest_dir: Path | None,
) -> tuple[Path, list[Any], set[str]] | None:
    dest = (dest_dir / cand.name) if dest_dir is not None else None
    try:
        with open_verified_zip(
            cand, allowed_sha256s=allowed_hashes, dest_path=dest,
            max_bytes=MAX_DEP_WHEEL_BYTES, hash_code="bad_dependency_hash",
        ) as (zf, _, _):
            try:
                reqs, prov_extras = extract_wheel_metadata(
                    zf, expected_name=pkg, expected_version=version, mismatch_code="bad_dependency_hash",
                )
            except DependencyUpdateError:
                raise
            except (zipfile.BadZipFile, OSError, ValueError) as exc:
                raise DependencyUpdateError(
                    f"Corrupt dependency wheel {cand.name}: {exc}", code="bad_dependency_hash",
                ) from exc
    except DependencyUpdateError as exc:
        if exc.code == "bad_dependency_hash" and str(exc).startswith("Wheel digest mismatch"):
            return None
        raise
    return (dest if dest is not None else cand), reqs, prov_extras


def verify_wheelhouse_artifacts(
    wheelhouse_dir: Path,
    packages: dict[str, dict[str, Any]],
    *,
    python_version: str,
    platform_id: str,
    primary_wheel: Path | None = None,
    primary_version: str | None = None,
    primary_wheel_sha256: str | None = None,
    extras: tuple[str, ...] | list[str] = ("core",),
    dest_dir: Path | None = None,
) -> dict[str, list[Path]]:
    """Verify runtime-compatible wheels exist locally, match SHA-256, and satisfy real METADATA closure.

    When ``dest_dir`` is supplied, verified wheel bytes are written there on the same single read
    used to hash and inspect them (no hash-then-reopen TOCTOU).
    """
    if python_version not in SUPPORTED_PYTHONS:
        raise DependencyUpdateError(f"Unsupported Python interpreter: {python_version}", code="unsupported_python")
    if platform_id not in PLATFORM_BY_ID:
        raise DependencyUpdateError(f"Unsupported platform: {platform_id}", code="unsupported_platform")
    by_pkg_ver = _scan_wheelhouse(wheelhouse_dir)
    if dest_dir is not None:
        dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    verified: dict[str, list[Path]] = {}
    wheel_dists: dict[str, dict[str, Any]] = {}
    for pkg, spec in sorted(packages.items()):
        candidates = by_pkg_ver.get((pkg, spec["version"])) or []
        compatible = [c for c in candidates if wheel_compatible_with_target(c.name, python_version, platform_id)]
        if not compatible:
            raise DependencyUpdateError(
                f"Missing runtime-compatible wheel for {pkg}=={spec['version']} on py{python_version}/{platform_id}",
                code="missing_wheel",
            )
        allowed_hashes = set(spec["hashes"])
        matched: list[Path] = []
        for cand in compatible:
            checked = _verify_candidate_wheel(
                cand, pkg=pkg, version=spec["version"], allowed_hashes=allowed_hashes, dest_dir=dest_dir,
            )
            if checked is None:
                continue
            out_path, reqs, prov_extras = checked
            matched.append(out_path)
            wheel_dists.setdefault(
                pkg, {"name": pkg, "version": spec["version"], "requires_dist": reqs, "provides_extras": prov_extras},
            )
        if not matched:
            raise DependencyUpdateError(
                f"Wheel hash mismatch for {pkg}=={spec['version']} in wheelhouse",
                code="bad_dependency_hash",
            )
        verified[pkg] = matched
    if primary_wheel is not None and primary_version is not None:
        with open_verified_zip(primary_wheel, expected_sha256=primary_wheel_sha256) as (zf, _, _):
            try:
                p_reqs, p_extras = extract_wheel_metadata(
                    zf, expected_name=PRIMARY_PACKAGE_NAME, expected_version=primary_version,
                )
            except DependencyUpdateError:
                raise
            except (zipfile.BadZipFile, OSError, ValueError) as exc:
                raise DependencyUpdateError(f"Corrupt primary wheel: {exc}", code="bad_wheel_hash") from exc
        wheel_dists[canonical_name(PRIMARY_PACKAGE_NAME)] = {
            "name": PRIMARY_PACKAGE_NAME, "version": primary_version, "requires_dist": p_reqs, "provides_extras": p_extras,
        }
        verify_real_dependency_closure(
            wheel_dists,
            python_version=python_version,
            platform_id=platform_id,
            extras=extras,
            expected_packages=packages,
            strict_no_extras=True,
        )
    return verified


def check_guide_read(
    brain_bin: Path | None,
    run: Runner,
    *,
    skill: str = DEFAULT_GUIDE_SKILL,
) -> dict[str, Any]:
    """Verify the engine can read an installed skill guide (never accepts release-supplied env)."""
    if brain_bin is None or not Path(brain_bin).exists():
        return {"ok": False, "skill": skill, "reason": "no engine binary on disk"}
    safe_skill = validate_safe_id(skill, "guide_skill")
    try:
        proc = run([str(brain_bin), "skill-guide", safe_skill], timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "skill": safe_skill, "reason": f"guide read error: {type(exc).__name__}"}
    text = (proc.stdout or "").strip()
    if proc.returncode != 0 or not text:
        err = (proc.stderr or "").strip()[:200]
        return {"ok": False, "skill": safe_skill, "reason": f"guide read failed (exit {proc.returncode}): {err}"}
    return {
        "ok": True,
        "skill": safe_skill,
        "bytes": len(proc.stdout.encode("utf-8")),
        "sha256": hashlib.sha256(proc.stdout.encode("utf-8")).hexdigest(),
    }
