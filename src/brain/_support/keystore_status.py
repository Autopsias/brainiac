"""``brain keystore status``: what the key store holds, read-only (ADR-0017 §4.1).

Never imports, repairs or runs a key command, and never returns key material:
only labels, paths, verdicts and SHA-256 fingerprints.
"""
from __future__ import annotations

import json
import os
import platform
import plistlib
import subprocess
from pathlib import Path
from typing import Any, Sequence

from . import keystore as _ks
from .key_support import KeystoreError, registry_rows

ENV = {"signing": ("BRAIN_AUDIT_KEY_PEM", "BRAIN_AUDIT_KEY_CMD"),
       "encryption": ("BRAIN_ENCRYPTION_KEY", "BRAIN_ENCRYPTION_KEY_CMD")}


def manifest_encrypted(path: str | os.PathLike[str]) -> bool:
    """Does this backup manifest record ``encrypted: true``? Raises ValueError."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data["encrypted"] is True
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{path} is not a readable backup manifest") from exc


def legacy_entry(kind: str) -> tuple[str | None, str]:
    """``(source label, "yes" | "no" | "unreadable")`` for the old OS-store entry."""
    identity = _ks.legacy_identity(kind)
    service = identity["service"]
    for read, store in ((_ks.legacy_keychain, "keychain"),
                        (_ks.legacy_credential_manager, "credential-manager")):
        try:
            if (read(service, identity["account"]) or b"").strip():
                return f"{store}:{service}", "yes"
        except KeystoreError:
            return f"{store}:{service}", "unreadable"
    return None, "no"


def _owner_only(path: Path) -> bool:
    folder = _ks.key_dir()
    try:
        if _ks._is_windows():
            _ks._check_windows(None, folder)
            fd = os.open(str(path), os.O_RDONLY)
            try:
                _ks._check_windows(fd, path)
            finally:
                os.close(fd)
        else:
            _ks._check_posix(os.stat(folder), folder)
            _ks._check_posix(os.stat(path), path)
    except (KeystoreError, OSError):
        return False
    return True


def file_block(kind: str) -> dict[str, Any]:
    """The key FILE alone, whatever source would win."""
    path = _ks.key_path(kind)
    block: dict[str, Any] = {"present": os.path.lexists(path), "owner_only": None,
                             "valid": False, "fingerprint": None}
    if not block["present"]:
        return block
    block["owner_only"] = _owner_only(path)
    try:
        payload = _ks.read_key(kind)
        if payload is not None:
            block.update(valid=True, fingerprint=_ks.fingerprint(kind, payload))
    except KeystoreError as exc:
        block["error"] = str(exc)
    return block


def _managed() -> bool:
    # config.is_managed's test; this leaf package cannot import config (cycle).
    return os.environ.get("BRAIN_MANAGED", "").strip().lower() in ("1", "true", "yes", "on")


def _source(kind: str, present: bool, legacy: str | None) -> str:
    """The label a resolve would use now, found without running anything."""
    if not _managed():
        for var in ENV[kind]:
            if os.environ.get(var):
                return f"env:{var}"
    if present:
        return _ks.source_label(kind)
    return legacy or "none"


def os_backup(folder: Path) -> str:
    """``included`` / ``excluded`` / ``unknown``. Reports only; changes nothing."""
    if platform.system() != "Darwin":
        return "unknown"
    try:
        out = subprocess.run(["tmutil", "isexcluded", str(folder)],
                             capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    text = (out.stdout or b"").decode("utf-8", "replace")
    if out.returncode == 0 and text.startswith("["):
        return "excluded" if text.startswith("[Excluded]") else "included"
    return "unknown"


def _log_state(path: str) -> str:
    if not os.path.exists(path):
        return "absent"  # offline or never written: the chain check counts it as empty
    return "ok" if os.path.isfile(path) and os.access(path, os.R_OK) else "unreadable"


def audit_logs() -> list[dict[str, Any]]:
    """Every audit log the registry records, current and prior, with its state."""
    try:
        rows = registry_rows()
    except (OSError, ValueError):
        return [{"vault": None, "path": None, "prior": False, "state": "registry-unreadable"}]
    out: list[dict[str, Any]] = []
    for row in rows:
        vault = str(row.get("vault_path") or "")
        if not row.get("audit_log"):
            out.append({"vault": vault, "path": None, "prior": False, "state": "not-recorded"})
        logs = [(row.get("audit_log"), False),
                *((p, True) for p in row.get("prior_audit_logs") or [])]
        out += [{"vault": vault, "path": str(p), "prior": prior, "state": _log_state(str(p))}
                for p, prior in logs if p]
    return [e for i, e in enumerate(out) if e not in out[:i]]


def _required(kind: str, legacy_state: str, manifests: list[bool]) -> str:
    if kind == "signing" or legacy_state == "yes" or any(manifests):
        return "yes"
    return "no" if manifests and legacy_state == "no" else "unknown"


def status(manifests: Sequence[str | os.PathLike[str]] = ()) -> dict[str, Any]:
    encrypted = [manifest_encrypted(m) for m in manifests]
    folder = _ks.key_dir()
    report: dict[str, Any] = {"key_folder": str(folder), "os_backup": os_backup(folder),
                              "audit_logs": audit_logs()}
    for kind in _ks.FILE_NAMES:
        block = file_block(kind)
        label, state = legacy_entry(kind)
        if state == "no":
            legacy = "none"
        elif state == "unreadable":
            legacy = "unreadable"
        else:
            legacy = "present" if block["present"] else "legacy-only"
        report[kind] = {
            "source": _source(kind, block["present"], label), "path": str(_ks.key_path(kind)),
            "key_folder": str(folder), "valid": block["valid"],
            "owner_only": block["owner_only"], "fingerprint": block["fingerprint"],
            "required": _required(kind, state, encrypted), "legacy": legacy, "file": block}
    return report


PLIST_KEY = "BRAIN_AUDIT_KEY_PEM"


def plists_with_key() -> list[tuple[Path, str]]:
    """``(plist, its vault)`` for every LaunchAgent with a non-blank key entry; never the value."""
    folder = Path(os.environ.get("BRAIN_LAUNCH_AGENTS_DIR")
                  or Path.home() / "Library" / "LaunchAgents")
    found = []
    for path in sorted(folder.glob("*.plist")) if folder.is_dir() else []:
        try:
            with path.open("rb") as fh:
                env = plistlib.load(fh).get("EnvironmentVariables") or {}
            # An empty entry (the old installer rendered one) holds no key.
            if not str(env.get(PLIST_KEY) or "").strip():
                continue
            vault = env.get("BRAIN_VAULT") or "<vault>"
        except Exception:  # noqa: BLE001 — another program's unreadable plist
            continue
        found.append((path, vault))
    return found
