"""Lockfile parsing, wheel tag compatibility, and multi-target uv.lock closure extraction."""
from __future__ import annotations

from collections import deque
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]  # ty: ignore[unresolved-import]
from typing import Any
import zipfile

from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.tags import Tag
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

PRIMARY_PACKAGE_NAME = "brainiac-cli"
MANIFEST_FILENAME = "dependency-manifest.json"
MANIFEST_PUBKEY_FILENAME = "dependency-manifest.pub"
MANIFEST_WHEEL_PATH = f"brain/_assets/{MANIFEST_FILENAME}"
BINDING_FILENAME = "release-dependency-binding.json"
BINDING_PUBKEY_FILENAME = "release-dependency-binding.pub"
LOCK_EXTRAS: tuple[str, ...] = ("mcp", "ingest", "embed")

SUPPORTED_PYTHONS: tuple[str, ...] = ("3.10", "3.11", "3.12", "3.13")
SUPPORTED_PLATFORMS: tuple[dict[str, str], ...] = (
    {"id": "macos-arm64", "os": "macos", "sys_platform": "darwin", "platform_system": "Darwin", "arch": "arm64", "platform_machine": "arm64", "uv_platform": "aarch64-apple-darwin"},
    {"id": "macos-x86_64", "os": "macos", "sys_platform": "darwin", "platform_system": "Darwin", "arch": "x86_64", "platform_machine": "x86_64", "uv_platform": "x86_64-apple-darwin"},
    {"id": "linux-x86_64", "os": "linux", "sys_platform": "linux", "platform_system": "Linux", "arch": "x86_64", "platform_machine": "x86_64", "uv_platform": "x86_64-unknown-linux-gnu"},
    {"id": "linux-arm64", "os": "linux", "sys_platform": "linux", "platform_system": "Linux", "arch": "arm64", "platform_machine": "aarch64", "uv_platform": "aarch64-unknown-linux-gnu"},
    {"id": "windows-amd64", "os": "windows", "sys_platform": "win32", "platform_system": "Windows", "arch": "amd64", "platform_machine": "AMD64", "uv_platform": "x86_64-pc-windows-msvc"},
)
PLATFORM_BY_ID: dict[str, dict[str, str]] = {p["id"]: p for p in SUPPORTED_PLATFORMS}
NON_RUNTIME_EXTRAS: frozenset[str] = frozenset({"dev", "eval", "quant-tools"})
REQUIRED_REVIEW_GATES: tuple[str, ...] = ("provenance", "maintenance", "compatibility")

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_STRICT_HASH_TOKEN_RE = re.compile(r"^--hash=(sha256:[0-9a-f]{64})$")
_STRICT_PIN_TOKEN_RE = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)$")
_FORBIDDEN_VER_CHARS = frozenset(" ;<>=!~*,[]")


class ManifestError(ValueError):
    """Raised when a dependency manifest, lockfile, or binding fails validation."""


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def target_key(python_version: str, platform_id: str, extra: str) -> str:
    return f"py{python_version}:{platform_id}:{extra}"


def load_pyproject(pyproject_path: Path) -> dict[str, Any]:
    with pyproject_path.open("rb") as fh:
        return tomllib.load(fh)


def declared_runtime_extras(pyproject_path: Path) -> tuple[str, ...]:
    data = load_pyproject(pyproject_path)
    optional = data.get("project", {}).get("optional-dependencies", {})
    extras = sorted(name for name in optional if name not in NON_RUNTIME_EXTRAS)
    return ("core", *extras)


def _parse_strict_version(version_str: Any, label: str) -> Version:
    if not isinstance(version_str, str) or not version_str or any(ch in version_str for ch in _FORBIDDEN_VER_CHARS):
        raise ManifestError(f"{label}: invalid version {version_str!r}")
    try:
        return Version(version_str)
    except InvalidVersion as exc:
        raise ManifestError(f"{label}: invalid PEP 440 version {version_str!r}") from exc


