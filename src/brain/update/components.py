"""Retry post-install work without installing the engine a second time."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .._support.mount_rules import all_registered_vm_visible_roots, proven_off_all_mounts
from .._version import __version__
from ..doctor._common import _compare, _read_json, _ssot_version
from ..doctor.plugins import PLUGIN_NAMES, check_installed_cli_plugins
from ..setup.engine_source import marketplace_install_location
from . import plugins


def _host_tree(root, folders):
    """Reject mounted inputs, mounted descendants and redirected packager paths."""
    try:
        private = proven_off_all_mounts(root, what="update source")
        roots = all_registered_vm_visible_roots()
        for folder in folders:
            tree = private / folder
            if tree.is_symlink() or tree.resolve() != tree or any(
                    r.is_relative_to(tree) or tree.is_relative_to(r) for r in roots):
                return False
            if tree.is_dir() and not _unlinked(tree):
                return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _unlinked(tree):
    for entry in tree.iterdir():
        if entry.is_symlink() or (entry.is_dir() and not _unlinked(entry)):
            return False
    return True


def matching_source(source, version):
    """Only a host-private checkout may supply a packager. Never follow a Cowork link."""
    from ..doctor.vmstaging import ARCHES
    # Other worktrees and cached virtual environments are not packager inputs.
    binaries = [f"dist/brain-linux-{arch}{ext}" for arch in ARCHES for ext in ("", ".version")]
    inputs = ("pyproject.toml", "tools", "src", "scripts", "plugins", ".agents/skills",
              ".claude/skills", ".claude/settings.json", "dist/COMPAT", "dist/cowork-skills", *binaries,
              ".claude-plugin", "docs", "routines", "AGENTS.md", "packaging")
    return bool(source and _host_tree(source, inputs) and _ssot_version(source) == version)


def _user_plugins(home):
    market = marketplace_install_location(home) or home / "plugins/marketplaces/brainiac"
    if not _host_tree(market, ("plugins", ".claude-plugin")):
        return {}
    rows = check_installed_cli_plugins(home, __version__, marketplace_dir=market)
    return {name: row["raw"] for name in PLUGIN_NAMES for row in rows
            if row["surface"] == f"Installed CLI plugin ({name})" and row.get("raw")}


def pending_user_plugins(home, names):
    """A CLI exit code or stale marketplace is not evidence that the user copy changed."""
    data = _read_json(home / "plugins/installed_plugins.json") or {}
    pending = []
    for name in set(names).intersection(PLUGIN_NAMES):
        entries = (data.get("plugins") or {}).get(name + "@brainiac", [])
        copies = entries if isinstance(entries, list) else [entries]
        versions = [_installed(entry) for entry in copies if entry.get("scope", "user") == "user"]
        if not versions or any(not v or _compare(v, __version__) < 0 for v in versions):
            pending.append(name)
    return pending


def _installed(entry):
    path = Path(entry.get("installPath") or "")
    if path.is_absolute():
        return (_read_json(path / ".claude-plugin/plugin.json") or {}).get("version")
    return None


def refresh_plugins(home, run):
    """Update only older user copies from the matching marketplace release. Verify on disk."""
    if os.environ.get("BRAIN_UPDATE_ENGINE_ONLY") == "1":
        return []
    pending = []
    ready = None
    for name, row in _user_plugins(home).items():
        if row.get("marketplace") != __version__ or row.get("installed_elsewhere"):
            continue
        if not any(c.get("scope") == "user" for c in row.get("stale_copies", [])):
            continue
        if ready is None:
            ready = plugins.probe_cli_capability(run=run)["ok"]
        if ready:
            try:
                applied = plugins.apply_plugin_action("update", name, "brainiac", run=run, targets=[{"scope": "user"}])
                if applied["ok"] and not pending_user_plugins(home, [name]):
                    continue
            except (OSError, subprocess.SubprocessError):
                pass
        pending.append(name)
    return pending


def check(steps, doctor):
    """Keep actionable component failures separate from other health findings."""
    pending = list(steps.get("pending_plugins", []))
    if not steps.get("session_hook", {}).get("ok", True):
        pending.append("session hook")
    if not steps.get("dist_rebuild", {}).get("ok", True):
        pending.append("distribution")
    if any(row.get("status") == "failed" for row in steps.get("workspace_restage", [])):
        pending.append("workspace")
    for row in (doctor or {}).get("rows", []):
        name = row["surface"]
        if name.startswith("Desktop/Cowork plugin store") and (row.get("raw") or {}).get("action_needed"):
            pending.append("Cowork plugin")
        if (name.startswith(("Staged workspace", "Staged skill bundles", "Staged VM binary",
                             "Workspace release files")) and row["status"] in ("stale", "unknown")):
            pending.append("workspace")
        if name.startswith("MCP server vault") and row["status"] in ("stale", "unknown"):
            pending.append("Desktop connection")
    return sorted(set(pending))


def _vault_warning(row):
    """Match only unchanged quarantine counts and idle ledgers, never a capture error."""
    if row.get("status") != "stale":
        return None
    raw = row.get("raw") or {}
    name = row["surface"]
    if name == "Quarantined drops (dropped in, not ingested)" and raw.get("live"):
        return name, raw
    capture = raw.get("capture") or {}
    if (name == "Host query capture ledger" and capture.get("state") == "stale"
            and capture.get("failures") == capture.get("consecutive_failures") == 0
            and not capture.get("configuration_errors")):
        return name, capture.get("path"), capture.get("last_capture_at")
    return None


def only_existing_vault_warnings(before, after):
    """Doctor still reports these. An engine install cannot ingest files or create queries."""
    from ..doctor._common import _GATING_STATUSES
    faults = [r for r in after["rows"] if r.get("status") in _GATING_STATUSES]
    if not faults or len(faults) != after.get("stale_count"):
        return False
    previous = [key for row in before["rows"] if (key := _vault_warning(row))]
    for row in faults:
        key = _vault_warning(row)
        if key not in previous:
            return False
        previous.remove(key)
    return True
