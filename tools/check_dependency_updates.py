#!/usr/bin/env python3
"""Multi-target release dependency inventory, verification, and advisory triage.

Keeps ``requirements.lock`` compatible with the single-interpreter supply-chain
gate while producing a separate, Ed25519-signed, hash-complete dependency
manifest across every supported Python, platform, architecture, and extra.
"""
from __future__ import annotations

import argparse
from collections import deque
import hashlib
import hmac
import importlib.metadata
import json
from pathlib import Path
import sys
from typing import Any
import zipfile

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools._dependency_lock import (  # noqa: E402
    BINDING_FILENAME as BINDING_FILENAME,
    BINDING_PUBKEY_FILENAME as BINDING_PUBKEY_FILENAME,
    LOCK_EXTRAS as LOCK_EXTRAS,
    MANIFEST_FILENAME as MANIFEST_FILENAME,
    MANIFEST_PUBKEY_FILENAME as MANIFEST_PUBKEY_FILENAME,
    MANIFEST_WHEEL_PATH as MANIFEST_WHEEL_PATH,
    NON_RUNTIME_EXTRAS as NON_RUNTIME_EXTRAS,
    PLATFORM_BY_ID as PLATFORM_BY_ID,
    PRIMARY_PACKAGE_NAME as PRIMARY_PACKAGE_NAME,
    REQUIRED_REVIEW_GATES as REQUIRED_REVIEW_GATES,
    SUPPORTED_PLATFORMS as SUPPORTED_PLATFORMS,
    SUPPORTED_PYTHONS as SUPPORTED_PYTHONS,
    ManifestError as ManifestError,
    _HEX64_RE as _HEX64_RE,
    _SHA256_RE as _SHA256_RE,
    _canonical_req_str as _canonical_req_str,
    _constraints_from_manifest as _constraints_from_manifest,
    _expected_direct_requirements as _expected_direct_requirements,
    _extract_lock_hashes as _extract_lock_hashes,
    _extract_target_closure as _extract_target_closure,
    _extract_wheel_metadata as _extract_wheel_metadata,
    _format_env_marker as _format_env_marker,
    _inject_uv_config as _inject_uv_config,
    _marker_env as _marker_env,
    _parse_strict_version as _parse_strict_version,
    _resolve_lock_graph as _resolve_lock_graph,
    _select_lock_package as _select_lock_package,
    _wheel_compatible_with_target as _wheel_compatible_with_target,
    _wheel_direct_requirements as _wheel_direct_requirements,
    canonical_json_bytes as canonical_json_bytes,
    declared_runtime_extras as declared_runtime_extras,
    load_pyproject as load_pyproject,
    parse_compiled_requirements as parse_compiled_requirements,
    parse_requirements_lock as parse_requirements_lock,
    sha256_file as sha256_file,
    target_key as target_key,
    verify_requirements_lock as verify_requirements_lock,
)


def sign_manifest(manifest: dict[str, Any], *, signer: Ed25519PrivateKey | None = None) -> dict[str, Any]:
    key = signer or Ed25519PrivateKey.generate()
    pub_hex = key.public_key().public_bytes_raw().hex()
    sig_hex = key.sign(canonical_json_bytes(manifest)).hex()
    return {"manifest": manifest, "public_key": pub_hex, "signature": sig_hex}