def _marker_env(python_version: str, platform_id: str, *, extra: str = "") -> dict[str, str]:
    info = PLATFORM_BY_ID[platform_id]
    return {
        "implementation_name": "cpython",
        "implementation_version": f"{python_version}.0",
        "os_name": "nt" if info["sys_platform"] == "win32" else "posix",
        "platform_machine": info["platform_machine"],
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": info["platform_system"],
        "platform_version": "",
        "python_full_version": f"{python_version}.0",
        "python_version": python_version,
        "sys_platform": info["sys_platform"],
        "extra": extra,
    }


def _canonical_req_str(req: Requirement) -> str:
    name = canonicalize_name(req.name)
    extras_part = ""
    if req.extras:
        norm_extras = sorted(canonicalize_name(e) for e in req.extras)
        extras_part = f"[{','.join(norm_extras)}]"
    spec = str(req.specifier)
    return f"{name}{extras_part}{spec}"


def _direct_requirements(pyproject_data: dict[str, Any], extra: str) -> list[Requirement]:
    proj = pyproject_data.get("project", {})
    raw = list(proj.get("dependencies", []))
    if extra != "core":
        opt = proj.get("optional-dependencies", {})
        if extra not in opt:
            raise ManifestError(f"Unknown extra in pyproject.toml: {extra}")
        raw.extend(opt[extra])
    return [Requirement(item) for item in raw]


def _expected_direct_requirements(pyproject_data: dict[str, Any], python_version: str, platform_id: str, extra: str) -> list[Requirement]:
    env = _marker_env(python_version, platform_id)
    seen: dict[str, Requirement] = {}
    for req in _direct_requirements(pyproject_data, extra):
        if req.marker is None or req.marker.evaluate(env):
            canon = _canonical_req_str(req)
            seen[canon] = Requirement(canon)
    return [seen[k] for k in sorted(seen)]


def _wheel_direct_requirements(requires_dist: list[Requirement], python_version: str, platform_id: str, extra: str) -> list[Requirement]:
    env = _marker_env(python_version, platform_id, extra="" if extra == "core" else extra)
    seen: dict[str, Requirement] = {}
    for req in requires_dist:
        if req.marker is None or req.marker.evaluate(env):
            canon = _canonical_req_str(req)
            seen[canon] = Requirement(canon)
    return [seen[k] for k in sorted(seen)]


def _extract_wheel_metadata(zf: zipfile.ZipFile, version: str) -> tuple[list[Requirement], set[str]]:
    meta_names = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
    if len(meta_names) != 1:
        raise ManifestError("Wheel must contain exactly one dist-info/METADATA file")
    lines = zf.read(meta_names[0]).decode("utf-8", errors="strict").splitlines()
    name_val: str | None = None
    ver_val: str | None = None
    requires_dist: list[Requirement] = []
    provides_extras: set[str] = set()
    for line in lines:
        if not line.strip():
            break
        if line.startswith("Name:") and name_val is None:
            name_val = line.split(":", 1)[1].strip()
        elif line.startswith("Version:") and ver_val is None:
            ver_val = line.split(":", 1)[1].strip()
        elif line.startswith("Provides-Extra:"):
            extra_val = line.split(":", 1)[1].strip()
            if extra_val:
                provides_extras.add(canonicalize_name(extra_val))
        elif line.startswith("Requires-Dist:"):
            req_text = line.split(":", 1)[1].strip()
            try:
                requires_dist.append(Requirement(req_text))
            except InvalidRequirement as exc:
                raise ManifestError(f"Wheel METADATA has invalid Requires-Dist: {req_text!r}") from exc
    if canonicalize_name(name_val or "") != canonicalize_name(PRIMARY_PACKAGE_NAME) or ver_val != version:
        raise ManifestError(f"Wheel metadata mismatch: got {name_val}=={ver_val}, expected {PRIMARY_PACKAGE_NAME}=={version}")
    return requires_dist, provides_extras


