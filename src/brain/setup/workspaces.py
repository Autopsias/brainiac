#!/usr/bin/env python3
"""Shared workspace registry helper (SF-01 §2) — flock-guarded read-modify-write
over ``~/.brainiac/workspaces.json``.

This is the ONE place any lifecycle skill/script touches the registry. s02
(`/brainiac-install`) writes the host entry through it; s03 (`/brainiac-update`)
and s04 (`/brainiac-cowork-setup`) must import this module rather than
reinvent locking or the schema.

Lived at ``tools/workspace_registry.py`` until 2026-08-17 (PRV-10): the
provision drain runs from the INSTALLED engine, which has no checkout to
import the tools copy from — the S07 "not wheel-packaged" gap. The module
now ships in the wheel; ``tools/workspace_registry.py`` is a re-export shim
so existing skill imports keep working.

Schema (design note: docs/install/plugin-distribution.md §2):
    {
      "version": 1,
      "entries": [
        {
          "vault_path": "<realpath>",
          "workspace_path": "<realpath>",
          "target": "host" | "cowork-vm",
          "audit_log": "<absolute path of this vault's audit chain, ADR-0017 §4.8>",
          "host": "<hostname>",
          "arch": "<platform.machine()>",
          "model_dir": "...",
          "snapshot_dir": "...",
          "staged_at": "<iso8601>",
          "last_refreshed": "<iso8601>"
        }
      ]
    }

Upsert key = (host, arch, target, realpath(vault_path), realpath(workspace_path)).
Concurrency: exclusive flock on workspaces.lock around the whole
read-modify-write, then write to a .tmp file + atomic rename.
"""
from __future__ import annotations

import os
import platform
import socket
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator, Optional

from .._support.key_support import KeystoreError, brainiac_home, refuse_key_files_in, writable_registry
from .._support.vault_paths import refuse_key_folder_overlap
from ..runtime.pathkey import real_key
from ..auditing.key_import import _derived_audit_log, backfill_audit_logs as backfill_audit_logs
from ..atomic_temp import write_json_atomic

REGISTRY_VERSION = 1

# Only for the brainiac-uninstall skill, which imports the two paths in a fresh
# process. Functions here resolve their default at call time instead.
BRAINIAC_HOME = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
REGISTRY_PATH = BRAINIAC_HOME / "workspaces.json"
LOCK_PATH = BRAINIAC_HOME / "workspaces.lock"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _locked(lock_path: Path) -> Generator[None, None, None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        if sys.platform == "win32":
            # ponytail: no fcntl on Windows; msvcrt.locking is the stdlib
            # equivalent. Retry loop with a short sleep — good enough for a
            # handful of lifecycle-skill invocations, not a high-throughput lock.
            import msvcrt

            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.1)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _load(path: Path) -> dict:
    data = writable_registry(path)  # raises on a file it cannot parse
    data.setdefault("version", REGISTRY_VERSION)
    migrated = False
    for entry in data["entries"]:
        if "host" not in entry or "arch" not in entry:
            entry["host"] = entry.get("host", socket.gethostname())
            entry["arch"] = entry.get("arch", platform.machine())
            migrated = True
        if "target" not in entry:
            entry["target"] = (
                "host"
                if entry.get("workspace_path") == entry.get("vault_path")
                else "cowork-vm"
            )
            migrated = True
    if migrated:
        data["version"] = REGISTRY_VERSION
    return data


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, data)


def _audit_log_for(rows: list[dict], vault_real: str) -> str:
    """What a (re-)registered row records. A vault new to the registry takes the
    derived path; an old row without one is only back-filled from a file that
    exists, so an unknown chain stays unknown (and blocks the key import)."""
    mine = [r for r in rows if real_key(r.get("vault_path", "")) == vault_real]
    for row in mine:
        if row.get("audit_log"):
            return str(row["audit_log"])
    # The override is this vault's only while it is being registered, and only
    # when $BRAIN_VAULT does not name another vault.
    derived = _derived_audit_log(vault_real, take_override=not mine and real_key(
        os.environ.get("BRAIN_VAULT") or vault_real) == vault_real)
    return derived if derived and (not mine or os.path.isfile(derived)) else ""


