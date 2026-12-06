"""Key errors and the strict registry read shared by the key store (ADR-0017).

A leaf: stdlib only, imports nothing from ``brain``, so ``vault_paths``, the key
store and the audit chain can all use it without an import cycle.
``brain.auditing.keys`` and ``brain.security.keystore`` re-export the errors.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


FILE_NAMES = {"signing": "audit-signing-key.pem", "encryption": "encryption-key.b64"}
STAGING_PREFIX = ".keystore-staging-"


def is_key_file_name(name: str) -> bool:
    """A fixed key file name or a staging file: never copied, never deleted by a sweep.
    Case-folded: the macOS disk opens a key file under any letter case."""
    name = name.casefold()
    return name in FILE_NAMES.values() or name.startswith(STAGING_PREFIX)


def _names_key_file(path: str) -> bool:
    """By its own name, or by the name of the file a link points to."""
    if is_key_file_name(os.path.basename(path)):
        return True
    return os.path.islink(path) and is_key_file_name(os.path.basename(os.path.realpath(path)))


def refuse_key_files_in(tree: str | os.PathLike[str], *, follow: bool = False) -> None:
    """Refuse a tree about to be mounted or copied onto a mount that holds a key
    file by name: this also covers a key folder that no key-use record names.
    A caller whose copy follows folder links passes ``follow``."""
    seen: set[str] = set()
    for top, dirs, files in os.walk(tree, followlinks=follow):
        if os.path.realpath(top) in seen:  # a link loop
            dirs.clear()
            continue
        seen.add(os.path.realpath(top))
        for name in (*dirs, *files):
            if _names_key_file(os.path.join(top, name)):
                raise KeystoreError(f"{tree} holds the key file {os.path.join(top, name)}. "
                                    "Move the key folder out of that tree.")


class AuditError(RuntimeError):
    pass


class KeyUnavailable(AuditError):
    """No usable signing key. Fail closed."""


class KeystoreError(KeyUnavailable):
    """The key store refused a file or folder. The message names it and the fix."""


def brainiac_home() -> Path:
    """``$BRAINIAC_HOME`` read at CALL time (default ``~/.brainiac``)."""
    return Path(os.environ.get("BRAINIAC_HOME") or Path.home() / ".brainiac")


def registry_rows() -> list[dict]:
    """The host workspace registry rows. An absent file is an empty registry; a
    file that cannot be read or parsed RAISES (``setup.workspaces._load`` treats
    it as empty, which a key decision must not)."""
    path = brainiac_home() / "workspaces.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise ValueError(f"{path} is not a workspace registry: {exc}") from exc
    rows = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError(f"{path} is not a workspace registry")
    return rows


def writable_registry(path: Path) -> dict:
    """The whole registry, for a writer. An absent file is empty; one that cannot be
    parsed RAISES, so no writer saves a partial list over it (ADR-0017)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.setdefault("entries", []) if isinstance(data, dict) else None
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError("no list of entry rows")
    except FileNotFoundError:
        return {"entries": []}
    except ValueError as exc:
        raise KeystoreError(f"{path} cannot be parsed as a workspace registry ({exc}). "
                            "Nothing was written; repair or restore that file.") from exc
    return data


def key_use_records() -> list[dict]:
    """Every key-use record (ADR-0017 §4.11). An unreadable one RAISES: a key
    folder it names could not be refused."""
    seen = brainiac_home() / "keystore-seen"
    out = []
    for path in sorted(seen.glob("*--*.json")) if seen.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or not data.get("key_folder"):
            raise KeystoreError(f"unreadable key-use record {path}; remove it by hand")
        out.append(data)
    return out


def recorded_key_folders() -> list[Path]:
    return sorted({Path(r["key_folder"]) for r in key_use_records()})