def _parse_hash_tokens(tokens: list[str], *, source_label: str, pkg_name: str) -> list[str]:
    hashes: list[str] = []
    for tok in tokens:
        match = _STRICT_HASH_TOKEN_RE.fullmatch(tok)
        if not match:
            raise ManifestError(f"{source_label}: invalid hash or unexpected token {tok!r} for {pkg_name}")
        hashes.append(match.group(1))
    return hashes


def _parse_pin_tokens(tokens: list[str], packages: dict[str, dict[str, Any]], *, source_label: str) -> str:
    pin_match = _STRICT_PIN_TOKEN_RE.fullmatch(tokens[0])
    if not pin_match:
        raise ManifestError(f"{source_label}: expected exact pin (pkg==ver), got: {tokens[0]}")
    name = canonicalize_name(pin_match.group(1))
    version = pin_match.group(2)
    _parse_strict_version(version, f"{source_label}: {name}")
    if name in packages:
        raise ManifestError(f"{source_label}: duplicate package pin: {name}")
    inline_hashes = _parse_hash_tokens(tokens[1:], source_label=source_label, pkg_name=name)
    packages[name] = {"version": version, "hashes": inline_hashes}
    return name


def parse_compiled_requirements(text: str, *, source_label: str = "requirements") -> dict[str, dict[str, Any]]:
    """Parse hash-pinned requirement text; reject ambiguous markers, wildcards, and malformed hashes."""
    packages: dict[str, dict[str, Any]] = {}
    current_name: str | None = None

    for raw_line in text.splitlines():
        code = raw_line.partition("#")[0].strip()
        if not code:
            continue
        if ";" in code:
            raise ManifestError(f"{source_label}: ambiguous environment marker not allowed: {code}")
        tokens = (code[:-1].rstrip() if code.endswith("\\") else code).split()
        if not tokens:
            continue

        if tokens[0].startswith("--hash="):
            if current_name is None:
                raise ManifestError(f"{source_label}: stray hash line without package")
            packages[current_name]["hashes"].extend(
                _parse_hash_tokens(tokens, source_label=source_label, pkg_name=current_name)
            )
            continue

        current_name = _parse_pin_tokens(tokens, packages, source_label=source_label)

    if not packages:
        raise ManifestError(f"{source_label}: no pinned packages found")
    for name, entry in packages.items():
        hashes = sorted(set(entry["hashes"]))
        if not hashes:
            raise ManifestError(f"{source_label}: empty hash table for {name}=={entry['version']}")
        entry["hashes"] = hashes
    return packages


def parse_requirements_lock(lock_path: Path) -> dict[str, dict[str, Any]]:
    return parse_compiled_requirements(lock_path.read_text(encoding="utf-8"), source_label=lock_path.name)