def _key(entry: dict) -> tuple:
    """THE upsert key. Paths go through ``pathkey.real_key`` (realpath + NFC),
    not ``realpath`` alone: macOS ``readdir`` returns an NFD spelling of a path
    this file stores in NFC, so a realpath-only comparison missed the existing
    row and appended a duplicate for the vault it already held."""
    return (
        entry.get("host"),
        entry.get("arch"),
        entry.get("target"),
        real_key(entry.get("vault_path", "")),
        real_key(entry.get("workspace_path", "")),
    )


def upsert_entry(
    vault_path: str,
    workspace_path: Optional[str] = None,
    target: str = "host",
    model_dir: Optional[str] = None,
    snapshot_dir: Optional[str] = None,
    registry_path: Optional[Path] = None,
    lock_path: Optional[Path] = None,
    extra: Optional[dict] = None,
) -> dict:
    """Insert or update one registry entry. Returns the written entry.

    ``workspace_path`` defaults to ``vault_path`` (the host case: workspace
    IS the vault). Realpath-normalizes both paths before matching the upsert
    key, so a relative/symlinked path passed twice still lands on one entry.

    ``snapshot_dir`` is where the install published the read-only snapshot.
    It exists because the path has to live HERE and not in one operator's
    shell: ``tools/cowork_workspace_install.sh`` honours ``$BRAIN_SNAPSHOT_DIR``,
    and ``brain update``'s later ``sync --publish`` did not carry it, so the two
    lanes could publish to two different directories and the VM would read a
    snapshot frozen at install day.

    THREE VALUES, NOT TWO (corrected 2026-08-30). The preservation branch below
    means ``None`` cannot also mean "the engine default" --- it would have no
    way to say "clear it", and an operator who moved the snapshot back to the
    default would keep publishing to the old path forever. So:

    * ``None``  -- "I do not know it": keep whatever the entry already holds.
    * ``""``    -- "the engine default", ``config.snapshot_dir()``: CLEAR it.
    * a path    -- stored as an ABSOLUTE, symlink-resolved path. A relative
      value resolves against whatever CWD ``brain update`` happens to run in,
      which on the attached workspace put the snapshot on the mount.

    An entry that predates the field reads as ``""``, i.e. the default, exactly
    as it always did.

    ``model_dir`` carries the SAME three values, and for the same reason. The
    preservation used to live in ``provision_wire`` as a read-then-upsert: the
    row was read OUTSIDE this lock, so a concurrent writer landing between the
    read and the upsert was overwritten with the stale value the reader had
    seen. Preserving here, under the lock that already serialises the write, is
    the only place where "keep what is there" can actually mean it.

    ``extra`` merges additional keys into the entry (``brain provision-local``
    records ``mcp_server_name``/``mcp_registered_at`` there). Omitting it never
    ERASES keys an earlier call wrote --- the update below is a key-wise
    ``dict.update``, not a replacement --- so a lane that does not know about a
    field leaves it alone, exactly as ``snapshot_dir=None`` does.
    """
    registry_path = registry_path or brainiac_home() / "workspaces.json"
    lock_path = lock_path or brainiac_home() / "workspaces.lock"
    vault_real = real_key(vault_path)
    workspace_real = real_key(workspace_path or vault_path)
    for root in (vault_real, workspace_real):  # a key folder in a VM-visible tree
        refuse_key_folder_overlap(root)
        refuse_key_files_in(root)  # a folder no key-use record names
    host = socket.gethostname()
    arch = platform.machine()
    now = _now_iso()

    with _locked(lock_path):
        data = _load(registry_path)
        new_entry = {
            "vault_path": vault_real,
            "workspace_path": workspace_real,
            "target": target,
            "host": host,
            "arch": arch,
            "model_dir": model_dir or "",
            # Absolute and symlink-resolved at the point of WRITE, so no later
            # reader has to guess which directory a relative value meant.
            "snapshot_dir": (real_key(snapshot_dir) if snapshot_dir else ""),
            "staged_at": now,
            "last_refreshed": now,
        }
        audit_log = _audit_log_for(data["entries"], vault_real)
        if audit_log:
            new_entry["audit_log"] = audit_log
        if extra:
            new_entry.update(extra)
        want_key = _key(new_entry)
        for entry in data["entries"]:
            if _key(entry) == want_key:
                new_entry["staged_at"] = entry.get("staged_at", now)  # preserve original stage time
                # A caller that does not KNOW the snapshot dir must not ERASE
                # it. `entry.update()` is a blind overwrite, so an upsert from
                # any lane that never learned the path (the host leg, a
                # provision drain) would blank a value the Cowork install
                # recorded, and `brain update` would silently fall back to the
                # engine default at the next refresh.
                # ...but an EXPLICIT "" is a caller saying "the engine
                # default", and that must clear. `snapshot_dir is None` is the
                # only "I do not know it" -- before 2026-08-30 both collapsed to
                # "" and the documented reset-to-default could not be performed.
                if snapshot_dir is None and entry.get("snapshot_dir"):
                    new_entry["snapshot_dir"] = entry["snapshot_dir"]
                if model_dir is None and entry.get("model_dir"):
                    new_entry["model_dir"] = entry["model_dir"]
                entry.update(new_entry)
                _write_atomic(registry_path, data)
                return entry
        data["entries"].append(new_entry)
        _write_atomic(registry_path, data)
        return new_entry


