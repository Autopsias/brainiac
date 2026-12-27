"""Wheel metadata, PEP 425 tag matching, and real transitive closure checks (RELEASE-09).

Kept separate from ``dependencies.py`` to preserve strict module boundaries
(no intra-package cycles) and file-size budgets.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any, BinaryIO, Callable, Collection, Generator
import urllib.error
import urllib.request
import zipfile

PRIMARY_PACKAGE_NAME = "brainiac-cli"
MANIFEST_WHEEL_PATH = "brain/_assets/dependency-manifest.json"
EXTRAS_RECORD_FILENAME = ".brain-installed-extras.json"
DEFAULT_GUIDE_SKILL = "kb-curator"
ATTESTED_WHEEL_HOST = "https://files.pythonhosted.org/"
MAX_WHEEL_BYTES = 128 * 1024 * 1024
MAX_DEP_WHEEL_BYTES = 512 * 1024 * 1024

SUPPORTED_PYTHONS: tuple[str, ...] = ("3.10", "3.11", "3.12", "3.13")
COWORK_VM_PYTHON = "3.10"
COWORK_VM_ABI = "cp310"

SUPPORTED_PLATFORMS: tuple[dict[str, str], ...] = (
    {"id": "macos-arm64", "os": "macos", "sys_platform": "darwin", "platform_system": "Darwin", "arch": "arm64", "platform_machine": "arm64"},
    {"id": "macos-x86_64", "os": "macos", "sys_platform": "darwin", "platform_system": "Darwin", "arch": "x86_64", "platform_machine": "x86_64"},
    {"id": "linux-x86_64", "os": "linux", "sys_platform": "linux", "platform_system": "Linux", "arch": "x86_64", "platform_machine": "x86_64"},
    {"id": "linux-arm64", "os": "linux", "sys_platform": "linux", "platform_system": "Linux", "arch": "arm64", "platform_machine": "aarch64"},
    {"id": "windows-amd64", "os": "windows", "sys_platform": "win32", "platform_system": "Windows", "arch": "amd64", "platform_machine": "AMD64"},
)
PLATFORM_BY_ID: dict[str, dict[str, str]] = {p["id"]: p for p in SUPPORTED_PLATFORMS}
NON_RUNTIME_EXTRAS: frozenset[str] = frozenset({"dev", "eval", "quant-tools"})
REQUIRED_VETTING_GATES: tuple[str, ...] = ("provenance", "maintenance", "adoption", "compatibility")

_CANON_RE = re.compile(r"[-_.]+")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REV_TOKEN_RE = re.compile(r"(\d+|[A-Za-z]+)")
_FORBIDDEN_VER_CHARS = frozenset(" ;<>=!~*,[]")

TRUST_ANCHOR_KEYS: frozenset[str] = frozenset({"trusted_public_key", "trust_anchor"})
RELEASE_PAYLOAD_KEYS: frozenset[str] = frozenset({
    "version",
    "wheel_path",
    "expected_wheel_sha256",
    "manifest_record",
    "release_binding",
})
ATTESTED_ARTIFACT_KEYS: frozenset[str] = frozenset({"filename", "url", "sha256", "local_path"})


@dataclass(frozen=True)
class StageOptions:
    """Caller-owned policy and transport options (never read from unsigned release data)."""

    wheelhouse_dir: Path | None = None
    index_url: str | None = None
    offline: bool = False
    prefer_uv: bool = True
    base_python: Path | None = None
    python_version: str | None = None
    platform_id: str | None = None
    extras: tuple[str, ...] | None = None
    guide_skill: str = DEFAULT_GUIDE_SKILL
    force_reinstall: bool = False
    force_rollback: bool = False
    extra_verify: Callable[[Path, Path], dict[str, Any]] | None = None
    post_switch_verify: Callable[[Path, Path], dict[str, Any]] | None = None


def validate_safe_id(value: Any, label: str, *, code: str = "invalid_release_kind") -> str:
    """Require a safe identifier (no leading dash, path separator, or whitespace)."""
    text = value.strip() if isinstance(value, str) else ""
    if not text or not _SAFE_ID_RE.fullmatch(text):
        raise DependencyUpdateError(f"Invalid {label}: {value!r}", code=code)
    return text


def compare_dependency_revisions(left: str, right: str) -> int:
    """Compare two validated dependency revision strings with natural numeric ordering."""
    if left == right:
        return 0
    lkey = tuple((0, int(t)) if t.isdigit() else (1, t.lower()) for t in _REV_TOKEN_RE.findall(left))
    rkey = tuple((0, int(t)) if t.isdigit() else (1, t.lower()) for t in _REV_TOKEN_RE.findall(right))
    if lkey != rkey:
        return -1 if lkey < rkey else 1
    return -1 if left < right else 1


def validate_stage_options(raw: Any) -> StageOptions:
    """Validate out-of-band caller StageOptions fail-closed."""
    if raw is None:
        return StageOptions()
    if not isinstance(raw, StageOptions):
        raise DependencyUpdateError("stage_options must be a StageOptions instance", code="invalid_release_kind")
    validate_safe_id(raw.guide_skill, "guide_skill")
    if raw.index_url is not None:
        url = raw.index_url.strip() if isinstance(raw.index_url, str) else ""
        if not url.startswith("https://"):
            raise DependencyUpdateError(f"Refusing non-HTTPS index_url: {raw.index_url!r}", code="invalid_release_kind")
    return raw


class DependencyUpdateError(ValueError):
    """Fail-closed error carrying a stable reason code for safe dependency updates."""

    def __init__(self, message: str, *, code: str = "dependency_error") -> None:
        super().__init__(message)
        self.code = code


def canonical_name(name: str) -> str:
    return _CANON_RE.sub("-", name).lower()


def target_key(python_version: str, platform_id: str, extra: str) -> str:
    return f"py{python_version}:{platform_id}:{extra}"


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")


_OPEN_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)
_OPEN_CREATE_RW_FLAGS = (
    os.O_RDWR
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)


def _open_regular_fd(path: Path, *, missing_code: str = "missing_wheel", type_code: str = "bad_wheel_hash") -> int:
    if os.name == "nt" and path.is_symlink():
        raise DependencyUpdateError(f"Release artifact is a symlink: {path.name}", code=type_code)
    try:
        fd = os.open(str(path), _OPEN_READ_FLAGS)
    except OSError as exc:
        raise DependencyUpdateError(f"Cannot read release artifact {path.name}: {exc}", code=missing_code) from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise DependencyUpdateError(f"Release artifact is not a regular file: {path.name}", code=type_code)
    return fd


def sha256_regular_file(path: Path) -> tuple[str, int]:
    """Hash a regular non-symlink file via O_NOFOLLOW and return ``(hex_digest, size)``."""
    fd = _open_regular_fd(path)
    try:
        h = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb", closefd=False) as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                total += len(chunk)
                h.update(chunk)
        return h.hexdigest(), total
    finally:
        os.close(fd)


def copy_regular_verified(
    path: Path,
    *,
    dest_path: Path | None = None,
    max_bytes: int = MAX_WHEEL_BYTES,
    missing_code: str = "missing_wheel",
    type_code: str = "bad_wheel_hash",
) -> tuple[BinaryIO, str, int]:
    """Read a regular non-symlink file once into a private seekable file while hashing it.

    Eliminates hash-then-reopen TOCTOU races (both rename swaps and in-place writes).
    Callers own the returned binary file object (rewound to offset 0).
    """
    fd = _open_regular_fd(path, missing_code=missing_code, type_code=type_code)
    out: BinaryIO | None = None
    created_dest = False
    try:
        if dest_path is not None:
            dest_fd = os.open(str(dest_path), _OPEN_CREATE_RW_FLAGS, 0o600)
            created_dest = True
            out = os.fdopen(dest_fd, "w+b")
        else:
            out = tempfile.TemporaryFile(mode="w+b")
        h = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb", closefd=False) as src:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                total += len(chunk)
                if total > max_bytes:
                    raise DependencyUpdateError(
                        f"Release artifact exceeds size limit: {path.name}", code=type_code,
                    )
                h.update(chunk)
                out.write(chunk)
        out.flush()
        out.seek(0)
        return out, h.hexdigest(), total
    except Exception:
        if out is not None:
            out.close()
        if created_dest and dest_path is not None:
            dest_path.unlink(missing_ok=True)
        raise
    finally:
        os.close(fd)


@contextmanager
def open_verified_zip(
    path: Path,
    *,
    expected_sha256: str | None = None,
    allowed_sha256s: Collection[str] | None = None,
    dest_path: Path | None = None,
    max_bytes: int = MAX_WHEEL_BYTES,
    missing_code: str = "missing_wheel",
    hash_code: str = "bad_wheel_hash",
) -> Generator[tuple[zipfile.ZipFile, str, int]]:
    """Copy a wheel once into a private file, verify its SHA-256 before ZIP parsing, and yield it."""
    buf, digest, size = copy_regular_verified(
        path, dest_path=dest_path, max_bytes=max_bytes, missing_code=missing_code, type_code=hash_code,
    )
    ok = False
    try:
        if expected_sha256 is not None and (
            not _HEX64_RE.fullmatch(expected_sha256) or not hmac.compare_digest(digest, expected_sha256)
        ):
            raise DependencyUpdateError(f"Wheel digest mismatch for {path.name}", code=hash_code)
        if allowed_sha256s is not None and not any(hmac.compare_digest(f"sha256:{digest}", h) for h in allowed_sha256s):
            raise DependencyUpdateError(f"Wheel digest mismatch for {path.name}", code=hash_code)
        try:
            zf = zipfile.ZipFile(buf, "r")
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise DependencyUpdateError(f"Corrupt wheel {path.name}: {exc}", code=hash_code) from exc
        with zf:
            yield zf, digest, size
        ok = True
    finally:
        buf.close()
        if not ok and dest_path is not None:
            dest_path.unlink(missing_ok=True)


def read_regular_file_bytes(path: Path, *, max_bytes: int = 1024 * 1024, code: str = "stage_install_failed") -> bytes:
    """Read a small regular non-symlink file via O_NOFOLLOW without following links."""
    fd = _open_regular_fd(path, missing_code=code, type_code=code)
    try:
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise DependencyUpdateError(f"Metadata file exceeds size limit: {path.name}", code=code)
        return data
    finally:
        os.close(fd)


def read_installed_release_state(env_dir: Path) -> dict[str, Any]:
    """Read ``EXTRAS_RECORD_FILENAME`` fail-closed when present; missing means legacy pre-S09 env."""
    rec_path = env_dir / EXTRAS_RECORD_FILENAME
    if not os.path.lexists(rec_path):
        return {"present": False, "extras": [], "version": None, "release_kind": None, "dependency_revision": None}
    try:
        saved = json.loads(read_regular_file_bytes(rec_path, code="stage_verify_failed").decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DependencyUpdateError(f"Corrupt {EXTRAS_RECORD_FILENAME}: {exc}", code="stage_verify_failed") from exc
    if not isinstance(saved, dict):
        raise DependencyUpdateError(f"{EXTRAS_RECORD_FILENAME} must be a JSON object", code="stage_verify_failed")
    extras = saved.get("extras", [])
    ver = saved.get("version")
    kind = saved.get("release_kind")
    rev = saved.get("dependency_revision")
    if (
        not isinstance(extras, list)
        or (ver is not None and (not isinstance(ver, str) or not ver.strip()))
        or (kind is not None and kind not in ("full", "dependency-only"))
        or (rev is not None and (not isinstance(rev, str) or not _SAFE_ID_RE.fullmatch(rev)))
        or (kind == "dependency-only" and not rev)
        or (rev is not None and kind != "dependency-only")
    ):
        raise DependencyUpdateError(f"Invalid fields in {EXTRAS_RECORD_FILENAME}", code="stage_verify_failed")
    return {"present": True, "extras": list(extras), "version": ver, "release_kind": kind, "dependency_revision": rev}


def packaging_imports() -> tuple[Any, Any, Any, Any, Any]:
    try:
        from packaging.requirements import InvalidRequirement, Requirement
        from packaging.specifiers import InvalidSpecifier, SpecifierSet
        from packaging.version import InvalidVersion, Version
    except ImportError as exc:
        raise DependencyUpdateError("packaging library is required for manifest verification", code="dependency_error") from exc
    return Requirement, InvalidRequirement, SpecifierSet, InvalidSpecifier, (Version, InvalidVersion)


def parse_version(raw: Any, label: str) -> Any:
    _, _, _, _, (Version, InvalidVersion) = packaging_imports()
    if not isinstance(raw, str) or not raw or any(ch in raw for ch in _FORBIDDEN_VER_CHARS):
        raise DependencyUpdateError(f"{label}: invalid version {raw!r}", code="incomplete_closure")
    try:
        return Version(raw)
    except InvalidVersion as exc:
        raise DependencyUpdateError(f"{label}: invalid PEP 440 version {raw!r}", code="incomplete_closure") from exc


def marker_env(python_version: str, platform_id: str, *, extra: str = "") -> dict[str, str]:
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


def canonical_req_str(req: Any) -> str:
    name = canonical_name(req.name)
    extras_part = f"[{','.join(sorted(canonical_name(e) for e in req.extras))}]" if req.extras else ""
    return f"{name}{extras_part}{req.specifier}"


def wheel_platform_matches(plat: str, platform_id: str) -> bool:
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


def wheel_tag_matches_target(tag: Any, python_version: str, platform_id: str) -> bool:
    maj, min_ = (int(x) for x in python_version.split("."))
    interp, abi, cp = tag.interpreter, tag.abi, f"cp{maj}{min_}"
    ok_interp = (
        (interp == cp and abi in (cp, "abi3", "none"))
        or (interp.startswith(f"cp{maj}") and interp[3:].isdigit() and int(interp[3:]) <= min_ and abi in ("abi3", "none"))
        or (interp == f"py{maj}" and abi == "none")
        or (interp.startswith(f"py{maj}") and interp[3:].isdigit() and int(interp[3:]) <= min_ and abi == "none")
    )
    return ok_interp and wheel_platform_matches(tag.platform, platform_id)


def parse_wheel_info(filename: str) -> tuple[str, str, frozenset[Any]] | None:
    if not filename.endswith(".whl"):
        return None
    try:
        from packaging.utils import InvalidWheelFilename, parse_wheel_filename
    except ImportError as exc:
        raise DependencyUpdateError("packaging library is required for wheel tag checks", code="dependency_error") from exc
    try:
        name, ver, _, tags = parse_wheel_filename(filename)
    except InvalidWheelFilename:
        return None
    return canonical_name(name), str(ver), frozenset(tags)


def wheel_compatible_with_target(filename: str, python_version: str, platform_id: str) -> bool:
    parsed = parse_wheel_info(filename)
    if parsed is None:
        return False
    return any(wheel_tag_matches_target(tag, python_version, platform_id) for tag in parsed[2])


def parse_metadata_text(text: str, *, label: str = "METADATA") -> dict[str, Any]:
    """Parse Name, Version, Provides-Extra, and Requires-Dist from dist-info METADATA."""
    Requirement, InvalidRequirement, _, _, _ = packaging_imports()
    name_val: str | None = None
    ver_val: str | None = None
    requires_dist: list[Any] = []
    provides_extras: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            break
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        k_low = key.strip().lower()
        val = raw_val.strip()
        if k_low == "name" and name_val is None:
            name_val = val
        elif k_low == "version" and ver_val is None:
            ver_val = val
        elif k_low == "provides-extra" and val:
            provides_extras.add(canonical_name(val))
        elif k_low == "requires-dist" and val:
            try:
                requires_dist.append(Requirement(val))
            except InvalidRequirement as exc:
                raise DependencyUpdateError(f"{label}: invalid Requires-Dist {val!r}", code="incomplete_closure") from exc
    return {
        "name": name_val,
        "version": ver_val,
        "requires_dist": requires_dist,
        "provides_extras": provides_extras,
    }


def extract_wheel_metadata(
    zf: zipfile.ZipFile, *, expected_name: str, expected_version: str, mismatch_code: str = "bad_wheel_hash",
) -> tuple[list[Any], set[str]]:
    meta_names = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
    if len(meta_names) != 1:
        raise DependencyUpdateError("Wheel must contain exactly one dist-info/METADATA", code="incomplete_closure")
    parsed = parse_metadata_text(zf.read(meta_names[0]).decode("utf-8", errors="strict"), label=meta_names[0])
    if canonical_name(parsed["name"] or "") != canonical_name(expected_name) or parsed["version"] != expected_version:
        raise DependencyUpdateError(
            f"Wheel metadata mismatch: got {parsed['name']}=={parsed['version']}, expected {expected_name}=={expected_version}",
            code=mismatch_code,
        )
    return parsed["requires_dist"], parsed["provides_extras"]


def wheel_direct_requirements(
    requires_dist: list[Any], python_version: str, platform_id: str, extra: str,
) -> list[Any]:
    Requirement, _, _, _, _ = packaging_imports()
    env = marker_env(python_version, platform_id, extra="" if extra == "core" else extra)
    seen: dict[str, Any] = {}
    for req in requires_dist:
        if req.marker is None or req.marker.evaluate(env):
            canon = canonical_req_str(req)
            seen[canon] = Requirement(canon)
    return [seen[k] for k in sorted(seen)]


def site_packages_dirs(env_dir: Path) -> list[Path]:
    if env_dir.is_symlink() or not env_dir.is_dir():
        raise DependencyUpdateError(f"Invalid or symlinked environment directory: {env_dir}", code="rollback_unavailable")
    dirs: list[Path] = []
    lib_dir = env_dir / "lib"
    if lib_dir.exists():
        if lib_dir.is_symlink() or not lib_dir.is_dir():
            raise DependencyUpdateError(f"Symlinked lib directory in {env_dir}", code="rollback_unavailable")
        for child in sorted(lib_dir.iterdir()):
            if child.name.startswith("python") and not child.is_symlink() and child.is_dir():
                sp = child / "site-packages"
                if sp.exists():
                    if sp.is_symlink() or not sp.is_dir():
                        raise DependencyUpdateError(f"Symlinked site-packages in {env_dir}", code="rollback_unavailable")
                    dirs.append(sp)
    win_sp = env_dir / "Lib" / "site-packages"
    if win_sp.exists():
        if win_sp.is_symlink() or not win_sp.is_dir():
            raise DependencyUpdateError(f"Symlinked Lib/site-packages in {env_dir}", code="rollback_unavailable")
        dirs.append(win_sp)
    return dirs


def inspect_env_distributions(env_dir: Path) -> dict[str, dict[str, Any]]:
    """Read Name, Version, Provides-Extra, and Requires-Dist from every dist-info in ``env_dir``."""
    dists: dict[str, dict[str, Any]] = {}
    for sp in site_packages_dirs(env_dir):
        for entry in sorted(sp.iterdir()):
            if not entry.name.endswith(".dist-info") or entry.is_symlink() or not entry.is_dir():
                continue
            meta = entry / "METADATA"
            if meta.is_symlink() or not meta.is_file():
                continue
            parsed = parse_metadata_text(meta.read_text(encoding="utf-8", errors="replace"), label=entry.name)
            if parsed["name"] and parsed["version"]:
                canon = canonical_name(parsed["name"])
                dists[canon] = parsed
    return dict(sorted(dists.items()))


def verify_real_dependency_closure(
    dists: dict[str, dict[str, Any]],
    *,
    python_version: str,
    platform_id: str,
    extras: tuple[str, ...] | list[str],
    expected_packages: dict[str, dict[str, Any]] | None = None,
    strict_no_extras: bool = False,
) -> None:
    """Walk real wheel/installed METADATA Requires-Dist edges and verify every transitive dependency."""
    primary = canonical_name(PRIMARY_PACKAGE_NAME)
    if primary not in dists:
        raise DependencyUpdateError(f"Missing primary package metadata for {PRIMARY_PACKAGE_NAME}", code="incomplete_closure")
    if strict_no_extras and expected_packages is not None:
        actual_deps = set(dists) - {primary}
        expected_deps = set(expected_packages)
        unexpected = sorted(actual_deps - expected_deps)
        if unexpected:
            raise DependencyUpdateError(
                f"Unreviewed packages present outside verified manifest: {unexpected[:5]}",
                code="stage_verify_failed",
            )
    parsed_versions = {name: parse_version(info["version"], f"Distribution {name}") for name, info in dists.items()}
    norm_extras = tuple(sorted({canonical_name(e) for e in extras if str(e).strip()} - {"core"}))
    expanded: dict[str, set[str]] = {primary: {"", *norm_extras}}
    queue: deque[tuple[str, str]] = deque((primary, ex) for ex in ("", *norm_extras))
    while queue:
        pkg_name, active_extra = queue.popleft()
        env = marker_env(python_version, platform_id, extra=active_extra)
        for req in dists[pkg_name].get("requires_dist", []):
            if req.marker is not None and not req.marker.evaluate(env):
                continue
            child = canonical_name(req.name)
            if child == primary:
                raise DependencyUpdateError(f"Cyclic dependency on {PRIMARY_PACKAGE_NAME} via {pkg_name}", code="incomplete_closure")
            if child not in dists:
                raise DependencyUpdateError(
                    f"Missing transitive dependency {req} required by {pkg_name} on py{python_version}/{platform_id}",
                    code="incomplete_closure",
                )
            if parsed_versions[child] not in req.specifier:
                raise DependencyUpdateError(
                    f"Transitive dependency {child}=={parsed_versions[child]} violates {req} required by {pkg_name}",
                    code="incomplete_closure",
                )
            seen = expanded.setdefault(child, set())
            for req_ex in ("", *(canonical_name(e) for e in sorted(req.extras))):
                if req_ex not in seen:
                    seen.add(req_ex)
                    queue.append((child, req_ex))


def is_attested_wheel_artifact(pin_artifact: Any) -> bool:
    """True when ``pin_artifact`` names an A-03 attested wheel with a 64-hex SHA-256."""
    if not isinstance(pin_artifact, dict):
        return False
    fname = str(pin_artifact.get("filename") or "").strip()
    sha = str(pin_artifact.get("sha256") or "").strip()
    url = str(pin_artifact.get("url") or "").strip()
    local_path = pin_artifact.get("local_path")
    return bool(
        fname.endswith(".whl")
        and Path(fname).name == fname
        and _HEX64_RE.fullmatch(sha)
        and (url.startswith(ATTESTED_WHEEL_HOST) or bool(local_path))
    )


def _stream_verified_wheel(
    url: str, *, cache_dir: Path, filename: str, expected_sha: str, target: Path, urlopen_fn: Any,
) -> Path:
    opener = urlopen_fn or urllib.request.urlopen
    with tempfile.TemporaryDirectory(prefix=".whl-", dir=cache_dir) as tmp:
        part = Path(tmp) / filename
        h = hashlib.sha256()
        remaining = MAX_WHEEL_BYTES
        try:
            with opener(url, timeout=60) as resp, part.open("wb") as out:
                while chunk := resp.read(1024 * 1024):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise DependencyUpdateError("Attested wheel exceeds size limit", code="bad_wheel_hash")
                    h.update(chunk)
                    out.write(chunk)
        except DependencyUpdateError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise DependencyUpdateError(
                f"Could not download attested wheel {filename}: {exc}", code="offline_missing_artifact",
            ) from exc
        if not hmac.compare_digest(h.hexdigest(), expected_sha):
            raise DependencyUpdateError("Downloaded wheel digest disagrees with attested SHA-256", code="bad_wheel_hash")
        os.replace(part, target)
    return target


def acquire_attested_wheel(
    pin_artifact: dict[str, Any],
    cache_dir: Path,
    *,
    offline: bool = False,
    urlopen_fn: Any = None,
) -> Path:
    """Return a SHA-256-verified local copy of the attested wheel under ``cache_dir``."""
    fname = str(pin_artifact.get("filename") or "").strip()
    expected_sha = str(pin_artifact.get("sha256") or "").strip()
    if not fname.endswith(".whl") or Path(fname).name != fname or not _HEX64_RE.fullmatch(expected_sha):
        raise DependencyUpdateError("Malformed attested wheel descriptor", code="bad_wheel_hash")
    local_raw = pin_artifact.get("local_path")
    if local_raw:
        local_path = Path(local_raw)
        actual_sha, _ = sha256_regular_file(local_path)
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise DependencyUpdateError("Local attested wheel digest mismatch", code="bad_wheel_hash")
        return local_path
    if cache_dir.is_symlink():
        raise DependencyUpdateError(f"Refusing symlinked release cache: {cache_dir}", code="bad_wheel_hash")
    slot_dir = cache_dir / expected_sha[:16]
    if slot_dir.is_symlink():
        raise DependencyUpdateError(f"Refusing symlinked release cache slot: {slot_dir}", code="bad_wheel_hash")
    slot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = slot_dir / fname
    if target.is_file() and not target.is_symlink():
        actual_sha, _ = sha256_regular_file(target)
        if hmac.compare_digest(actual_sha, expected_sha):
            return target
        target.unlink(missing_ok=True)
    if offline:
        raise DependencyUpdateError(f"Offline host lacks cached attested wheel {fname}", code="offline_missing_artifact")
    url = str(pin_artifact.get("url") or "").strip()
    if not url.startswith(ATTESTED_WHEEL_HOST):
        raise DependencyUpdateError(f"Refusing untrusted wheel URL: {url}", code="bad_wheel_hash")
    return _stream_verified_wheel(
        url, cache_dir=slot_dir, filename=fname, expected_sha=expected_sha, target=target, urlopen_fn=urlopen_fn,
    )


def verify_ed25519_envelope(
    record: Any, *, payload_key: str, label: str, trusted_public_key: str,
) -> dict[str, Any]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not isinstance(trusted_public_key, str) or not _HEX64_RE.fullmatch(trusted_public_key):
        raise DependencyUpdateError("Missing or malformed trusted_public_key", code="untrusted_key")
    if not isinstance(record, dict):
        raise DependencyUpdateError(f"{label} record must be a JSON object", code="bad_signature")
    rec_pub = record.get("public_key")
    if not isinstance(rec_pub, str) or not hmac.compare_digest(rec_pub, trusted_public_key):
        raise DependencyUpdateError(f"{label} public key does not match trusted release key", code="untrusted_key")
    try:
        payload = record[payload_key]
        pub_bytes = bytes.fromhex(trusted_public_key)
        sig_bytes = bytes.fromhex(record["signature"])
        if len(pub_bytes) != 32 or len(sig_bytes) != 64 or not isinstance(payload, dict):
            raise DependencyUpdateError(f"Malformed {label.lower()} signature envelope", code="bad_signature")
        Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, canonical_json_bytes(payload))
    except DependencyUpdateError:
        raise
    except (InvalidSignature, KeyError, TypeError, ValueError) as exc:
        raise DependencyUpdateError(f"Invalid {label.lower()} signature", code="bad_signature") from exc
    return payload


def _parse_manifest_req(raw: Any, label: str) -> Any:
    Requirement, InvalidRequirement, _, _, _ = packaging_imports()
    if not isinstance(raw, str) or ";" in raw:
        raise DependencyUpdateError(f"{label}: invalid or marker-bearing requirement {raw!r}", code="incomplete_closure")
    try:
        req = Requirement(raw)
    except InvalidRequirement as exc:
        raise DependencyUpdateError(f"{label}: malformed requirement {raw!r}", code="incomplete_closure") from exc
    if req.marker is not None:
        raise DependencyUpdateError(f"{label}: ambiguous marker on {raw!r}", code="incomplete_closure")
    return req


def _verify_closure_graph(
    key: str, direct_reqs: list[Any], versions: dict[str, Any], requires_map: dict[str, list[Any]],
) -> None:
    seeds: list[str] = []
    for req in direct_reqs:
        dep = canonical_name(req.name)
        if dep not in versions or versions[dep] not in req.specifier:
            raise DependencyUpdateError(f"Target {key}: direct dependency {req} unsatisfied", code="incomplete_closure")
        seeds.append(dep)
    for parent, reqs in requires_map.items():
        for req in reqs:
            child = canonical_name(req.name)
            if not str(req.specifier) or child not in versions or versions[child] not in req.specifier:
                raise DependencyUpdateError(
                    f"Target {key}: transitive dependency {req} on {parent} unsatisfied",
                    code="incomplete_closure",
                )
    reachable = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        cur = queue.popleft()
        for req in requires_map.get(cur, []):
            child = canonical_name(req.name)
            if child not in reachable:
                reachable.add(child)
                queue.append(child)
    if set(versions) - reachable:
        raise DependencyUpdateError(f"Target {key}: unreachable packages in manifest", code="incomplete_closure")


def _verify_target_packages(key: str, entry: dict[str, Any], expected_direct: list[Any]) -> None:
    packages = entry.get("packages")
    if not isinstance(packages, dict) or not packages:
        raise DependencyUpdateError(f"Target {key} has an empty package table", code="incomplete_closure")
    primary_canon = canonical_name(PRIMARY_PACKAGE_NAME)
    versions: dict[str, Any] = {}
    requires_map: dict[str, list[Any]] = {}
    for raw_name, spec in packages.items():
        if not isinstance(raw_name, str) or ";" in raw_name or not isinstance(spec, dict):
            raise DependencyUpdateError(f"Target {key}: invalid package key {raw_name!r}", code="incomplete_closure")
        if "marker" in spec or "markers" in spec:
            raise DependencyUpdateError(f"Target {key}: marker field forbidden on {raw_name}", code="incomplete_closure")
        canon = canonical_name(raw_name)
        if canon == primary_canon or canon != raw_name or canon in versions:
            raise DependencyUpdateError(f"Target {key}: invalid package entry {raw_name!r}", code="incomplete_closure")
        versions[canon] = parse_version(spec.get("version"), f"Target {key}: {raw_name}")
        hashes = spec.get("hashes")
        if not isinstance(hashes, list) or not hashes or len(hashes) != len(set(hashes)):
            raise DependencyUpdateError(f"Target {key}: missing or duplicate hashes for {raw_name}", code="bad_dependency_hash")
        if not all(isinstance(h, str) and _SHA256_RE.fullmatch(h) for h in hashes):
            raise DependencyUpdateError(f"Target {key}: malformed SHA-256 hash for {raw_name}", code="bad_dependency_hash")
        reqs = spec.get("requires")
        if not isinstance(reqs, list) or len(reqs) != len(set(reqs)):
            raise DependencyUpdateError(f"Target {key}: invalid requires list for {raw_name}", code="incomplete_closure")
        requires_map[canon] = [_parse_manifest_req(r, f"Target {key}: {raw_name}.requires") for r in reqs]
    raw_direct = entry.get("direct_requirements")
    if not isinstance(raw_direct, list) or not raw_direct:
        raise DependencyUpdateError(f"Target {key}: missing direct_requirements", code="incomplete_closure")
    declared = [_parse_manifest_req(r, f"Target {key}: direct_requirements") for r in raw_direct]
    if {canonical_req_str(r) for r in expected_direct} != {canonical_req_str(r) for r in declared}:
        raise DependencyUpdateError(f"Target {key}: direct_requirements mismatch vs wheel METADATA", code="incomplete_closure")
    _verify_closure_graph(key, expected_direct, versions, requires_map)


def _verify_manifest_header(
    manifest: dict[str, Any], wheel_extras: set[str], version: str,
) -> tuple[list[str], dict[str, Any]]:
    primary = manifest.get("primary_package")
    if (
        manifest.get("format") != 1
        or not isinstance(primary, dict)
        or primary.get("name") != PRIMARY_PACKAGE_NAME
        or primary.get("version") != version
        or primary.get("excluded_from_transitive") is not True
        or "sha256" in primary
    ):
        raise DependencyUpdateError("Invalid dependency manifest primary_package header", code="incomplete_closure")
    matrix = manifest.get("matrix")
    if not isinstance(matrix, dict):
        raise DependencyUpdateError("Missing manifest matrix", code="incomplete_closure")
    if set(matrix.get("pythons") or []) != set(SUPPORTED_PYTHONS):
        raise DependencyUpdateError("Manifest matrix does not preserve all supported Pythons (3.10-3.13)", code="unsupported_python")
    if set(matrix.get("platforms") or []) != set(PLATFORM_BY_ID):
        raise DependencyUpdateError("Manifest matrix does not cover all supported platforms", code="unsupported_platform")
    extras = matrix.get("extras")
    expected_extras = {"core"} | {e for e in wheel_extras if e not in NON_RUNTIME_EXTRAS}
    if not isinstance(extras, list) or len(extras) != len(set(extras)) or not expected_extras <= set(extras):
        raise DependencyUpdateError("Manifest extras missing core or wheel-declared runtime extras", code="unsupported_extra")
    targets = manifest.get("targets")
    expected_keys = {target_key(py, pid, ex) for py in SUPPORTED_PYTHONS for pid in PLATFORM_BY_ID for ex in extras}
    if not isinstance(targets, dict) or set(targets) != expected_keys:
        raise DependencyUpdateError("Manifest target matrix is incomplete or has unexpected entries", code="incomplete_closure")
    return list(extras), targets


def verify_manifest_targets(
    manifest: dict[str, Any], wheel_reqs: list[Any], wheel_extras: set[str], version: str,
) -> None:
    extras, targets = _verify_manifest_header(manifest, wheel_extras, version)
    for py in SUPPORTED_PYTHONS:
        for pid, pinfo in PLATFORM_BY_ID.items():
            core_pkgs = targets[target_key(py, pid, "core")].get("packages") or {}
            for ex in extras:
                key = target_key(py, pid, ex)
                entry = targets[key]
                if (
                    not isinstance(entry, dict) or entry.get("python") != py or entry.get("platform") != pid
                    or entry.get("extra") != ex or entry.get("os") != pinfo["os"] or entry.get("arch") != pinfo["arch"]
                ):
                    raise DependencyUpdateError(f"Target {key}: metadata mismatch", code="incomplete_closure")
                _verify_target_packages(key, entry, wheel_direct_requirements(wheel_reqs, py, pid, ex))
                if ex != "core" and not set(core_pkgs) <= set(entry["packages"]):
                    raise DependencyUpdateError(f"Target {key}: dropped core dependency", code="incomplete_closure")


def parse_advisory_spec(raw: Any) -> dict[str, Any]:
    """Validate and parse one advisory dict fail-closed for blocked-triple matching."""
    _, _, SpecifierSet, InvalidSpecifier, (Version, InvalidVersion) = packaging_imports()
    if not isinstance(raw, dict):
        raise DependencyUpdateError("Advisory entry must be an object", code="support_decision_required")
    adv_id = str(raw.get("id") or "").strip()
    pkg = canonical_name(str(raw.get("package") or ""))
    affected_raw = str(raw.get("affected_spec") or "").strip()
    if not adv_id or not pkg or not affected_raw:
        raise DependencyUpdateError(
            "Advisory entry requires non-empty id, package, and affected_spec",
            code="support_decision_required",
        )
    try:
        affected_spec = SpecifierSet(affected_raw)
        fv_raw = raw.get("fixed_version")
        fixed_ver = str(fv_raw).strip() if fv_raw is not None and str(fv_raw).strip() else None
        if fixed_ver is not None:
            Version(fixed_ver)
        fp_raw = raw.get("fixed_requires_python")
        fixed_py_str = str(fp_raw).strip() if fp_raw is not None and str(fp_raw).strip() else None
        fixed_py = SpecifierSet(fixed_py_str) if fixed_py_str is not None else None
    except (InvalidSpecifier, InvalidVersion) as exc:
        raise DependencyUpdateError(f"Malformed advisory {adv_id!r}: {exc}", code="support_decision_required") from exc
    return {
        "id": adv_id, "package": pkg, "affected_spec": affected_spec, "affected_spec_str": affected_raw,
        "fixed_version": fixed_ver, "fixed_py": fixed_py, "fixed_py_str": fixed_py_str,
    }


def normalize_advisories(advisories: Any) -> list[dict[str, Any]]:
    """Validate a list of advisory entries and reject duplicate advisory IDs."""
    if advisories is None:
        return []
    if not isinstance(advisories, list):
        raise DependencyUpdateError("advisories must be a list", code="support_decision_required")
    seen_ids: set[str] = set()
    parsed: list[dict[str, Any]] = []
    for raw in advisories:
        spec = parse_advisory_spec(raw)
        if spec["id"] in seen_ids:
            raise DependencyUpdateError(f"Duplicate advisory id: {spec['id']!r}", code="support_decision_required")
        seen_ids.add(spec["id"])
        parsed.append(spec)
    return parsed


def advisory_payload_list(parsed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": a["id"], "package": a["package"], "affected_spec": a["affected_spec_str"],
            "fixed_version": a["fixed_version"], "fixed_requires_python": a["fixed_py_str"],
        }
        for a in sorted(parsed, key=lambda item: item["id"])
    ]


def _python_affected_by_advisory(manifest_targets: dict[str, Any], py: str, pkg: str, affected_spec: Any) -> bool:
    _, _, _, _, (Version, InvalidVersion) = packaging_imports()
    for entry in manifest_targets.values():
        if entry.get("python") != py:
            continue
        pin = (entry.get("packages") or {}).get(pkg)
        if not isinstance(pin, dict) or not pin.get("version"):
            continue
        try:
            if Version(str(pin["version"])) in affected_spec:
                return True
        except InvalidVersion as exc:
            raise DependencyUpdateError(
                f"Invalid pinned version for {pkg} on Python {py}: {exc}", code="support_decision_required",
            ) from exc
    return False


def compute_blocked_triples(
    parsed_advisories: list[dict[str, Any]], manifest_targets: dict[str, Any],
) -> set[tuple[str, str, str]]:
    """Compute exact ``(advisory_id, package, python)`` triples affected with no compatible fix."""
    _, _, _, _, (Version, _) = packaging_imports()
    blocked: set[tuple[str, str, str]] = set()
    for adv in parsed_advisories:
        for py in SUPPORTED_PYTHONS:
            if not _python_affected_by_advisory(manifest_targets, py, adv["package"], adv["affected_spec"]):
                continue
            fix_ok = bool(
                adv["fixed_version"] and (adv["fixed_py"] is None or Version(f"{py}.0") in adv["fixed_py"])
            )
            if not fix_ok:
                blocked.add((adv["id"], adv["package"], py))
    return blocked


def sync_advisory_ids(advisory_ids: list[str] | None, parsed_advisories: list[dict[str, Any]]) -> list[str]:
    adv_list = sorted({str(a).strip() for a in (advisory_ids or []) if str(a).strip()})
    parsed_ids = sorted({a["id"] for a in parsed_advisories})
    if parsed_ids:
        if adv_list and adv_list != parsed_ids:
            raise DependencyUpdateError(
                f"advisory_ids {adv_list} disagrees with advisory records {parsed_ids}",
                code="support_decision_required",
            )
        return parsed_ids
    return adv_list


def _update_uv_receipt(text: str, target_version: str) -> str:
    def _rewrite_entry(match: re.Match[str]) -> str:
        tbl = match.group(0)
        if not re.search(r'\bname\s*=\s*"brainiac-cli"', tbl):
            return tbl
        return re.sub(
            r'(\bspecifier\s*=\s*")==[^"]+(")',
            lambda m: f"{m.group(1)}=={target_version}{m.group(2)}",
            tbl,
        )

    return re.sub(r"\{[^}]+\}", _rewrite_entry, text)


def _copy_optional_regular(src: Path, dst: Path) -> None:
    if os.path.lexists(src):
        dst.write_bytes(read_regular_file_bytes(src, code="stage_install_failed"))


def preserve_uv_tool_registration(env_dir: Path, staged_venv: Path, target_version: str) -> None:
    """Copy non-symlink ``uv tool`` metadata files and update pinned ``brainiac-cli`` specifier."""
    for name in (".gitignore", "CACHEDIR.TAG"):
        _copy_optional_regular(env_dir / name, staged_venv / name)
    receipt_src = env_dir / "uv-receipt.toml"
    if not os.path.lexists(receipt_src):
        return
    try:
        text = read_regular_file_bytes(receipt_src, code="stage_install_failed").decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise DependencyUpdateError(f"Invalid uv-receipt.toml: {exc}", code="stage_install_failed") from exc
    (staged_venv / "uv-receipt.toml").write_text(_update_uv_receipt(text, target_version), encoding="utf-8")


def preserve_pipx_registration(env_dir: Path, staged_venv: Path, target_version: str) -> None:
    """Copy non-symlink ``pipx`` metadata and validated plain-path ``pipx_shared.pth``."""
    _copy_optional_regular(env_dir / ".gitignore", staged_venv / ".gitignore")
    meta_src = env_dir / "pipx_metadata.json"
    if os.path.lexists(meta_src):
        try:
            meta = json.loads(read_regular_file_bytes(meta_src, code="stage_install_failed").decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise DependencyUpdateError(f"Invalid pipx_metadata.json: {exc}", code="stage_install_failed") from exc
        if not isinstance(meta, dict):
            raise DependencyUpdateError("pipx_metadata.json must be an object", code="stage_install_failed")
        if isinstance(meta.get("main_package"), dict):
            meta["main_package"]["package_version"] = target_version
        (staged_venv / "pipx_metadata.json").write_text(json.dumps(meta, indent=4, sort_keys=True) + "\n", encoding="utf-8")
    for sp in site_packages_dirs(env_dir):
        pth_src = sp / "pipx_shared.pth"
        if not os.path.lexists(pth_src):
            continue
        try:
            lines = [
                ln.strip()
                for ln in read_regular_file_bytes(pth_src, code="stage_install_failed").decode("utf-8", errors="strict").splitlines()
                if ln.strip()
            ]
        except UnicodeDecodeError as exc:
            raise DependencyUpdateError(f"Invalid pipx_shared.pth: {exc}", code="stage_install_failed") from exc
        if (
            len(lines) != 1
            or re.match(r"^\s*import\b", lines[0], re.IGNORECASE)
            or ";" in lines[0]
            or not Path(lines[0]).is_absolute()
            or Path(lines[0]).name != "site-packages"
        ):
            raise DependencyUpdateError("Unsafe pipx_shared.pth entry refused", code="stage_install_failed")
        staged_sps = site_packages_dirs(staged_venv)
        if not staged_sps:
            raise DependencyUpdateError("Staged venv lacks site-packages for pipx_shared.pth", code="stage_install_failed")
        (staged_sps[0] / "pipx_shared.pth").write_text(lines[0] + "\n", encoding="utf-8")
        break