def _check_lock_env_coverage(
    pkgs: dict[str, dict[str, Any]],
    data: dict[str, Any],
    py: str,
    pid: str,
    check_extras: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    missing: list[str] = []
    violations: list[str] = []
    for ex in check_extras:
        for req in _expected_direct_requirements(data, py, pid, ex):
            dep_name = canonicalize_name(req.name)
            if dep_name not in pkgs:
                if dep_name not in missing:
                    missing.append(dep_name)
            elif Version(pkgs[dep_name]["version"]) not in req.specifier:
                violations.append(f"{dep_name}=={pkgs[dep_name]['version']} violates {req}")
    return missing, violations


def _compile_requirements_lock(
    pkgs: dict[str, dict[str, Any]],
    pyproject_path: Path,
    *,
    extras: tuple[str, ...],
    python_version: str,
    uv_platform: str,
) -> dict[str, dict[str, Any]]:
    uv = shutil.which("uv")
    if not uv:
        raise ManifestError("uv is required to verify requirements.lock transitive closure")
    with tempfile.TemporaryDirectory(prefix="lock-verify-") as tmp:
        out = Path(tmp) / "requirements.check.lock"
        # Seed version pins ONLY (never copy --hash= tokens from lock_path), so uv
        # preserves the pinned versions while recomputing authoritative SHA-256 hashes.
        pin_seed = "".join(f"{name}=={entry['version']}\n" for name, entry in sorted(pkgs.items()))
        out.write_text(pin_seed, encoding="utf-8")
        cmd = [uv, "pip", "compile", str(pyproject_path)]
        for ex in extras:
            cmd.extend(["--extra", ex])
        cmd.extend([
            "--generate-hashes",
            "--python-version", python_version,
            "--python-platform", uv_platform,
            "-o", str(out),
        ])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
        if proc.returncode != 0:
            raise ManifestError(f"uv pip compile failed for py{python_version}/{uv_platform}: {proc.stderr.strip()}")
        return parse_requirements_lock(out)


def _compare_lock_against_compiled(
    pkgs: dict[str, dict[str, Any]],
    compiled: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str], list[str], list[str]]:
    missing = sorted(set(compiled) - set(pkgs))
    extra = sorted(set(pkgs) - set(compiled))
    version_diffs: list[str] = []
    hash_diffs: list[str] = []
    for name in sorted(set(pkgs) & set(compiled)):
        if pkgs[name]["version"] != compiled[name]["version"]:
            version_diffs.append(f"{name}: lock={pkgs[name]['version']} resolved={compiled[name]['version']}")
        elif set(pkgs[name]["hashes"]) != set(compiled[name]["hashes"]):
            hash_diffs.append(name)
    return missing, extra, version_diffs, hash_diffs


def _ordered_lock_candidates(direct_ok: list[tuple[str, str]], pkgs: dict[str, dict[str, Any]]) -> list[tuple[str, str]]:
    has_keyring = "keyring" in pkgs
    py_rank = {"3.12": 0, "3.13": 1, "3.11": 2, "3.10": 3}
    plat_rank = (
        {"windows-amd64": 0, "linux-x86_64": 1, "macos-arm64": 2, "linux-arm64": 3, "macos-x86_64": 4}
        if has_keyring
        else {"linux-x86_64": 0, "macos-arm64": 1, "linux-arm64": 2, "macos-x86_64": 3, "windows-amd64": 4}
    )
    return sorted(direct_ok, key=lambda item: (plat_rank.get(item[1], 9), py_rank.get(item[0], 9)))


def _resolve_lock_extras(data: dict[str, Any], extras: tuple[str, ...] | None) -> tuple[str, ...]:
    opt = data.get("project", {}).get("optional-dependencies", {})
    if extras is None:
        return tuple(ex for ex in LOCK_EXTRAS if ex in opt)
    unknown = [ex for ex in extras if ex not in opt]
    if unknown:
        raise ManifestError(f"Unknown extra(s) in pyproject.toml: {unknown}")
    return extras


def _verify_lock_closures(
    lock_path: Path,
    pyproject_path: Path,
    pkgs: dict[str, dict[str, Any]],
    direct_ok: list[tuple[str, str]],
    active_extras: tuple[str, ...],
) -> None:
    best_score: int | None = None
    best_detail = ""
    for py, pid in _ordered_lock_candidates(direct_ok, pkgs):
        try:
            compiled = _compile_requirements_lock(
                pkgs, pyproject_path, extras=active_extras,
                python_version=py, uv_platform=PLATFORM_BY_ID[pid]["uv_platform"],
            )
        except ManifestError as exc:
            if not best_detail:
                best_detail = str(exc)
            continue
        missing, extra, ver_diffs, hash_diffs = _compare_lock_against_compiled(pkgs, compiled)
        if not missing and not extra and not ver_diffs and not hash_diffs:
            return
        if hash_diffs and not missing and not extra and not ver_diffs:
            raise ManifestError(
                f"{lock_path.name}: SHA-256 hash mismatch against resolved lock for {hash_diffs[:5]}"
            )
        score = len(missing) + len(extra) + len(ver_diffs) + len(hash_diffs)
        if best_score is None or score < best_score:
            best_score = score
            best_detail = (
                f"py{py}/{pid} missing={missing[:5]}, extra={extra[:5]}, "
                f"version_diffs={ver_diffs[:5]}, hash_diffs={hash_diffs[:5]}"
            )
    raise ManifestError(
        f"{lock_path.name}: transitive closure or hash mismatch vs {pyproject_path.name} ({best_detail})"
    )