def list_entries(registry_path: Optional[Path] = None, target: Optional[str] = None) -> list[dict]:
    registry_path = registry_path or brainiac_home() / "workspaces.json"
    try:
        entries = _load(registry_path)["entries"]
    except KeystoreError:  # a reader shows no rows; every writer refuses
        return []
    if target is not None:
        entries = [e for e in entries if e.get("target") == target]
    return entries


def refresh_entries() -> list[dict]:
    """Refresh each Cowork destination once, even after the Mac changes hostname."""
    entries = list_entries()
    host = socket.gethostname()
    destinations = {}
    for i, entry in enumerate(entries):
        if entry.get("target") != "cowork-vm":
            continue
        # The registry stores canonical paths. Keep distinct publication targets.
        key = (entry.get("arch"), entry.get("vault_path"), entry.get("workspace_path"),
               entry.get("snapshot_dir") or "")
        if key not in destinations or entry.get("host") == host:
            destinations[key] = i
    selected = set(destinations.values())
    return [entry for i, entry in enumerate(entries)
            if entry.get("target") != "cowork-vm" or i in selected]


def touch_refreshed(
    vault_path: str,
    workspace_path: Optional[str] = None,
    target: str = "host",
    registry_path: Optional[Path] = None,
    lock_path: Optional[Path] = None,
) -> Optional[dict]:
    """Stamp ``last_refreshed`` on an existing entry (used by /brainiac-update)."""
    registry_path = registry_path or brainiac_home() / "workspaces.json"
    lock_path = lock_path or brainiac_home() / "workspaces.lock"
    vault_real = real_key(vault_path)
    workspace_real = real_key(workspace_path or vault_path)
    want_key = (socket.gethostname(), platform.machine(), target, vault_real, workspace_real)
    with _locked(lock_path):
        data = _load(registry_path)
        for entry in data["entries"]:
            if _key(entry) == want_key:
                entry["last_refreshed"] = _now_iso()
                _write_atomic(registry_path, data)
                return entry
    return None


def _demo() -> None:
    """ponytail self-check: single-writer upsert-is-idempotent smoke test."""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        reg = Path(td) / "workspaces.json"
        lock = Path(td) / "workspaces.lock"
        with tempfile.TemporaryDirectory() as vault_dir:
            e1 = upsert_entry(vault_dir, target="host", registry_path=reg, lock_path=lock)
            assert e1["target"] == "host"
            e2 = upsert_entry(vault_dir, target="host", registry_path=reg, lock_path=lock)
            entries = list_entries(registry_path=reg)
            assert len(entries) == 1, f"expected 1 entry after re-upsert, got {len(entries)}"
            assert e2["vault_path"] == os.path.realpath(vault_dir)
    print("OK: workspace_registry self-check passed")


if __name__ == "__main__":
    _demo()
