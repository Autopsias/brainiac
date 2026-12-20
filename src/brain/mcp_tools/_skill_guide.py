"""Verified engine skill guide reader and native MCP Skills extension (GUIDES-01).

Serves packaged skill guides and supporting files from one verified engine
source for ``skill_guide``, ``brain skill-guide``, ``skills/list``,
``skills/get``, and ``resources/read`` on listed ``skill://brainiac/...`` URIs.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from importlib import metadata as importlib_metadata
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any

from .. import classification as cls
from .._support import skill_pointers
from .._support.mcp_profiles import (
    PROFILE_GUIDE_ONLY,
    PROFILE_INTERACTIVE,
    effective_profile,
    is_access_revoked,
)
from .._support.mount_rules import proven_off_all_mounts
from .._version import __version__ as RUNNING_VERSION
from ._catalog import Principal, resolve_principal
from ._results import SafeResultError, decode_cursor, encode_cursor

SKILLS_EXTENSION_KEY = "io.modelcontextprotocol/skills"
SKILLS_PROTOCOL_VERSION = "2026-07-28"
SKILL_URI_PREFIX = "skill://brainiac/"
SKILLS_DISABLE_ENV_VAR = "BRAIN_MCP_SKILLS_DISABLED"
SKILLS_TTL_ENV_VAR = "BRAIN_MCP_SKILLS_TTL_MS"
SKILLS_SUPPRESSED_ENV_VAR = "BRAIN_MCP_SUPPRESSED_SKILLS"
SKILLS_PUBKEY_ENV_VAR = "BRAIN_SKILLS_PUBLIC_KEY"
SKILL_MANIFEST_REL = "_assets/skills-manifest.json"

DEFAULT_SKILLS_TTL_MS = 60_000
MAX_SKILLS_TTL_MS = 300_000
DEFAULT_SKILLS_PAGE_SIZE = 20
MAX_SKILLS_PAGE_SIZE = 50
MAX_SKILL_FILE_BYTES = 1024 * 1024

NATIVE_SKILLS_PROFILES: frozenset[str] = frozenset({
    PROFILE_INTERACTIVE,
    PROFILE_GUIDE_ONLY,
})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SAFE_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)


def canonical_manifest_bytes(manifest: dict[str, Any]) -> bytes:
    """Deterministic UTF-8 JSON bytes used for Ed25519 signing and verification."""
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_skills_manifest(manifest: dict[str, Any], private_key_bytes: bytes) -> dict[str, Any]:
    """Return an Ed25519-signed skills manifest envelope."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    key = Ed25519PrivateKey.from_private_bytes(private_key_bytes)
    pub_hex = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    sig_hex = key.sign(canonical_manifest_bytes(manifest)).hex()
    return {"manifest": manifest, "public_key": pub_hex, "signature": sig_hex}


def _mime_for_path(relpath: str) -> str:
    if relpath.endswith(".md"):
        return "text/markdown"
    if relpath.endswith(".json"):
        return "application/json"
    if relpath.endswith((".yaml", ".yml")):
        return "text/yaml"
    guessed, _ = mimetypes.guess_type(relpath)
    return guessed or "text/plain"


def _read_regular_file(
    path: Path,
    *,
    root: Path,
    vault: Path | str | None,
    check_mounts: bool = True,
) -> bytes:
    """Read a regular non-symlink file proven off mounts and inside ``root``."""
    if path.is_symlink():
        raise ValueError("The engine must use its own package files.")
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("The engine must use its own package files.")
    if st.st_size > MAX_SKILL_FILE_BYTES:
        raise ValueError("Packaged skill file exceeds maximum allowed size.")
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("The engine must use its own package files.")
    if check_mounts and proven_off_all_mounts(resolved, vault, what="engine asset") != resolved:
        raise ValueError("The engine must use its own package files.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(resolved, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SKILL_FILE_BYTES:
            raise ValueError("The engine must use its own package files.")
        return stream.read()


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}
    out: dict[str, str] = {}
    for raw_line in match.group(1).splitlines():
        if ":" not in raw_line or raw_line.startswith((" ", "\t", "-")):
            continue
        key, value = raw_line.split(":", 1)
        out[key.strip()] = value.strip().strip("\"'")
    return out