def verify_requirements_lock(
    lock_path: Path,
    pyproject_path: Path,
    *,
    extras: tuple[str, ...] | None = None,
) -> dict[str, dict[str, Any]]:
    """Verify requirements.lock syntax, hashes, direct coverage, and independent transitive closure."""
    pkgs = parse_requirements_lock(lock_path)
    data = load_pyproject(pyproject_path)
    proj_name = canonicalize_name(str(data.get("project", {}).get("name") or ""))
    for forbidden in {canonicalize_name(PRIMARY_PACKAGE_NAME), proj_name}:
        if forbidden and forbidden in pkgs:
            raise ManifestError(f"{lock_path.name}: primary package {forbidden} must not appear in requirements.lock")
    active_extras = _resolve_lock_extras(data, extras)
    check_extras = ("core", *active_extras)
    direct_ok: list[tuple[str, str]] = []
    best_missing: list[str] | None = None
    best_violations: list[str] | None = None
    for py in SUPPORTED_PYTHONS:
        for plat in SUPPORTED_PLATFORMS:
            missing, violations = _check_lock_env_coverage(pkgs, data, py, plat["id"], check_extras)
            if not missing and not violations:
                direct_ok.append((py, plat["id"]))
            elif best_missing is None or len(missing) + len(violations) < len(best_missing) + len(best_violations or []):
                best_missing, best_violations = missing, violations
    if not direct_ok:
        raise ManifestError(
            f"{lock_path.name}: incomplete or incompatible dependency coverage vs {pyproject_path.name} "
            f"(missing={best_missing}, violations={best_violations})"
        )
    _verify_lock_closures(lock_path, pyproject_path, pkgs, direct_ok, active_extras)
    return pkgs


def _format_env_marker(envs: set[tuple[str, str]]) -> str:
    by_py: dict[str, set[str]] = {}
    for py, pid in envs:
        by_py.setdefault(py, set()).add(pid)
    clauses: list[str] = []
    for py, pids in sorted(by_py.items()):
        if len(pids) == len(PLATFORM_BY_ID):
            clauses.append(f"python_version == '{py}'")
            continue
        for pid in sorted(pids):
            p = PLATFORM_BY_ID[pid]
            clauses.append(
                f"(python_version == '{py}' and sys_platform == '{p['sys_platform']}' "
                f"and platform_machine == '{p['platform_machine']}')"
            )
    return " or ".join(clauses)


def _constraints_from_manifest(manifest: dict[str, Any]) -> list[str]:
    """Derive environment-scoped exact version constraints from a manifest's target pins."""
    by_pkg_env: dict[tuple[str, str, str], str] = {}
    for t in manifest["targets"].values():
        py, pid = t["python"], t["platform"]
        for name, spec in t["packages"].items():
            ver = spec["version"]
            key = (name, py, pid)
            if key in by_pkg_env and by_pkg_env[key] != ver:
                raise ManifestError(
                    f"Conflicting versions for {name} on py{py}/{pid} across extras: "
                    f"{by_pkg_env[key]} vs {ver}"
                )
            by_pkg_env[key] = ver
    by_pkg: dict[str, dict[str, set[tuple[str, str]]]] = {}
    for (name, py, pid), ver in by_pkg_env.items():
        by_pkg.setdefault(name, {}).setdefault(ver, set()).add((py, pid))
    total_envs = len(SUPPORTED_PYTHONS) * len(PLATFORM_BY_ID)
    constraints: list[str] = []
    for name, ver_map in sorted(by_pkg.items()):
        if len(ver_map) == 1:
            ver, envs = next(iter(ver_map.items()))
            if len(envs) == total_envs:
                constraints.append(f"{name}=={ver}")
                continue
        for ver, envs in sorted(ver_map.items()):
            constraints.append(f"{name}=={ver}; {_format_env_marker(envs)}")
    return constraints