def build_unsigned_dependency_manifest(
    pyproject_path: Path,
    *,
    extras: tuple[str, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve the complete supported matrix into an unsigned manifest plus its authoritative lock graph."""
    data = load_pyproject(pyproject_path)
    version = str(data.get("project", {}).get("version") or "").strip()
    if not version:
        raise ManifestError("pyproject.toml missing project.version")
    chosen_extras = extras or declared_runtime_extras(pyproject_path)
    resolved_lock = _resolve_lock_graph(pyproject_path)

    targets: dict[str, dict[str, Any]] = {}
    for py in SUPPORTED_PYTHONS:
        for plat in SUPPORTED_PLATFORMS:
            pid = plat["id"]
            for extra in chosen_extras:
                pkgs = _extract_target_closure(resolved_lock, py, pid, extra)
                direct_reqs = [_canonical_req_str(r) for r in _expected_direct_requirements(data, py, pid, extra)]
                targets[target_key(py, pid, extra)] = {
                    "python": py, "platform": pid, "os": plat["os"], "arch": plat["arch"],
                    "extra": extra, "direct_requirements": direct_reqs, "packages": pkgs,
                }

    manifest = {
        "format": 1,
        "primary_package": {"name": PRIMARY_PACKAGE_NAME, "version": version, "excluded_from_transitive": True},
        "matrix": {"pythons": list(SUPPORTED_PYTHONS), "platforms": [p["id"] for p in SUPPORTED_PLATFORMS], "extras": list(chosen_extras)},
        "targets": targets,
    }
    return manifest, resolved_lock


def build_dependency_manifest(
    pyproject_path: Path,
    *,
    extras: tuple[str, ...] | None = None,
    signer: Ed25519PrivateKey | None = None,
) -> dict[str, Any]:
    """Resolve the complete supported matrix into a signed, hash-complete release manifest."""
    manifest, resolved_lock = build_unsigned_dependency_manifest(pyproject_path, extras=extras)
    version = str(manifest["primary_package"]["version"])
    record = sign_manifest(manifest, signer=signer)
    _verify_manifest_record_with_lock(
        record, version, trusted_public_key=record["public_key"],
        pyproject_path=pyproject_path, lock_data=resolved_lock,
    )
    return record


def _verify_ed25519_envelope(record: dict[str, Any], *, payload_key: str, label: str, trusted_public_key: str) -> dict[str, Any]:
    if not isinstance(trusted_public_key, str) or not _HEX64_RE.fullmatch(trusted_public_key):
        raise ManifestError("Missing or malformed trusted_public_key")
    if not isinstance(record, dict):
        raise ManifestError(f"{label} record must be a JSON object")
    rec_pub = record.get("public_key")
    if not isinstance(rec_pub, str) or not hmac.compare_digest(rec_pub, trusted_public_key):
        raise ManifestError(f"{label} public key does not match trusted release key")
    try:
        payload = record[payload_key]
        pub_bytes = bytes.fromhex(trusted_public_key)
        sig_bytes = bytes.fromhex(record["signature"])
        if len(pub_bytes) != 32 or len(sig_bytes) != 64 or not isinstance(payload, dict):
            raise ManifestError(f"Malformed {label.lower()} signature envelope")
        Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, canonical_json_bytes(payload))
    except (InvalidSignature, KeyError, TypeError, ValueError) as exc:
        raise ManifestError(f"Invalid {label.lower()} signature") from exc
    return payload


def _verify_signature(record: dict[str, Any], *, trusted_public_key: str) -> dict[str, Any]:
    return _verify_ed25519_envelope(record, payload_key="manifest", label="Manifest", trusted_public_key=trusted_public_key)


def _verify_primary(manifest: dict[str, Any], version: str) -> None:
    if manifest.get("format") != 1:
        raise ManifestError("Unsupported dependency manifest format")
    primary = manifest.get("primary_package")
    if not isinstance(primary, dict):
        raise ManifestError("Missing primary_package header")
    if primary.get("name") != PRIMARY_PACKAGE_NAME or primary.get("version") != version:
        raise ManifestError("Primary package name or version mismatch")
    if primary.get("excluded_from_transitive") is not True:
        raise ManifestError("Primary package must be explicitly separated from transitive dependencies")
    if "sha256" in primary:
        raise ManifestError("Primary package header must not carry a self-referential wheel digest")


def _verify_matrix(
    manifest: dict[str, Any],
    pyproject_data: dict[str, Any] | None,
    wheel_extras: set[str] | None = None,
) -> list[str]:
    matrix = manifest.get("matrix")
    if not isinstance(matrix, dict):
        raise ManifestError("Missing matrix declaration")
    if set(matrix.get("pythons") or []) != set(SUPPORTED_PYTHONS):
        raise ManifestError("Manifest matrix does not cover all supported Python versions")
    if set(matrix.get("platforms") or []) != set(PLATFORM_BY_ID):
        raise ManifestError("Manifest matrix does not cover all supported platforms")
    extras = matrix.get("extras")
    if not isinstance(extras, list) or "core" not in extras or len(extras) != len(set(extras)):
        raise ManifestError("Manifest extras list is invalid or missing core")
    if pyproject_data is not None:
        opt = pyproject_data.get("project", {}).get("optional-dependencies", {})
        expected_extras = {"core"} | {k for k in opt if k not in NON_RUNTIME_EXTRAS}
        if not expected_extras <= set(extras):
            missing = sorted(expected_extras - set(extras))
            raise ManifestError(f"Manifest missing declared extras: {missing}")
    if wheel_extras is not None:
        expected_wheel_extras = {"core"} | {k for k in wheel_extras if k not in NON_RUNTIME_EXTRAS}
        if not expected_wheel_extras <= set(extras):
            missing = sorted(expected_wheel_extras - set(extras))
            raise ManifestError(f"Manifest missing wheel-declared runtime extras: {missing}")
    return list(extras)


def _parse_manifest_requirement(raw_req: Any, label: str) -> Requirement:
    if not isinstance(raw_req, str) or ";" in raw_req:
        raise ManifestError(f"{label}: invalid or marker-bearing requirement {raw_req!r}")
    try:
        req = Requirement(raw_req)
    except InvalidRequirement as exc:
        raise ManifestError(f"{label}: malformed requirement {raw_req!r}") from exc
    if req.marker is not None:
        raise ManifestError(f"{label}: ambiguous marker not allowed on {raw_req!r}")
    return req


def _verify_package_entry(key: str, raw_name: Any, spec: Any, primary_canon: str, parsed_versions: dict[str, Version]) -> tuple[str, Version, list[Requirement]]:
    if not isinstance(raw_name, str) or ";" in raw_name or not isinstance(spec, dict):
        raise ManifestError(f"Target {key}: invalid or marker-bearing package key {raw_name!r}")
    if "marker" in spec or "markers" in spec:
        raise ManifestError(f"Target {key}: ambiguous marker field on {raw_name}")
    canon = canonicalize_name(raw_name)
    if canon == primary_canon:
        raise ManifestError(f"Target {key}: primary wheel {PRIMARY_PACKAGE_NAME} must not appear in transitive packages")
    if canon != raw_name or canon in parsed_versions:
        raise ManifestError(f"Target {key}: non-canonical or duplicate package name {raw_name!r}")
    ver = _parse_strict_version(spec.get("version"), f"Target {key}: {raw_name}")
    hashes = spec.get("hashes")
    if not isinstance(hashes, list) or not hashes or len(hashes) != len(set(hashes)):
        raise ManifestError(f"Target {key}: empty or duplicate hash table for {raw_name}")
    if not all(isinstance(h, str) and _SHA256_RE.fullmatch(h) for h in hashes):
        raise ManifestError(f"Target {key}: malformed SHA-256 hash for {raw_name}")
    reqs = spec.get("requires")
    if not isinstance(reqs, list) or len(reqs) != len(set(reqs)):
        raise ManifestError(f"Target {key}: missing or duplicate requires list for {raw_name}")
    parsed_reqs = [_parse_manifest_requirement(r, f"Target {key}: {raw_name}.requires") for r in reqs]
    return canon, ver, parsed_reqs


def _check_reachability(key: str, seeds: list[str], parsed_versions: dict[str, Version], parsed_requires: dict[str, list[Requirement]]) -> None:
    reachable = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        cur = queue.popleft()
        for req in parsed_requires.get(cur, []):
            child = canonicalize_name(req.name)
            if child not in reachable:
                reachable.add(child)
                queue.append(child)
    unreachable = sorted(set(parsed_versions) - reachable)
    if unreachable:
        raise ManifestError(f"Target {key}: unreferenced packages not reachable from direct_requirements: {unreachable[:5]}")


def _verify_requirement_closure(key: str, direct_reqs: list[Requirement], parsed_versions: dict[str, Version], parsed_requires: dict[str, list[Requirement]]) -> None:
    seeds: list[str] = []
    for req in direct_reqs:
        dep_name = canonicalize_name(req.name)
        if dep_name not in parsed_versions:
            raise ManifestError(f"Target {key}: unresolved direct dependency {dep_name}")
        if parsed_versions[dep_name] not in req.specifier:
            raise ManifestError(f"Target {key}: direct dependency {dep_name}=={parsed_versions[dep_name]} violates {req}")
        seeds.append(dep_name)
    for parent, reqs in parsed_requires.items():
        for req in reqs:
            child = canonicalize_name(req.name)
            if not str(req.specifier):
                raise ManifestError(f"Target {key}: transitive requirement {req} on {parent} is missing a version constraint")
            if child not in parsed_versions:
                raise ManifestError(f"Target {key}: unresolved transitive dependency {child} required by {parent}")
            if parsed_versions[child] not in req.specifier:
                raise ManifestError(f"Target {key}: transitive dependency {child}=={parsed_versions[child]} violates {req} (required by {parent})")
    _check_reachability(key, seeds, parsed_versions, parsed_requires)


def _verify_target_packages(key: str, entry: dict[str, Any], expected_direct: list[Requirement] | None) -> None:
    packages = entry.get("packages")
    if not isinstance(packages, dict) or not packages:
        raise ManifestError(f"Target {key} has an empty package table")

    parsed_versions: dict[str, Version] = {}
    parsed_requires: dict[str, list[Requirement]] = {}
    primary_canon = canonicalize_name(PRIMARY_PACKAGE_NAME)
    for raw_name, spec in packages.items():
        canon, ver, reqs = _verify_package_entry(key, raw_name, spec, primary_canon, parsed_versions)
        parsed_versions[canon] = ver
        parsed_requires[canon] = reqs

    raw_direct = entry.get("direct_requirements")
    if not isinstance(raw_direct, list) or not raw_direct:
        raise ManifestError(f"Target {key}: missing direct_requirements declaration")
    declared_direct = [_parse_manifest_requirement(r, f"Target {key}: direct_requirements") for r in raw_direct]

    if expected_direct is not None:
        expected_set = {_canonical_req_str(r) for r in expected_direct}
        declared_set = {_canonical_req_str(r) for r in declared_direct}
        if expected_set != declared_set:
            missing = sorted(expected_set - declared_set)
            extra_reqs = sorted(declared_set - expected_set)
            raise ManifestError(f"Target {key}: direct_requirements mismatch (missing={missing}, extra={extra_reqs})")
        direct_to_check = expected_direct
    else:
        direct_to_check = declared_direct

    _verify_requirement_closure(key, direct_to_check, parsed_versions, parsed_requires)


def _verify_target_against_lock(
    key: str,
    packages: dict[str, dict[str, Any]],
    lock_data: dict[str, Any],
    py: str,
    pid: str,
    ex: str,
) -> None:
    expected = _extract_target_closure(lock_data, py, pid, ex)
    if set(packages) != set(expected):
        missing = sorted(set(expected) - set(packages))
        extra = sorted(set(packages) - set(expected))
        raise ManifestError(f"Target {key}: transitive closure mismatch vs lock graph (missing={missing[:5]}, unexpected={extra[:5]})")
    for name, exp_spec in expected.items():
        got = packages[name]
        if got["version"] != exp_spec["version"]:
            raise ManifestError(f"Target {key}: version mismatch for {name} (got {got['version']}, expected {exp_spec['version']})")
        if sorted(got["requires"]) != sorted(exp_spec["requires"]):
            raise ManifestError(f"Target {key}: transitive requires mismatch for {name} (got {got['requires']}, expected {exp_spec['requires']})")
        if sorted(got["hashes"]) != sorted(exp_spec["hashes"]):
            raise ManifestError(f"Target {key}: hash set mismatch for {name} against lock graph")


def _verify_cross_extra_consistency(targets: dict[str, dict[str, Any]], extras: list[str]) -> None:
    for py in SUPPORTED_PYTHONS:
        for pid in PLATFORM_BY_ID:
            core_pkgs = targets[target_key(py, pid, "core")]["packages"]
            for ex in extras:
                if ex == "core":
                    continue
                ex_key = target_key(py, pid, ex)
                ex_pkgs = targets[ex_key]["packages"]
                for name, core_spec in core_pkgs.items():
                    if name not in ex_pkgs:
                        raise ManifestError(f"Target {ex_key}: missing core dependency {name}")
                    if ex_pkgs[name]["version"] == core_spec["version"] and not set(core_spec["requires"]) <= set(ex_pkgs[name]["requires"]):
                        raise ManifestError(f"Target {ex_key}: transitive requires for {name} dropped core requirements")


def _verify_manifest_structure(
    record: dict[str, Any],
    version: str,
    *,
    trusted_public_key: str,
    pyproject_path: Path | None = None,
    wheel_path: Path | None = None,
) -> dict[str, Any]:
    """Offline structural, signature, and metadata verification (no resolver invocation)."""
    manifest = _verify_signature(record, trusted_public_key=trusted_public_key)
    _verify_primary(manifest, version)
    pyproject_data = load_pyproject(pyproject_path) if pyproject_path is not None else None
    wheel_reqs: list[Requirement] | None = None
    wheel_extras: set[str] | None = None
    if wheel_path is not None:
        with zipfile.ZipFile(wheel_path) as zf:
            wheel_reqs, wheel_extras = _extract_wheel_metadata(zf, version)
    extras = _verify_matrix(manifest, pyproject_data, wheel_extras=wheel_extras)
    targets = manifest.get("targets")
    if not isinstance(targets, dict):
        raise ManifestError("Missing targets mapping")
    expected_keys = {target_key(py, pid, ex) for py in SUPPORTED_PYTHONS for pid in PLATFORM_BY_ID for ex in extras}
    if set(targets.keys()) != expected_keys:
        missing = sorted(expected_keys - set(targets.keys()))
        extra_keys = sorted(set(targets.keys()) - expected_keys)
        raise ManifestError(f"Target matrix mismatch (missing={missing[:5]}, unexpected={extra_keys[:5]})")
    for py in SUPPORTED_PYTHONS:
        for pid, pinfo in PLATFORM_BY_ID.items():
            for ex in extras:
                key = target_key(py, pid, ex)
                entry = targets[key]
                if not isinstance(entry, dict) or entry.get("python") != py or entry.get("platform") != pid or entry.get("extra") != ex:
                    raise ManifestError(f"Target {key}: metadata does not match key")
                if entry.get("os") != pinfo["os"] or entry.get("arch") != pinfo["arch"]:
                    raise ManifestError(f"Target {key}: os/arch mismatch")
                expected_direct: list[Requirement] | None = None
                if pyproject_data is not None:
                    expected_direct = _expected_direct_requirements(pyproject_data, py, pid, ex)
                elif wheel_reqs is not None:
                    expected_direct = _wheel_direct_requirements(wheel_reqs, py, pid, ex)
                _verify_target_packages(key, entry, expected_direct)
    _verify_cross_extra_consistency(targets, extras)
    return manifest


def _verify_manifest_record_with_lock(
    record: dict[str, Any],
    version: str,
    *,
    trusted_public_key: str,
    pyproject_path: Path | None = None,
    wheel_path: Path | None = None,
    lock_data: dict[str, Any],
) -> dict[str, Any]:
    manifest = _verify_manifest_structure(
        record, version, trusted_public_key=trusted_public_key,
        pyproject_path=pyproject_path, wheel_path=wheel_path,
    )
    for key, entry in manifest["targets"].items():
        _verify_target_against_lock(
            key, entry["packages"], lock_data, entry["python"], entry["platform"], entry["extra"],
        )
    return manifest


def verify_manifest_record(
    record: dict[str, Any],
    version: str,
    *,
    trusted_public_key: str,
    pyproject_path: Path | None = None,
    wheel_path: Path | None = None,
) -> dict[str, Any]:
    """Fail-closed verification of a signed multi-target release dependency manifest.

    Requires pyproject_path (which runs independent transitive closure verification
    against the authoritative resolver) or wheel_path (offline wheel-bound verification
    for source-tree-free installer selection). Never skips closure checks when
    pyproject_path is supplied.
    """
    if pyproject_path is None and wheel_path is None:
        raise ManifestError(
            "verify_manifest_record requires pyproject_path for authoritative closure verification "
            "or wheel_path for offline wheel-bound verification"
        )
    manifest = _verify_manifest_structure(
        record, version, trusted_public_key=trusted_public_key,
        pyproject_path=pyproject_path, wheel_path=wheel_path,
    )
    if pyproject_path is not None:
        constraints = _constraints_from_manifest(manifest)
        resolved_lock = _resolve_lock_graph(pyproject_path, constraints=constraints)
        for key, entry in manifest["targets"].items():
            _verify_target_against_lock(
                key, entry["packages"], resolved_lock, entry["python"], entry["platform"], entry["extra"],
            )
    return manifest


def create_release_binding(
    wheel_path: Path,
    manifest_path: Path,
    version: str,
    *,
    signer: Ed25519PrivateKey,
    manifest_public_key: str | None = None,
) -> dict[str, Any]:
    """Bind a built primary wheel to its signed dependency manifest with an Ed25519 signature."""
    binding_pub = signer.public_key().public_bytes_raw().hex()
    manifest_pub = manifest_public_key if manifest_public_key is not None else binding_pub
    record = json.loads(manifest_path.read_text(encoding="utf-8"))
    verify_manifest_record(record, version, trusted_public_key=manifest_pub, wheel_path=wheel_path)
    with zipfile.ZipFile(wheel_path) as zf:
        _extract_wheel_metadata(zf, version)
        if MANIFEST_WHEEL_PATH not in zf.namelist():
            raise ManifestError(f"Wheel missing embedded {MANIFEST_WHEEL_PATH}")
        if zf.read(MANIFEST_WHEEL_PATH) != manifest_path.read_bytes():
            raise ManifestError("Wheel embedded dependency manifest differs from release manifest")
    payload = {
        "format": 1,
        "version": version,
        "primary_wheel": {"filename": wheel_path.name, "sha256": sha256_file(wheel_path), "size": wheel_path.stat().st_size},
        "dependency_manifest": {"filename": manifest_path.name, "sha256": sha256_file(manifest_path), "public_key": manifest_pub, "signature": record["signature"]},
    }
    return {"binding": payload, "public_key": binding_pub, "signature": signer.sign(canonical_json_bytes(payload)).hex()}


def verify_release_binding(binding_record: dict[str, Any], wheel_path: Path, manifest_record: dict[str, Any], version: str, *, trusted_public_key: str) -> str:
    """Verify the Ed25519-signed wheel-to-manifest binding against an explicit trusted public key."""
    binding = _verify_ed25519_envelope(binding_record, payload_key="binding", label="Release binding", trusted_public_key=trusted_public_key)
    if binding.get("format") != 1 or binding.get("version") != version:
        raise ManifestError("Invalid release binding header")
    pw = binding.get("primary_wheel") or {}
    dm = binding.get("dependency_manifest") or {}
    if pw.get("filename") != wheel_path.name or not _HEX64_RE.fullmatch(str(pw.get("sha256", ""))):
        raise ManifestError("Invalid primary_wheel entry in release binding")
    if sha256_file(wheel_path) != pw["sha256"] or wheel_path.stat().st_size != pw.get("size"):
        raise ManifestError("Primary wheel digest or size mismatch against release binding")
    bound_pub = dm.get("public_key")
    if not isinstance(bound_pub, str) or not _HEX64_RE.fullmatch(bound_pub):
        raise ManifestError("Release binding manifest public key is missing or malformed")
    if not isinstance(manifest_record.get("public_key"), str) or not hmac.compare_digest(bound_pub, manifest_record["public_key"]):
        raise ManifestError("Release binding manifest key does not match dependency manifest")
    if dm.get("signature") != manifest_record.get("signature"):
        raise ManifestError("Release binding signature does not match dependency manifest")
    with zipfile.ZipFile(wheel_path) as zf:
        _extract_wheel_metadata(zf, version)
        if MANIFEST_WHEEL_PATH not in zf.namelist():
            raise ManifestError(f"Wheel missing embedded {MANIFEST_WHEEL_PATH}")
        raw = zf.read(MANIFEST_WHEEL_PATH)
    if hashlib.sha256(raw).hexdigest() != dm.get("sha256"):
        raise ManifestError("Wheel embedded dependency manifest digest mismatch against release binding")
    if json.loads(raw) != manifest_record:
        raise ManifestError("Supplied dependency manifest differs from wheel embedded manifest")
    return bound_pub


def select_verified_dependencies(
    manifest_record: dict[str, Any], *, version: str, python_version: str, platform_id: str,
    extra: str = "core", wheel_path: Path, release_binding: dict[str, Any], trusted_public_key: str,
) -> dict[str, Any]:
    """Select exactly one complete, hash-verified transitive dependency set without a source tree."""
    if wheel_path is None or release_binding is None:
        raise ManifestError("Both wheel_path and release_binding are required for verified selection")
    pinned_pub = verify_release_binding(release_binding, wheel_path, manifest_record, version, trusted_public_key=trusted_public_key)
    manifest = verify_manifest_record(manifest_record, version, trusted_public_key=pinned_pub, wheel_path=wheel_path)
    if python_version not in SUPPORTED_PYTHONS:
        raise ManifestError(f"Unsupported or untested Python interpreter: {python_version}")
    if platform_id not in PLATFORM_BY_ID:
        raise ManifestError(f"Unsupported or untested platform: {platform_id}")
    key = target_key(python_version, platform_id, extra)
    if key not in manifest["targets"]:
        raise ManifestError(f"Untested or missing target combination: {key}")
    packages = manifest["targets"][key]["packages"]
    lines = [f"{n}=={s['version']} {' '.join(f'--hash={h}' for h in s['hashes'])}" for n, s in sorted(packages.items())]
    return {
        "target": key,
        "primary_package": dict(manifest["primary_package"]),
        "packages": {k: {"version": v["version"], "hashes": list(v["hashes"]), "requires": list(v["requires"])} for k, v in sorted(packages.items())},
        "requirements_text": "\n".join(lines) + "\n",
    }


def collect_installed_distributions() -> dict[str, str]:
    out: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name")
        if name:
            out[canonicalize_name(name)] = dist.version
    return out


def _version_matches(version_str: str | None, spec_str: str) -> bool:
    if not version_str:
        return False
    try:
        return Version(version_str) in SpecifierSet(spec_str)
    except (InvalidVersion, InvalidSpecifier):
        return False


def _fix_compatible_with_python(fixed_version: str | None, fixed_requires_python: str | None, python_version: str) -> bool:
    if not fixed_version:
        return False
    if not fixed_requires_python:
        return True
    try:
        return Version(f"{python_version}.0") in SpecifierSet(fixed_requires_python)
    except (InvalidVersion, InvalidSpecifier):
        return False


def evaluate_advisories(
    advisories: list[dict[str, Any]], manifest_record: dict[str, Any], *, version: str, trusted_public_key: str,
    lock_packages: dict[str, dict[str, Any]] | None = None, installed_packages: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Offline advisory triage across the manifest matrix, lockfile, and installed distributions."""
    manifest = _verify_manifest_structure(manifest_record, version, trusted_public_key=trusted_public_key)
    norm_installed = {canonicalize_name(k): v for k, v in (installed_packages or {}).items()}
    norm_lock = {canonicalize_name(k): v for k, v in (lock_packages or {}).items()}
    findings = []
    for adv in advisories:
        pkg = canonicalize_name(str(adv["package"]))
        affected_spec = str(adv["affected_spec"])
        try:
            SpecifierSet(affected_spec)
        except InvalidSpecifier as exc:
            raise ManifestError(f"Invalid advisory affected_spec {affected_spec!r}") from exc
        fixed_ver, fixed_req_py = adv.get("fixed_version"), adv.get("fixed_requires_python")
        affected, unaffected, compatible, blocked = [], [], [], []
        for key, target in sorted(manifest["targets"].items()):
            pin = target["packages"].get(pkg)
            if not pin:
                continue
            row = {"target": key, "python": target["python"], "platform": target["platform"], "extra": target["extra"], "version": pin["version"]}
            if _version_matches(pin["version"], affected_spec):
                affected.append(row)
                if _fix_compatible_with_python(fixed_ver, fixed_req_py, target["python"]):
                    compatible.append(row)
                else:
                    reason = (
                        f"fixed {pkg}=={fixed_ver} requires python {fixed_req_py}"
                        if fixed_ver and fixed_req_py
                        else f"no compatible fixed release available for {pkg} on python {target['python']}"
                    )
                    blocked.append({**row, "reason": reason, "support_narrowed": False})
            else:
                unaffected.append(row)
        lock_ver, inst_ver = norm_lock.get(pkg, {}).get("version"), norm_installed.get(pkg)
        findings.append({
            "id": str(adv["id"]), "package": pkg, "affected_spec": affected_spec,
            "fixed_version": fixed_ver, "fixed_requires_python": fixed_req_py,
            "affected_targets": affected, "unaffected_targets": unaffected,
            "compatible_fix_targets": compatible, "blocked_combinations": blocked,
            "lockfile": {"present": lock_ver is not None, "version": lock_ver, "affected": _version_matches(lock_ver, affected_spec)},
            "installed": {"present": inst_ver is not None, "version": inst_ver, "affected": _version_matches(inst_ver, affected_spec)},
        })
    return {"fetched_code": False, "version": version, "findings": findings}


def _missing_review_gates(review: dict[str, Any] | None, *, required_pythons: set[str]) -> tuple[list[str], list[str]]:
    if not isinstance(review, dict):
        return list(REQUIRED_REVIEW_GATES), sorted(required_pythons)
    missing: list[str] = []
    untested_pythons: list[str] = []
    for gate in REQUIRED_REVIEW_GATES:
        info = review.get(gate)
        if not isinstance(info, dict) or info.get("verified") is not True:
            missing.append(gate)
            if gate == "compatibility":
                untested_pythons = sorted(required_pythons)
            continue
        if gate == "compatibility":
            tested_raw = info.get("tested_pythons")
            tested = {str(p) for p in tested_raw} if isinstance(tested_raw, (list, tuple, set)) else set()
            untested_pythons = sorted(required_pythons - tested)
            if untested_pythons:
                missing.append("compatibility")
    return missing, untested_pythons


def _apply_candidate_closures(
    updated_manifest: dict[str, Any],
    compatible: list[dict[str, Any]],
    pkg: str,
    fixed_ver: str,
    lock_graph: dict[str, Any],
) -> list[str]:
    affected_keys = {row["target"] for row in compatible}
    affected_envs = {(row["python"], row["platform"]) for row in compatible}
    updated_targets: list[str] = []
    for tkey, entry in sorted(updated_manifest["targets"].items()):
        if (entry["python"], entry["platform"]) not in affected_envs:
            continue
        new_pkgs = _extract_target_closure(lock_graph, entry["python"], entry["platform"], entry["extra"])
        if tkey in affected_keys and (pkg not in new_pkgs or new_pkgs[pkg].get("version") != fixed_ver):
            raise ManifestError(f"Resolved closure for {tkey} does not pin {pkg}=={fixed_ver}")
        entry["packages"] = new_pkgs
        updated_targets.append(tkey)
    return updated_targets


def _write_candidate_report(output_dir: Path, report: dict[str, Any]) -> dict[str, Any]:
    (output_dir / "candidate-report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def create_update_candidate(
    advisory_finding: dict[str, Any],
    manifest_record: dict[str, Any],
    *,
    version: str,
    trusted_public_key: str,
    review: dict[str, Any] | None,
    output_dir: Path,
    pyproject_path: Path,
    signer: Ed25519PrivateKey | None = None,
) -> dict[str, Any]:
    """Stage a testable update candidate via the authoritative resolver without modifying production."""
    if pyproject_path is None or not Path(pyproject_path).is_file():
        raise ManifestError("create_update_candidate requires a valid pyproject_path")
    manifest = _verify_manifest_structure(
        manifest_record, version, trusted_public_key=trusted_public_key, pyproject_path=pyproject_path,
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    for required_key in ("id", "package", "affected_spec"):
        if not advisory_finding.get(required_key):
            raise ManifestError(f"Advisory input missing required field: {required_key}")

    raw_advisory = {
        "id": str(advisory_finding["id"]), "package": str(advisory_finding["package"]),
        "affected_spec": str(advisory_finding["affected_spec"]),
        "fixed_version": advisory_finding.get("fixed_version"),
        "fixed_requires_python": advisory_finding.get("fixed_requires_python"),
    }
    recomputed = evaluate_advisories([raw_advisory], manifest_record, version=version, trusted_public_key=trusted_public_key)["findings"][0]
    pkg, fixed_ver = recomputed["package"], recomputed["fixed_version"]
    blocked, affected, compatible = recomputed["blocked_combinations"], recomputed["affected_targets"], recomputed["compatible_fix_targets"]
    missing_reviews, untested_pythons = _missing_review_gates(review, required_pythons={row["python"] for row in affected})
    base_report = {
        "advisory_id": recomputed["id"], "package": pkg, "fixed_version": fixed_ver,
        "support_narrowed": False, "production_modified": False, "published": False,
    }
    if blocked:
        return _write_candidate_report(output_dir, {
            **base_report, "status": "blocked_unavailable_fix", "blocked_combinations": blocked,
            "supported_pythons_preserved": list(manifest["matrix"]["pythons"]),
            "missing_reviews": missing_reviews, "untested_pythons": untested_pythons,
        })
    if not affected:
        return _write_candidate_report(output_dir, {
            **base_report, "status": "no_affected_targets", "updated_targets": [],
            "blocked_combinations": [], "missing_reviews": [], "untested_pythons": [],
        })
    if not fixed_ver:
        raise ManifestError("Update candidate requires a valid fixed_version")
    _parse_strict_version(str(fixed_ver), f"advisory {recomputed['id']} fixed_version")
    if _version_matches(str(fixed_ver), raw_advisory["affected_spec"]):
        raise ManifestError(f"Fixed version {pkg}=={fixed_ver} still matches affected_spec {raw_advisory['affected_spec']}")

    affected_envs = {(row["python"], row["platform"]) for row in compatible}
    total_envs = len(SUPPORTED_PYTHONS) * len(PLATFORM_BY_ID)
    update_constraint = (
        f"{pkg}=={fixed_ver}"
        if len(affected_envs) == total_envs
        else f"{pkg}=={fixed_ver}; {_format_env_marker(affected_envs)}"
    )
    lock_graph = _resolve_lock_graph(pyproject_path, constraints=[update_constraint])
    updated_manifest = json.loads(json.dumps(manifest))
    updated_targets = _apply_candidate_closures(updated_manifest, compatible, pkg, str(fixed_ver), lock_graph)
    candidate_record = sign_manifest(updated_manifest, signer=signer)
    if len(updated_targets) == len(updated_manifest["targets"]):
        _verify_manifest_record_with_lock(
            candidate_record, version, trusted_public_key=candidate_record["public_key"],
            pyproject_path=pyproject_path, lock_data=lock_graph,
        )
    else:
        verify_manifest_record(
            candidate_record, version, trusted_public_key=candidate_record["public_key"],
            pyproject_path=pyproject_path,
        )

    manifest_out = output_dir / f"candidate-{MANIFEST_FILENAME}"
    manifest_out.write_text(json.dumps(candidate_record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return _write_candidate_report(output_dir, {
        **base_report, "status": "ready_for_test" if not missing_reviews else "review_required",
        "fixed_version": str(fixed_ver), "updated_targets": sorted(updated_targets),
        "blocked_combinations": [], "missing_reviews": missing_reviews, "untested_pythons": untested_pythons,
        "review": review or {}, "candidate_manifest": manifest_out.name, "candidate_public_key": candidate_record["public_key"],
    })


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Build and verify the multi-target release dependency manifest.")
    parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    parser.add_argument("--build-manifest", type=Path, help="Write signed multi-target dependency manifest JSON to this path")
    parser.add_argument("--public-key-out", type=Path, help="Write the manifest Ed25519 public key hex to this path")
    parser.add_argument("--verify-manifest", type=Path, help="Verify an existing signed dependency manifest JSON")
    parser.add_argument("--trusted-public-key", help="Pinned Ed25519 public key hex for --verify-manifest")
    parser.add_argument("--trusted-public-key-file", type=Path, help="File containing pinned Ed25519 public key hex")
    parser.add_argument("--verify-lock", type=Path, help="Verify requirements.lock pins, hashes, and transitive closure")
    parser.add_argument("--version", help="Expected brainiac-cli release version (defaults to pyproject.toml)")
    args = parser.parse_args()

    version = args.version or str(load_pyproject(args.pyproject)["project"]["version"])
    built_pub: str | None = None
    if args.verify_lock:
        pkgs = verify_requirements_lock(args.verify_lock, args.pyproject)
        print(f"lockfile verified: {args.verify_lock} ({len(pkgs)} hash-pinned packages)")
    if args.build_manifest:
        unsigned, built_lock = build_unsigned_dependency_manifest(args.pyproject)
        record = sign_manifest(unsigned)
        _verify_manifest_record_with_lock(
            record, version, trusted_public_key=record["public_key"],
            pyproject_path=args.pyproject, lock_data=built_lock,
        )
        built_pub = record["public_key"]
        args.build_manifest.parent.mkdir(parents=True, exist_ok=True)
        args.build_manifest.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if args.public_key_out:
            args.public_key_out.parent.mkdir(parents=True, exist_ok=True)
            args.public_key_out.write_text(built_pub + "\n", encoding="utf-8")
        print(f"manifest built: {args.build_manifest} ({len(record['manifest']['targets'])} targets)")
    if args.verify_manifest:
        if not args.verify_manifest.is_file():
            raise ManifestError(f"Manifest file not found: {args.verify_manifest}")
        trusted_pub = args.trusted_public_key
        if not trusted_pub and args.trusted_public_key_file:
            if not args.trusted_public_key_file.is_file():
                raise ManifestError(f"Trusted public key file not found: {args.trusted_public_key_file}")
            trusted_pub = args.trusted_public_key_file.read_text(encoding="utf-8").strip()
        trusted_pub = trusted_pub or built_pub
        if not trusted_pub:
            raise ManifestError("Standalone --verify-manifest requires --trusted-public-key or --trusted-public-key-file")
        record = json.loads(args.verify_manifest.read_text(encoding="utf-8"))
        manifest = verify_manifest_record(
            record, version, trusted_public_key=trusted_pub, pyproject_path=args.pyproject,
        )
        print(f"manifest verified: {args.verify_manifest} ({len(manifest['targets'])} targets)")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