def _safe_relpath(relpath: str) -> str:
    if (
        not isinstance(relpath, str)
        or not relpath
        or "\\" in relpath
        or "\x00" in relpath
        or "?" in relpath
        or "#" in relpath
    ):
        raise ValueError("invalid_skill_path: illegal path characters")
    parsed = PurePosixPath(relpath)
    if parsed.as_posix() != relpath or parsed.is_absolute() or ".." in parsed.parts:
        raise ValueError("invalid_skill_path: traversal or non-canonical path")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parsed.parts):
        raise ValueError("invalid_skill_path: hidden or empty path segment")
    return relpath


def _scan_skill_dir(
    skill_dir: Path,
    *,
    skills_root: Path,
    vault: Path | str | None,
    check_mounts: bool = True,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    name = skill_dir.name
    if not _SAFE_SKILL_NAME_RE.match(name) or skill_dir.is_symlink():
        raise ValueError(f"invalid_skill_bundle: unsafe skill directory {name!r}")
    files_meta: dict[str, dict[str, Any]] = {}
    file_bytes: dict[str, bytes] = {}
    for item in sorted(skill_dir.rglob("*")):
        if item.is_symlink():
            raise ValueError("The engine must use its own package files.")
        if item.is_dir():
            continue
        rel = _safe_relpath(item.relative_to(skill_dir).as_posix())
        raw = _read_regular_file(item, root=skills_root, vault=vault, check_mounts=check_mounts)
        raw.decode("utf-8")
        files_meta[rel] = {
            "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mime_type": _mime_for_path(rel),
        }
        file_bytes[rel] = raw
    if "SKILL.md" not in file_bytes:
        raise ValueError(f"invalid_skill_bundle: skill {name!r} is missing SKILL.md")
    guide_str = file_bytes["SKILL.md"].decode("utf-8")
    if not guide_str.strip():
        raise ValueError("The installed guide is empty.")
    fm = _parse_frontmatter(guide_str)
    if fm.get("name") != name or not fm.get("description"):
        raise ValueError(f"invalid_skill_bundle: skill {name!r} frontmatter missing name/description")
    entry = {
        "name": name,
        "description": fm["description"],
        "guide_sha256": files_meta["SKILL.md"]["sha256"],
        "guide_size": files_meta["SKILL.md"]["size"],
        "files": files_meta,
    }
    return entry, file_bytes


def build_skills_manifest(
    skills_root: Path,
    version: str,
    *,
    allowed_names: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Build a deterministic manifest of all packaged skills and supporting files."""
    resolved_root = skills_root.resolve()
    if not resolved_root.is_dir():
        raise ValueError(f"missing_skill_bundle: packaged skills directory missing at {resolved_root}")
    names_filter = set(allowed_names) if allowed_names is not None else None
    skills: dict[str, dict[str, Any]] = {}
    for entry_dir in sorted(resolved_root.iterdir()):
        if not entry_dir.is_dir() or entry_dir.name.startswith("."):
            continue
        if names_filter is not None and entry_dir.name not in names_filter:
            continue
        meta, _ = _scan_skill_dir(entry_dir, skills_root=resolved_root, vault=None, check_mounts=False)
        skills[entry_dir.name] = meta
    if not skills:
        raise ValueError("missing_skill_bundle: no packaged skills found")
    return {"format": 1, "version": version, "skills": skills}


def _verify_manifest_envelope(
    raw_data: dict[str, Any],
    *,
    expected_version: str,
    trusted_pubkey_hex: str | None,
) -> dict[str, Any]:
    has_sig = "signature" in raw_data or "public_key" in raw_data
    if trusted_pubkey_hex and not has_sig:
        raise ValueError("unsigned_skill_release: signed skills manifest is required")
    if has_sig:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        pub_hex = str(raw_data.get("public_key") or "").strip().lower()
        sig_hex = str(raw_data.get("signature") or "").strip().lower()
        manifest = raw_data.get("manifest")
        if not isinstance(manifest, dict) or not pub_hex or not sig_hex:
            raise ValueError("invalid_skill_signature: malformed signed skills manifest")
        if trusted_pubkey_hex and not hmac.compare_digest(pub_hex, trusted_pubkey_hex.lower()):
            raise ValueError("invalid_skill_signature: untrusted release signing key")
        try:
            key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex))
            key.verify(bytes.fromhex(sig_hex), canonical_manifest_bytes(manifest))
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise ValueError("invalid_skill_signature: skills manifest signature verification failed") from exc
    else:
        manifest = raw_data
    if manifest.get("format") != 1 or manifest.get("version") != expected_version:
        raise ValueError("stale_skill_version: skills manifest version does not match installed release")
    if not isinstance(manifest.get("skills"), dict) or not manifest["skills"]:
        raise ValueError("invalid_skill_bundle: skills manifest has no skills")
    return manifest


def _verify_wheel_record(package_root: Path, disk_files: dict[str, bytes]) -> None:
    """When running from an installed wheel, verify every skill file against dist-info RECORD."""
    try:
        dist = importlib_metadata.distribution("brainiac-cli")
    except importlib_metadata.PackageNotFoundError:
        return
    skills_root = (package_root / "_assets" / "skills").resolve()
    try:
        located = Path(str(dist.locate_file("brain/_assets/skills"))).resolve()
    except Exception:  # noqa: BLE001
        return
    if located != skills_root:
        return
    prefix = "brain/_assets/skills/"
    recorded: dict[str, str] = {}
    for entry in dist.files or ():
        rel = str(entry).replace("\\", "/")
        if not rel.startswith(prefix):
            continue
        sub = rel[len(prefix):]
        if not entry.hash or entry.hash.mode != "sha256":
            raise ValueError(f"tampered_skill_file: wheel RECORD missing sha256 for {sub}")
        recorded[sub] = entry.hash.value
    if not recorded:
        return
    missing = sorted(set(recorded) - set(disk_files))
    if missing:
        raise ValueError(f"omitted_skill_file: missing wheel skill file(s): {', '.join(missing)}")
    unlisted = sorted(set(disk_files) - set(recorded))
    if unlisted:
        raise ValueError(f"unlisted_skill_file: unlisted skill file(s): {', '.join(unlisted)}")
    for sub, expected_b64 in recorded.items():
        actual_b64 = base64.urlsafe_b64encode(hashlib.sha256(disk_files[sub]).digest()).rstrip(b"=").decode("ascii")
        if not hmac.compare_digest(actual_b64, expected_b64):
            raise ValueError(f"tampered_skill_file: wheel hash mismatch for {sub}")


def _verify_manifest_against_disk(
    manifest: dict[str, Any],
    scanned: dict[str, tuple[dict[str, Any], dict[str, bytes]]],
) -> None:
    expected_skills = manifest["skills"]
    missing_skills = sorted(set(expected_skills) - set(scanned))
    if missing_skills:
        raise ValueError(f"omitted_skill_file: missing skill(s): {', '.join(missing_skills)}")
    unlisted_skills = sorted(set(scanned) - set(expected_skills))
    if unlisted_skills:
        raise ValueError(f"unlisted_skill_file: unlisted skill(s): {', '.join(unlisted_skills)}")
    for name, expected in expected_skills.items():
        actual_meta, _ = scanned[name]
        if actual_meta["description"] != expected.get("description"):
            raise ValueError(f"tampered_skill_file: description mismatch for {name!r}")
        exp_files = expected.get("files") or {}
        act_files = actual_meta["files"]
        missing = sorted(set(exp_files) - set(act_files))
        if missing:
            raise ValueError(f"omitted_skill_file: skill {name!r} missing {', '.join(missing)}")
        unlisted = sorted(set(act_files) - set(exp_files))
        if unlisted:
            raise ValueError(f"unlisted_skill_file: skill {name!r} has unlisted {', '.join(unlisted)}")
        for rel, exp_info in exp_files.items():
            act_info = act_files[rel]
            if act_info["size"] != exp_info.get("size") or not hmac.compare_digest(
                act_info["sha256"], str(exp_info.get("sha256") or "")
            ):
                raise ValueError(f"tampered_skill_file: digest or size mismatch for {name}/{rel}")


def _read_version_file(path: Path) -> str | None:
    match = re.search(r'(?m)^__version__\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"))
    return match.group(1).strip() if match else None


def _scan_package_skills(
    skills_root: Path, vault: Path | str | None,
) -> tuple[dict[str, tuple[dict[str, Any], dict[str, bytes]]], dict[str, bytes]]:
    scanned: dict[str, tuple[dict[str, Any], dict[str, bytes]]] = {}
    disk_files: dict[str, bytes] = {}
    for entry_dir in sorted(skills_root.iterdir()):
        if entry_dir.name.startswith("."):
            continue
        if entry_dir.is_symlink() or not entry_dir.is_dir():
            raise ValueError("The engine must use its own package files.")
        meta, fbytes = _scan_skill_dir(entry_dir, skills_root=skills_root, vault=vault)
        scanned[entry_dir.name] = (meta, fbytes)
        for rel, raw in fbytes.items():
            disk_files[f"{entry_dir.name}/{rel}"] = raw
    return scanned, disk_files


def _verify_skills_manifest_if_present(
    base: Path,
    version: str,
    scanned: dict[str, tuple[dict[str, Any], dict[str, bytes]]],
    vault: Path | str | None,
) -> None:
    trusted_pubkey = os.environ.get(SKILLS_PUBKEY_ENV_VAR, "").strip() or None
    manifest_path = base / SKILL_MANIFEST_REL
    if manifest_path.exists() or manifest_path.is_symlink():
        raw_manifest = _read_regular_file(manifest_path, root=base, vault=vault)
        try:
            parsed = json.loads(raw_manifest.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid_skill_bundle: corrupt skills manifest") from exc
        manifest = _verify_manifest_envelope(
            parsed, expected_version=version, trusted_pubkey_hex=trusted_pubkey,
        )
        _verify_manifest_against_disk(manifest, scanned)
    elif trusted_pubkey:
        raise ValueError("unsigned_skill_release: signed skills manifest is required")


def _build_skill_catalog(
    version: str, scanned: dict[str, tuple[dict[str, Any], dict[str, bytes]]],
) -> dict[str, dict[str, Any]]:
    catalog: dict[str, dict[str, Any]] = {}
    for name, (meta, fbytes) in sorted(scanned.items()):
        files_list = [
            {
                "path": rel,
                "uri": f"{SKILL_URI_PREFIX}{name}/{rel}",
                "size": info["size"],
                "sha256": info["sha256"],
                "mimeType": info["mime_type"],
            }
            for rel, info in sorted(meta["files"].items())
        ]
        catalog[name] = {
            "id": name,
            "name": name,
            "description": meta["description"],
            "version": version,
            "guide_sha256": meta["guide_sha256"],
            "guide_size": meta["guide_size"],
            "instructions": fbytes["SKILL.md"].decode("utf-8"),
            "frontmatter": {"name": name, "description": meta["description"]},
            "files": files_list,
            "_file_bytes": fbytes,
        }
    return catalog


def _load_verified_skills(
    vault: Path | str | None = None,
    *,
    package_root: Path | str | None = None,
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Load and verify all packaged skills from the active engine package."""
    base = Path(package_root).resolve() if package_root is not None else skill_pointers._PACKAGE.resolve()
    if proven_off_all_mounts(base, vault, what="engine asset") != base:
        raise ValueError("The engine must use its own package files.")
    version_path = base / "_version.py"
    if version_path.is_symlink() or not version_path.is_file():
        raise ValueError("Cannot read the host-only Brainiac package files.")
    if proven_off_all_mounts(version_path, vault, what="engine asset") != version_path:
        raise ValueError("The engine must use its own package files.")
    version = _read_version_file(version_path)
    if not version:
        raise ValueError("Cannot read the installed Brainiac version.")

    skills_root = base / "_assets" / "skills"
    if skills_root.is_symlink() or not skills_root.is_dir():
        raise ValueError("Cannot read the host-only Brainiac package files.")
    if proven_off_all_mounts(skills_root, vault, what="engine asset") != skills_root:
        raise ValueError("The engine must use its own package files.")

    scanned, disk_files = _scan_package_skills(skills_root, vault)
    _verify_skills_manifest_if_present(base, version, scanned, vault)
    _verify_wheel_record(base, disk_files)
    return version, _build_skill_catalog(version, scanned)


def read_guide(name: str | None, vault: Path | str | None = None) -> dict[str, str | None]:
    """Read packaged files on every call. Never return vault content."""
    if not isinstance(name, str) or not _SAFE_SKILL_NAME_RE.match(name):
        raise ValueError(f"Unknown skill. Valid names: {', '.join(skill_pointers.ALL_SKILLS)}")
    try:
        version, catalog = _load_verified_skills(vault)
    except ValueError as exc:
        msg = str(exc)
        if any(
            code in msg
            for code in (
                "unsigned_skill_release",
                "invalid_skill_signature",
                "tampered_skill_file",
                "omitted_skill_file",
                "unlisted_skill_file",
                "stale_skill_version",
                "empty",
                "package files",
                "host-only",
                "installed Brainiac version",
            )
        ):
            raise
        raise ValueError("Cannot read the host-only Brainiac package files.") from None
    except (OSError, RuntimeError, UnicodeError):
        raise ValueError("Cannot read the host-only Brainiac package files.") from None

    entry = catalog.get(name)
    if entry is None:
        raise ValueError(f"Unknown skill. Valid names: {', '.join(skill_pointers.ALL_SKILLS)}")
    result: dict[str, str | None] = {
        "name": name,
        "text": entry["instructions"],
        "disk_version": version,
        "running_version": RUNNING_VERSION,
    }
    if version != RUNNING_VERSION:
        result["message"] = "Please restart Claude Desktop when convenient."
    return result


def dispatch_skill_guide(tool: str, args: dict, *, core: Any, max_tier: str) -> dict:
    return read_guide(args.get("name"), core.vault)


def skills_ttl_ms() -> int:
    """Bounded cache lifetime in milliseconds for native MCP skill responses."""
    raw = os.environ.get(SKILLS_TTL_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_SKILLS_TTL_MS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_SKILLS_TTL_MS
    return max(0, min(value, MAX_SKILLS_TTL_MS))


def suppressed_skills(server: Any = None) -> frozenset[str]:
    """Host-configured native skill names suppressed to prevent duplicate routes."""
    out: set[str] = set()
    if server is not None:
        configured = getattr(server, "_brain_suppressed_skills", None)
        if configured:
            out.update(str(x).strip() for x in configured if str(x).strip())
    raw = os.environ.get(SKILLS_SUPPRESSED_ENV_VAR, "").strip()
    if raw:
        out.update(part.strip() for part in raw.split(",") if part.strip())
    return frozenset(out)


def skills_enabled(server: Any, *, protocol: str | None = None) -> bool:
    """True only for authorized host profiles on protocol 2026-07-28 when unrevoked."""
    if server is None or is_access_revoked(server):
        return False
    if bool(getattr(server, "_brain_skills_disabled", False)):
        return False
    if os.environ.get(SKILLS_DISABLE_ENV_VAR, "").strip().lower() in _TRUTHY:
        return False
    if getattr(server, "_brain_role", "host") != "host":
        return False
    if effective_profile(getattr(server, "_brain_profile", None)) not in NATIVE_SKILLS_PROFILES:
        return False
    if protocol is not None and protocol != SKILLS_PROTOCOL_VERSION:
        return False
    return True


def skills_extension_advertisement(server: Any, *, protocol: str | None) -> dict[str, dict[str, Any]]:
    """Return the Skills extension capability map for ``server/discover`` when enabled."""
    if not skills_enabled(server, protocol=protocol):
        return {}
    return {
        SKILLS_EXTENSION_KEY: {
            "version": SKILLS_PROTOCOL_VERSION,
            "list": True,
            "get": True,
            "resources": True,
            "uriPrefix": SKILL_URI_PREFIX,
        }
    }


def _skill_summary(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": entry["id"],
        "name": entry["name"],
        "description": entry["description"],
        "version": entry["version"],
        "guideSha256": entry["guide_sha256"],
        "guideSize": entry["guide_size"],
        "files": entry["files"],
    }


def _require_skills_access(server: Any, *, protocol: str | None) -> tuple[str, Principal]:
    if is_access_revoked(server):
        raise PermissionError("[revoked_access] MCP access has been revoked")
    if not skills_enabled(server, protocol=protocol):
        raise PermissionError(
            f"[skills_disabled] native MCP skills are not enabled for profile "
            f"{effective_profile(getattr(server, '_brain_profile', None))!r} on protocol {protocol!r}"
        )
    eff_profile = effective_profile(getattr(server, "_brain_profile", None))
    principal = resolve_principal(
        role=getattr(server, "_brain_role", "host"),
        client_scope=eff_profile,
        default_max_tier=cls.HOST_MCP_DEFAULT_MAX_TIER,
    )
    return eff_profile, principal


def broker_list_skills(
    server: Any,
    *,
    cursor: str | None = None,
    limit: int | None = None,
    protocol: str | None = None,
) -> dict[str, Any]:
    """Handle ``skills/list`` with stable identities, pagination, and bounded TTL."""
    eff_profile, principal = _require_skills_access(server, protocol=protocol)
    version, catalog = _load_verified_skills(getattr(server, "_brain_vault", None))
    suppressed = suppressed_skills(server)
    visible = [entry for name, entry in sorted(catalog.items()) if name not in suppressed]

    page_size = DEFAULT_SKILLS_PAGE_SIZE if limit is None else max(1, min(int(limit), MAX_SKILLS_PAGE_SIZE))
    digest = hashlib.sha256(
        json.dumps([s["guide_sha256"] for s in visible]).encode("utf-8")
    ).hexdigest()
    query_args = {"version": version, "profile": eff_profile, "digest": digest, "limit": page_size}
    cursor_key = getattr(server, "_brain_cursor_key", b"brain-skills-cursor")
    offset = 0
    if cursor is not None:
        try:
            offset = decode_cursor(
                cursor,
                key=cursor_key,
                tool="skills/list",
                principal=principal,
                query_args=query_args,
            )
        except SafeResultError as exc:
            raise ValueError(str(exc)) from exc
        if offset >= len(visible):
            raise ValueError("invalid_cursor: pagination offset out of range")

    page = visible[offset : offset + page_size]
    next_offset = offset + len(page)
    out: dict[str, Any] = {
        "skills": [_skill_summary(entry) for entry in page],
        "resultType": "complete",
        "ttlMs": skills_ttl_ms(),
        "cacheScope": "private",
    }
    if next_offset < len(visible):
        out["nextCursor"] = encode_cursor(
            key=cursor_key,
            tool="skills/list",
            offset=next_offset,
            principal=principal,
            query_args=query_args,
        )
    return out


def broker_get_skill(
    server: Any,
    *,
    name: str,
    protocol: str | None = None,
) -> dict[str, Any]:
    """Handle ``skills/get`` for one verified, non-suppressed packaged skill."""
    _require_skills_access(server, protocol=protocol)
    if not isinstance(name, str) or not _SAFE_SKILL_NAME_RE.match(name):
        raise ValueError("unknown_skill: invalid skill name")
    version, catalog = _load_verified_skills(getattr(server, "_brain_vault", None))
    if name in suppressed_skills(server) or name not in catalog:
        raise ValueError(f"unknown_skill: skill {name!r} is not available in release {version}")
    entry = catalog[name]
    skill_obj = {
        **_skill_summary(entry),
        "instructions": entry["instructions"],
        "frontmatter": entry["frontmatter"],
    }
    return {
        "skill": skill_obj,
        "resultType": "complete",
        "ttlMs": skills_ttl_ms(),
        "cacheScope": "private",
    }


def is_skill_resource_uri(uri: Any) -> bool:
    """True only for URIs under the fixed packaged skill prefix."""
    return str(uri).startswith(SKILL_URI_PREFIX)


def broker_read_skill_resource(
    server: Any,
    uri: Any,
    *,
    protocol: str | None = None,
) -> list[Any]:
    """Serve one verified listed skill file for ``resources/read`` (separate from UI view)."""
    from mcp.server.lowlevel.helper_types import ReadResourceContents
    from mcp.server.mcpserver.exceptions import ResourceError

    uri_str = str(uri)
    if not is_skill_resource_uri(uri_str):
        raise ResourceError("requested resource URI is not on the packaged skill allowlist")
    try:
        _require_skills_access(server, protocol=protocol)
        rest = uri_str[len(SKILL_URI_PREFIX):]
        if "/" not in rest:
            raise ValueError("invalid_skill_uri: missing file path")
        skill_name, relpath = rest.split("/", 1)
        if not _SAFE_SKILL_NAME_RE.match(skill_name):
            raise ValueError("invalid_skill_uri: unsafe skill name")
        relpath = _safe_relpath(relpath)
        version, catalog = _load_verified_skills(getattr(server, "_brain_vault", None))
        if skill_name in suppressed_skills(server) or skill_name not in catalog:
            raise ValueError(f"unknown_skill: skill {skill_name!r} is not available")
        entry = catalog[skill_name]
        fmeta = next((f for f in entry["files"] if f["path"] == relpath), None)
        if fmeta is None:
            raise ValueError(f"unlisted_skill_file: {relpath!r} is not listed for {skill_name!r}")
        raw = entry["_file_bytes"][relpath]
        return [
            ReadResourceContents(
                content=raw.decode("utf-8"),
                mime_type=fmeta["mimeType"],
                meta={
                    "brainiac": {
                        "skill": skill_name,
                        "path": relpath,
                        "size": fmeta["size"],
                        "sha256": fmeta["sha256"],
                        "version": version,
                        "read_only": True,
                    }
                },
            )
        ]
    except Exception as exc:  # noqa: BLE001 — fail closed as MCP ResourceError
        raise ResourceError(str(exc)) from exc