def _required_uv_environments() -> list[str]:
    return [
        (
            f"sys_platform == '{p['sys_platform']}' and platform_machine == '{p['platform_machine']}' "
            f"and python_version == '{py}' and platform_python_implementation == 'CPython'"
        )
        for py in SUPPORTED_PYTHONS
        for p in SUPPORTED_PLATFORMS
    ]


def _inject_uv_config(pyproject_text: str, constraints: list[str]) -> str:
    envs_json = json.dumps(_required_uv_environments())
    clauses = [
        f"environments = {envs_json}\n",
        f"required-environments = {envs_json}\n",
    ]
    if constraints:
        clauses.append(f"constraint-dependencies = {json.dumps(constraints)}\n")
    lines = pyproject_text.splitlines(keepends=True)
    uv_idx = next((i for i, ln in enumerate(lines) if ln.strip() == "[tool.uv]"), None)
    if uv_idx is None:
        sep = "" if pyproject_text.endswith("\n") else "\n"
        return f"{pyproject_text}{sep}\n[tool.uv]\n{''.join(clauses)}"
    end_idx = len(lines)
    for i in range(uv_idx + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            end_idx = i
            break
    section = "".join(lines[uv_idx:end_idx])
    if constraints and "constraint-dependencies" in section:
        raise ManifestError("pyproject.toml [tool.uv] already defines constraint-dependencies")
    filtered = [
        c for c in clauses
        if not (c.startswith("environments =") and "\nenvironments " in f"\n{section}")
        and not (c.startswith("required-environments =") and "required-environments" in section)
    ]
    for offset, clause in enumerate(filtered):
        lines.insert(end_idx + offset, clause)
    return "".join(lines)


def _resolve_lock_graph(pyproject_path: Path, *, constraints: list[str] | None = None) -> dict[str, Any]:
    """Resolve the full multi-platform dependency graph via uv lock in a disposable directory."""
    uv = shutil.which("uv")
    if not uv:
        raise ManifestError("uv is required to build the multi-target dependency manifest")
    raw_text = pyproject_path.read_text(encoding="utf-8")
    locked_text = _inject_uv_config(raw_text, constraints or [])
    with tempfile.TemporaryDirectory(prefix="dep-lock-") as tmp:
        td = Path(tmp)
        (td / "pyproject.toml").write_text(locked_text, encoding="utf-8")
        (td / "README.md").write_text("Brainiac release lock resolution stub.\n", encoding="utf-8")
        (td / "src/brain").mkdir(parents=True)
        (td / "src/brain/__init__.py").write_text("", encoding="utf-8")
        proc = subprocess.run([uv, "lock", "--project", str(td)], capture_output=True, text=True, timeout=300, check=False)
        if proc.returncode != 0:
            raise ManifestError(f"uv lock failed: {proc.stderr.strip()}")
        return tomllib.loads((td / "uv.lock").read_text(encoding="utf-8"))


def _marker_active(marker_str: Any, env: dict[str, str]) -> bool:
    if not marker_str:
        return True
    return bool(Marker(str(marker_str)).evaluate(env))


def _select_lock_package(
    by_name: dict[str, list[dict[str, Any]]],
    name: str,
    version_hint: str | None,
    env: dict[str, str],
    *,
    label: str,
) -> dict[str, Any]:
    candidates = by_name.get(name, [])
    if version_hint is not None:
        candidates = [c for c in candidates if c.get("version") == version_hint]
    else:
        matched = []
        for c in candidates:
            rmarkers = c.get("resolution-markers")
            if not rmarkers or any(_marker_active(m, env) for m in rmarkers):
                matched.append(c)
        candidates = matched
    if len(candidates) != 1:
        raise ManifestError(f"{label}: expected 1 lock entry for {name} (version={version_hint}), found {len(candidates)}")
    return candidates[0]


def _wheel_platform_matches(plat: str, platform_id: str) -> bool:
    if plat == "any":
        return True
    if platform_id == "macos-arm64":
        return plat.startswith("macosx_") and plat.endswith(("_arm64", "_universal2"))
    if platform_id == "macos-x86_64":
        return plat.startswith("macosx_") and plat.endswith(("_x86_64", "_universal2", "_intel"))
    if platform_id == "linux-x86_64":
        return plat.startswith(("manylinux", "linux_")) and plat.endswith("_x86_64")
    if platform_id == "linux-arm64":
        return plat.startswith(("manylinux", "linux_")) and plat.endswith("_aarch64")
    return platform_id == "windows-amd64" and plat == "win_amd64"


def _wheel_tag_matches_target(tag: Tag, python_version: str, platform_id: str) -> bool:
    maj, min_ = (int(x) for x in python_version.split("."))
    interp, abi, cp = tag.interpreter, tag.abi, f"cp{maj}{min_}"
    ok_interp = (
        (interp == cp and abi in (cp, "abi3", "none"))
        or (interp.startswith(f"cp{maj}") and interp[3:].isdigit() and int(interp[3:]) <= min_ and abi in ("abi3", "none"))
        or (interp == f"py{maj}" and abi == "none")
        or (interp.startswith(f"py{maj}") and interp[3:].isdigit() and int(interp[3:]) <= min_ and abi == "none")
    )
    return ok_interp and _wheel_platform_matches(tag.platform, platform_id)


def _wheel_compatible_with_target(filename: str, python_version: str, platform_id: str, *, label: str) -> bool:
    try:
        _, _, _, tags = parse_wheel_filename(filename)
    except InvalidWheelFilename as exc:
        raise ManifestError(f"{label}: invalid wheel filename {filename!r}") from exc
    return any(_wheel_tag_matches_target(tag, python_version, platform_id) for tag in tags)


def _extract_lock_hashes(pkg: dict[str, Any], *, python_version: str, platform_id: str, label: str) -> list[str]:
    wheel_hashes: list[str] = []
    for wheel in pkg.get("wheels", []):
        if not isinstance(wheel, dict):
            continue
        fname = str(wheel.get("filename") or str(wheel.get("url", "")).rsplit("/", 1)[-1]).strip()
        if not fname:
            raise ManifestError(f"{label}: wheel entry missing filename/url for {pkg.get('name')}=={pkg.get('version')}")
        if not _wheel_compatible_with_target(fname, python_version, platform_id, label=label):
            continue
        digest = str(wheel.get("hash") or "")
        if not _SHA256_RE.fullmatch(digest):
            raise ManifestError(f"{label}: malformed wheel hash for {fname}")
        wheel_hashes.append(digest)
    valid = sorted(set(wheel_hashes))
    if valid:
        return valid
    sdist = pkg.get("sdist")
    if isinstance(sdist, dict) and _SHA256_RE.fullmatch(str(sdist.get("hash") or "")):
        return [str(sdist["hash"])]
    raise ManifestError(
        f"{label}: no compatible wheel or sdist with valid SHA-256 hash for "
        f"{pkg.get('name')}=={pkg.get('version')} on py{python_version}/{platform_id}"
    )


def _format_edge_req(name: str, version: str, extras: tuple[str, ...]) -> str:
    extras_part = f"[{','.join(extras)}]" if extras else ""
    return f"{name}{extras_part}=={version}"


def _enqueue_lock_dep(
    dep: dict[str, Any],
    by_name: dict[str, list[dict[str, Any]]],
    env: dict[str, str],
    primary_canon: str,
    packages: dict[str, dict[str, Any]],
    expanded_extras: dict[str, set[str]],
    queue: deque[tuple[dict[str, Any], tuple[str, ...]]],
    *,
    python_version: str,
    platform_id: str,
    label: str,
) -> str | None:
    if not _marker_active(dep.get("marker"), env):
        return None
    child_name = canonicalize_name(str(dep["name"]))
    if child_name == primary_canon:
        raise ManifestError(f"{label}: cyclic dependency on primary package {PRIMARY_PACKAGE_NAME}")
    child_pkg = _select_lock_package(by_name, child_name, dep.get("version"), env, label=label)
    child_ver = str(child_pkg["version"])
    _parse_strict_version(child_ver, f"{label}: {child_name}")
    req_extras = tuple(sorted(canonicalize_name(str(e)) for e in dep.get("extra", [])))
    if child_name not in packages:
        hashes = _extract_lock_hashes(child_pkg, python_version=python_version, platform_id=platform_id, label=label)
        packages[child_name] = {"version": child_ver, "hashes": hashes, "requires": []}
        expanded_extras[child_name] = set()
    elif packages[child_name]["version"] != child_ver:
        raise ManifestError(f"{label}: conflicting versions for {child_name}: {packages[child_name]['version']} vs {child_ver}")
    needed = tuple(e for e in ("", *req_extras) if e not in expanded_extras[child_name])
    if needed:
        expanded_extras[child_name].update(needed)
        queue.append((child_pkg, needed))
    return _format_edge_req(child_name, child_ver, req_extras)


def _extract_target_closure(lock_data: dict[str, Any], python_version: str, platform_id: str, extra: str) -> dict[str, dict[str, Any]]:
    """Walk structured uv.lock dependency edges for one target into hash-pinned, versioned entries."""
    label = target_key(python_version, platform_id, extra)
    env = _marker_env(python_version, platform_id)
    by_name: dict[str, list[dict[str, Any]]] = {}
    for pkg in lock_data.get("package", []):
        by_name.setdefault(canonicalize_name(str(pkg["name"])), []).append(pkg)
    primary_canon = canonicalize_name(PRIMARY_PACKAGE_NAME)
    root = _select_lock_package(by_name, primary_canon, None, env, label=label)

    seed_deps = list(root.get("dependencies", []))
    if extra != "core":
        seed_deps.extend(root.get("optional-dependencies", {}).get(extra, []))

    packages: dict[str, dict[str, Any]] = {}
    expanded_extras: dict[str, set[str]] = {}
    queue: deque[tuple[dict[str, Any], tuple[str, ...]]] = deque()
    for dep in seed_deps:
        _enqueue_lock_dep(
            dep, by_name, env, primary_canon, packages, expanded_extras, queue,
            python_version=python_version, platform_id=platform_id, label=label,
        )

    while queue:
        pkg_obj, extras_to_expand = queue.popleft()
        pname = canonicalize_name(str(pkg_obj["name"]))
        edge_reqs = set(packages[pname]["requires"])
        for ex in extras_to_expand:
            dep_list = pkg_obj.get("dependencies", []) if ex == "" else pkg_obj.get("optional-dependencies", {}).get(ex, [])
            for dep in dep_list:
                edge = _enqueue_lock_dep(
                    dep, by_name, env, primary_canon, packages, expanded_extras, queue,
                    python_version=python_version, platform_id=platform_id, label=label,
                )
                if edge is not None:
                    edge_reqs.add(edge)
        packages[pname]["requires"] = sorted(edge_reqs)

    return dict(sorted(packages.items()))
