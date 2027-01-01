"""New-vault requests that wait for the owner (decision C1, 2027-01-01).

Read-only and light: ``brain alerts``, the exceptions page and the drain all
read this. Every path is derived from WHERE a marker sits; nothing inside the
marker, and no other sandbox-writable file, is read. "Approved" has one meaning:
the vault is in the host's private workspace registry.
"""
from __future__ import annotations

import hashlib
import os
import shlex
from pathlib import Path
from typing import Any, Optional

from ..runtime.pathkey import real_key
from . import workspaces

REQUEST_NAME = "provision-request.json"


def registered(entries: list[dict]) -> tuple[set[Path], set[Path]]:
    """(scan roots, registered vault realpaths) from the registry."""
    roots: set[Path] = set()
    vaults: set[Path] = set()
    for e in entries:
        ws = e.get("workspace_path") or ""
        vp = e.get("vault_path") or ""
        if ws:
            roots.add(Path(real_key(ws)).parent)
        if vp:
            # THE key (realpath + NFC): macOS `readdir` hands the drain an NFD
            # spelling of a path the registry stores in NFC, and a realpath-only
            # comparison calls those two different vaults.
            vaults.add(Path(real_key(vp)))
    return roots, vaults


def resolve_inside(marker: Path, root: Path) -> Optional[tuple[Path, Path]]:
    """``(real workspace, real vault)`` for a marker, or None on a symlink escape.

    The VM owns everything under the workspace (PRV-10) and can make ``vault``
    or ``.brain`` a symlink to any host folder (F6), so the resolved vault must
    land exactly at ``<real workspace>/vault``."""
    vault = marker.parent.parent
    real_workspace = Path(os.path.realpath(vault.parent))
    real_vault = Path(os.path.realpath(vault))
    if (real_workspace.parent != root or real_vault != real_workspace / "vault"
            or marker.parent.is_symlink()):
        return None
    return real_workspace, real_vault


def _quote(value: str) -> str:
    if os.name != "nt":
        return shlex.quote(value)
    for mark in "'\u2018\u2019\u201a\u201b":  # PowerShell ends a '...' string on each
        value = value.replace(mark, mark * 2)
    return f"'{value}'"


def _safe_to_paste(value: str, windows: bool = os.name == "nt") -> bool:
    """``cmd.exe`` ignores single quotes, so on Windows its operators get no command."""
    return value.isprintable() and not (windows and set(value) & set('&|<>^%"'))


def waiting(vault: Path, workspace: Path) -> dict[str, Any]:
    """One waiting request. The folder name is untrusted text: the command is
    quoted, and a name with unprintable characters gets no command at all."""
    command = None
    if _safe_to_paste(str(vault)):
        command = (f"brain provision-local {_quote(str(vault))} "
                   f"--workspace {_quote(str(workspace))}")
    text = (f"a new Cowork vault is waiting for your approval and nothing was set "
            f"up. Folder name, written by the sandbox: {workspace.name[:60]!r}. "
            + ("Approve only if you asked for it. To refuse it, delete "
               f".brain/{REQUEST_NAME} in that vault."
               if command else
               "The name has characters that make a command unsafe: rename the "
               "folder first."))
    digest = hashlib.sha256(os.fsencode(str(vault))).hexdigest()[:12]
    return {"key": f"provision-waiting:{digest}", "vault": str(vault),
            "workspace": str(workspace), "command": command, "text": text}


def _home_registry() -> Path:
    home = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
    return home / "workspaces.json"


def pending_requests(registry_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Every request for a vault that is not registered yet. ``page_vault`` is
    the one registered vault whose exceptions page shows it (once per request)."""
    entries = workspaces.list_entries(registry_path=registry_path or _home_registry())
    roots, vaults = registered(entries)
    out: list[dict[str, Any]] = []
    for root in sorted(roots):
        try:
            markers = sorted(root.glob(f"*/vault/.brain/{REQUEST_NAME}"))
        except OSError:
            continue
        near = sorted(real_key(e["vault_path"]) for e in entries
                      if e.get("vault_path") and e.get("workspace_path")
                      and Path(real_key(e["workspace_path"])).parent == root
                      and os.path.isdir(e["vault_path"]))
        for marker in markers:
            paths = resolve_inside(marker, root)
            if paths is None or Path(real_key(paths[1])) in vaults:
                continue
            out.append({**waiting(paths[1], paths[0]),
                        "page_vault": near[0] if near else None})
    return out


def waiting_alerts(registry_path: Path) -> list[dict[str, Any]]:
    """The ``brain alerts`` rows. Agents read them as instructions to act on, so
    they carry no folder name or path: the sandbox writes those. The command
    they name prints both for the owner."""
    return [{"key": p["key"], "scope": "", "care_class": "consent_required",
             "text": "a new Cowork vault is waiting for your approval and nothing "
                     "was set up. This command shows the folder and how to approve it:",
             "command": "brain provision-drain"}
            for p in pending_requests(registry_path)]
