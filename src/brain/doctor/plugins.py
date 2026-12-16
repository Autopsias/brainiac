"""Install-channel, plugin, and marketplace-manifest doctor checks.

Desktop/Cowork registration checks (MCP vault paths, .mcpb collision, the
plugin-skill store) live in :mod:`brain.doctor.desktop` (2026-08-21 size
ratchet) — a distinct responsibility, re-exported from ``brain.doctor``
unchanged.
"""
from __future__ import annotations

import re
import subprocess
from functools import cmp_to_key
from pathlib import Path
from typing import Optional

from ._common import (
    CURRENT as CURRENT,
    NOT_DETECTABLE as NOT_DETECTABLE,
    STALE as STALE,
    UNKNOWN as UNKNOWN,
    _compare as _compare,
    _read_json as _read_json,
    _row as _row,
    _version_key as _version_key,
)

# --------------------------------------------------------------------------
# Install channel detection (PYP-04c). Post-S07, a host install may land via
# any of four channels — the legacy editable dev checkout (`~/.brainiac/venv`,
# pre-PyPI / --dev / offline), or one of the three PyPI channels `install.sh`/
# `install.ps1` try in order: `uv tool install`, `pipx install`,
# `pip install --user`. Detection is a pure, offline path-substring heuristic
# (ponytail: good enough for a doctor hint, never a hard guarantee) so it
# stays fully unit-testable with a fabricated Path — no real PATH probing
# inside the pure function itself; callers resolve the live `brain` binary
# and pass it in.
# --------------------------------------------------------------------------

CHANNEL_EDITABLE = "editable-checkout"
CHANNEL_VENV_WHEEL = "venv-wheel"
CHANNEL_PYPI_UV = "pypi-uv"
CHANNEL_PIPX = "pipx"
CHANNEL_PIP_USER = "pip-user"
CHANNEL_UNKNOWN = "unknown"

# The command that moves each channel's installed version forward — the
# PACKAGE name (brainiac-cli), never the bare `uvx <pypi-name>` form (that
# fails when the console command, `brain`, differs from the distribution
# name). Editable-checkout has no single command (checkout-path-dependent);
# `/brainiac-update` resolves it.
_CHANNEL_UPGRADE_CMD = {
    CHANNEL_PYPI_UV: "uv tool upgrade brainiac-cli",
    CHANNEL_PIPX: "pipx upgrade brainiac-cli",
    CHANNEL_PIP_USER: "python3 -m pip install --user --upgrade 'brainiac-cli[mcp]'",
    CHANNEL_VENV_WHEEL: "<~/.brainiac/venv>/bin/pip install --upgrade 'brainiac-cli[mcp]' "
                        "(or the local checkout build); /brainiac-update resolves it",
    CHANNEL_EDITABLE: "git pull in the checkout, then: pip install --upgrade -e '<checkout>[mcp]'",
}


def detect_install_channel(brain_bin: Optional[Path]) -> str:
    """Best-effort, offline channel classification from a resolved `brain`
    executable path. Pure except the ONE filesystem probe the ``~/.brainiac/
    venv`` case needs (RC2): a venv there is EITHER the legacy editable dev
    checkout (``pip install -e`` leaves an ``__editable__*.pth`` under
    site-packages) OR a plain wheel install (``pip install brainiac-cli`` —
    dist-info, no ``.pth``). The old regex assumed editable unconditionally
    and would ``pip install -e`` a wrong path; disambiguate on the marker the
    editable install actually leaves behind."""
    if brain_bin is None:
        return CHANNEL_UNKNOWN
    if brain_bin.is_symlink():
        try:
            brain_bin = brain_bin.resolve(strict=True)
        except (OSError, RuntimeError):
            return CHANNEL_UNKNOWN
    p = str(brain_bin)
    if re.search(r"\.brainiac[/\\]+venv", p):
        # brain_bin = <venv>/bin/brain (POSIX) or <venv>\Scripts\brain.exe
        # (Windows) — the venv root is the grandparent either way.
        venv_dir = Path(brain_bin).parent.parent
        editable_markers = (
            list((venv_dir / "lib").glob("*/site-packages/__editable__*"))     # POSIX
            + list((venv_dir / "Lib" / "site-packages").glob("__editable__*"))  # Windows
        )
        return CHANNEL_EDITABLE if editable_markers else CHANNEL_VENV_WHEEL
    if re.search(r"[/\\]uv[/\\]tools[/\\]", p) or re.search(r"[/\\]uv[/\\]bin[/\\]", p):
        return CHANNEL_PYPI_UV
    if "pipx" in p:
        return CHANNEL_PIPX
    return CHANNEL_PIP_USER


# --------------------------------------------------------------------------
# Surface 3 — host engine install (channel-aware: editable dev checkout OR
# one of the three PyPI channels — PYP-04). ``resolved_brain`` is the live
# PATH-resolved `brain` binary, passed in by ``run_doctor()`` (never resolved
# inside this pure-ish function, so tests stay deterministic regardless of
# what's on the live PATH — see test_host_venv_* in tests/test_doctor.py).
# --------------------------------------------------------------------------

def _running_engine_version() -> Optional[str]:
    """The version of the engine EXECUTING this check.

    Read from the live module, never from a file on disk: the checkout's SSOT
    is the running version only when the engine runs from that checkout, and
    on a venv-wheel install it is just whatever branch the dev tree sits on."""
    try:
        from .._version import __version__

        return str(__version__) or None
    except Exception:  # noqa: BLE001 — an unreadable stamp falls back to the SSOT
        return None


def _version_tuple(v: str) -> Optional[tuple[int, int, int]]:
    """(major, minor, patch) for comparison, or None if unparseable.

    ponytail: numeric prefix only — enough to order 0.19.9 < 0.19.12 (which a
    string compare gets WRONG, and that ordering is the whole point here). No
    `packaging` dependency for three integers.
    """
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", (v or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def check_host_venv(brainiac_home: Path, ssot: str, resolved_brain: Optional[Path] = None) -> dict:
    legacy_bin = brainiac_home / "venv" / "bin" / "brain"
    brain_bin = legacy_bin if legacy_bin.exists() else resolved_brain
    if brain_bin is None or not Path(brain_bin).exists():
        return _row("Host engine venv", NOT_DETECTABLE,
                    f"no `brain` found (legacy venv {legacy_bin}, or on PATH)",
                    remediation="/brainiac-install")
    from .._support.cos_pycache import find_orphan_cos_pycache_dirs

    orphan_cos = find_orphan_cos_pycache_dirs(Path(brain_bin))
    if orphan_cos:
        return _row(
            "Host engine venv", STALE,
            "orphan brain/cos/__pycache__ directory left after COS removal (pip#11835): "
            + ", ".join(str(p) for p in orphan_cos),
            remediation="/brainiac-update",
            raw={"orphan_cos_pycache": [str(p) for p in orphan_cos]},
        )
    channel = detect_install_channel(Path(brain_bin))
    try:
        out = subprocess.run(
            [str(brain_bin), "--version"], capture_output=True, text=True, timeout=15,
        )
    except Exception as exc:  # noqa: BLE001 — report path: any launch error returns an UNKNOWN row with the error
        return _row("Host engine venv", UNKNOWN, f"{type(exc).__name__}: {exc}",
                    raw={"channel": channel})
    text = (out.stdout or out.stderr or "").strip()
    m = re.search(r"(\d+\.\d+\.\d+\S*)", text)
    installed = m.group(1) if m else text
    if not installed:
        return _row("Host engine venv", UNKNOWN, "empty --version output", raw={"channel": channel})
    running = _running_engine_version() or ssot
    if installed == running:
        # The venv IS what is running. The checkout's SSOT is irrelevant here:
        # this row is about the venv versus the live engine, and a dev tree
        # parked on an older branch is not a deployment fault.
        return _row("Host engine venv", CURRENT,
                    f"{installed} == running engine (channel: {channel})",
                    raw={"installed": installed, "running": running,
                         "ssot": ssot, "channel": channel})
    if installed == ssot:
        return _row("Host engine venv", CURRENT, f"{installed} == SSOT {ssot} (channel: {channel})",
                    raw={"installed": installed, "channel": channel})
    # DIRECTION MATTERS (2026-07-25). `ssot` is the version of the engine RUNNING
    # this check, so a mismatch has two opposite causes and opposite fixes:
    #
    #   installed < ssot  -> the venv is behind      -> /brainiac-update (original case)
    #   installed > ssot  -> WE are behind: this check is running from a PINNED
    #                        engine older than what's installed -> restage/repoint
    #                        the pin. /brainiac-update here is actively wrong; it
    #                        would "upgrade" a venv that is already newer.
    #
    # Measured: the nightly's BRAIN_BIN was pinned to dist/engines/brainiac-0.19.9
    # while the venv held 0.19.12. It reported "installed 0.19.12 != SSOT 0.19.9"
    # and prescribed /brainiac-update — so the pinned engine sat 3 versions stale
    # for 4 days, its only symptom a health banner that read as the opposite
    # problem. Naming the direction is the whole fix.
    #
    # CORRECTION 2026-08-18: `ssot` is the CHECKOUT's version, which is only the
    # running engine's version when the engine runs FROM that checkout. On a
    # venv-wheel install it is just whatever branch the dev tree sits on, so a
    # checkout parked on a feature branch made this row claim "THIS ENGINE is
    # behind" and prescribe repointing $BRAIN_BIN — while $BRAIN_BIN, the venv,
    # the PATH `brain` and the running process were all on the NEW version.
    # Measured the night 0.20.19 shipped: the release was cut from master while
    # the checkout stayed on a 0.20.18 branch, and BOTH vaults went STALE on a
    # pin that was already correct. Ask the RUNNING process what it is, rather
    # than inferring it from a file on disk.
    inst_v, run_v = _version_tuple(installed), _version_tuple(running)
    if inst_v and run_v and inst_v > run_v:
        return _row(
            "Host engine venv", STALE,
            f"THIS ENGINE is behind the installed one — running {running}, installed is "
            f"{installed} (channel: {channel}). The venv is fine; whatever pinned this "
            f"engine (e.g. a scheduled job's $BRAIN_BIN) is stale.",
            remediation="repoint the pin at the current engine — check $BRAIN_BIN in "
                        "~/Library/LaunchAgents/com.brainiac.*.plist. Do NOT "
                        "run /brainiac-update: the installed venv is already newer.",
            raw={"installed": installed, "running": running, "channel": channel,
                 "direction": "running-engine-behind"})
    return _row("Host engine venv", STALE, f"installed {installed} != SSOT {ssot} (channel: {channel})",
                remediation="/brainiac-update",
                raw={"installed": installed, "channel": channel,
                     "direction": "venv-behind"})


# --------------------------------------------------------------------------
# Surface 4 — dist/COMPAT
# --------------------------------------------------------------------------

def check_dist_compat(repo_root: Path, ssot: str) -> dict:
    compat_path = repo_root / "dist" / "COMPAT"
    if not compat_path.exists():
        return _row("dist/COMPAT marker", NOT_DETECTABLE,
                    "dist/COMPAT not found (never packaged here)",
                    remediation="python tools/package_clients.py")
    marker = compat_path.read_text(encoding="utf-8").strip()
    if marker == ssot:
        return _row("dist/COMPAT marker", CURRENT, f"{marker} == SSOT {ssot}",
                    raw={"marker": marker})
    # dist/COMPAT is gitignored (Context, ADR-0005) — a `git pull` never
    # refreshes it, so `stale` here means "regenerate", not "investigate".
    return _row("dist/COMPAT marker", STALE, f"{marker} != SSOT {ssot} (gitignored — regenerate)",
                remediation="python tools/package_clients.py", raw={"marker": marker})


# --------------------------------------------------------------------------
# Surface 5 — CLI plugin manifests (plugins/*/.claude-plugin/plugin.json)
# --------------------------------------------------------------------------

PLUGIN_NAMES = ("brainiac-manager", "brainiac-kernel", "brainiac-extras")


def check_plugin_manifests(repo_root: Path, ssot: str) -> list[dict]:
    rows = []
    for pname in PLUGIN_NAMES:
        pjson = repo_root / "plugins" / pname / ".claude-plugin" / "plugin.json"
        surface = f"Plugin manifest ({pname})"
        data = _read_json(pjson)
        if data is None:
            rows.append(_row(surface, NOT_DETECTABLE, f"{pjson} missing/unparseable",
                             remediation="python tools/package_clients.py"))
            continue
        pv = data.get("version")
        if pv == ssot:
            rows.append(_row(surface, CURRENT, f"{pv} == SSOT {ssot}", raw={"version": pv}))
        else:
            rows.append(_row(surface, STALE, f"{pv} != SSOT {ssot}",
                             remediation="python tools/package_clients.py", raw={"version": pv}))
    return rows


# --------------------------------------------------------------------------
# Surface 7 — installed Claude Code CLI plugins (best-effort, manual-required
# only when literally not locatable; otherwise scriptable-best-effort per
# Ruling 2 row 7 — stale/current are still meaningful here since the
# marketplace + installed_plugins.json are both local files, no network).
# --------------------------------------------------------------------------

def _plugin_copies(entries: list, folder_version: Optional[str] = None,
                   ) -> tuple[list[dict], Optional[str], int]:
    """Each installed copy of one plugin as (scope, project_path, version),
    plus the last unreadable installPath and the count of orphaned copies.

    An orphaned copy is a project-scope entry whose project no longer exists
    (a deleted worktree): Claude Code never loads it, and `brain update`
    crashed running `claude plugin update` from the missing directory
    (v0.20.42 deploy, 2026-10-11). It is not a copy to judge or update.

    ``folder_version`` is set when the marketplace is a local folder. Claude
    Code then reads a project copy straight from that folder ("is read from
    its folder: nothing to update") and never rewrites its registry record, so
    the recorded cache path stays at an old version forever: judge the copy
    by the folder it actually loads (false stale rows after 0.20.42)."""
    copies, unreadable, orphaned = [], None, 0
    for entry in entries:
        if not isinstance(entry, dict):
            unreadable = None
            continue
        project = entry.get("projectPath")
        if entry.get("scope") in ("project", "local") and project and not Path(project).is_dir():
            orphaned += 1
            continue
        if folder_version and entry.get("scope") in ("project", "local"):
            copies.append({"scope": entry["scope"], "project_path": project,
                           "version": folder_version})
            continue
        install_path = entry.get("installPath")
        pjson = _read_json(Path(install_path) / ".claude-plugin" / "plugin.json") if install_path else None
        if not (pjson and pjson.get("version")):
            unreadable = install_path
            continue
        copies.append({"scope": entry.get("scope") or "user",
                       "project_path": project, "version": pjson["version"]})
    return copies, unreadable, orphaned


def check_installed_cli_plugins(
    claude_home: Path, ssot: str, marketplace_name: str = "brainiac",
    marketplace_dir: Optional[Path] = None,
) -> list[dict]:
    rows = []
    # RC3: a directory-source marketplace lives at known_marketplaces.json's
    # installLocation, NOT the hardcoded marketplaces/<name> dir — the caller
    # passes the resolved dir; keep the hardcoded guess only as the fallback.
    marketplace_dir = marketplace_dir or (claude_home / "plugins" / "marketplaces" / marketplace_name)
    known = (_read_json(claude_home / "plugins" / "known_marketplaces.json") or {}).get(marketplace_name)
    from_folder = ((known or {}).get("source") or {}).get("source") == "directory"
    for pname in PLUGIN_NAMES:
        surface = f"Installed CLI plugin ({pname})"
        mkt_json = marketplace_dir / "plugins" / pname / ".claude-plugin" / "plugin.json"
        mkt_data = _read_json(mkt_json)
        if mkt_data is None:
            rows.append(_row(surface, NOT_DETECTABLE,
                             f"marketplace copy not found at {mkt_json}",
                             remediation="/plugin marketplace add Autopsias/brainiac"))
            continue
        mkt_version = mkt_data.get("version")
        installed_json = claude_home / "plugins" / "installed_plugins.json"
        installed_data = _read_json(installed_json) or {}
        all_entries = installed_data.get("plugins") or {}
        plugin_entries = all_entries.get(f"{pname}@{marketplace_name}")
        elsewhere = sorted(k for k in all_entries if k.startswith(f"{pname}@") and all_entries[k])
        if not plugin_entries and elsewhere:
            # Installed from ANOTHER marketplace (e.g. a Desktop upload). That
            # copy is not ours to manage: installing @<marketplace_name> beside
            # it creates a same-name duplicate (measured 2026-10-04).
            first = all_entries[elsewhere[0]]
            first = first[0] if isinstance(first, list) else first
            install_path = first.get("installPath") if isinstance(first, dict) else None
            pjson = _read_json(Path(install_path) / ".claude-plugin" / "plugin.json") if install_path else None
            version = (pjson or {}).get("version") or "unknown version"
            rows.append(_row(surface, NOT_DETECTABLE,
                             f"installed as {elsewhere[0]} ({version}), not from {marketplace_name} "
                             f"(marketplace has {mkt_version}) — update it where it was installed",
                             raw={"installed_elsewhere": elsewhere, "marketplace": mkt_version}))
            continue
        if not plugin_entries:
            rows.append(_row(surface, NOT_DETECTABLE,
                             f"not installed (marketplace has {mkt_version})",
                             remediation=f"/plugin install {pname}@{marketplace_name}",
                             raw={"marketplace": mkt_version}))
            continue
        # installed_plugins.json version field is a cache-dir label, not always
        # semver (it can be a git sha for github-sourced plugins) — read the
        # REAL version from the plugin.json at the recorded installPath, the
        # same on-disk contract as the marketplace copy.
        # A plugin installed at project scope has one entry PER project, each
        # at its own version. Judge the oldest copy: reading only the first
        # entry reported a stale copy current (or the reverse) by list order.
        entries = plugin_entries if isinstance(plugin_entries, list) else [plugin_entries]
        copies, unreadable, orphaned = _plugin_copies(entries, mkt_version if from_folder else None)
        if orphaned and not copies and unreadable is None:
            rows.append(_row(surface, NOT_DETECTABLE,
                             f"installed only for {orphaned} deleted project(s) "
                             f"(marketplace has {mkt_version})",
                             raw={"marketplace": mkt_version, "orphaned_copies": orphaned}))
            continue
        if unreadable is not None or not copies:
            rows.append(_row(surface, UNKNOWN,
                             f"installed but version unreadable at {unreadable}"))
            continue
        stale_copies = [c for c in copies if _compare(c["version"], mkt_version or "") < 0]
        # Behind anywhere -> report the oldest copy; otherwise the newest, so a
        # copy ahead of the marketplace still reads as the downgrade case.
        pick = min if stale_copies else max
        installed_version = pick((c["version"] for c in copies), key=cmp_to_key(_compare))
        where = "" if len(copies) == 1 else f" ({len(stale_copies)} of {len(copies)} copies behind)"
        if orphaned:
            where += f" ({orphaned} copy(ies) for deleted projects ignored)"
        cmp_ = _compare(installed_version, mkt_version or "")
        if cmp_ == 0:
            rows.append(_row(surface, CURRENT, f"installed {installed_version} == marketplace {mkt_version}",
                             raw={"installed": installed_version, "marketplace": mkt_version}))
        elif cmp_ < 0:
            rows.append(_row(surface, STALE, f"installed {installed_version} < marketplace {mkt_version}{where}",
                             remediation=f"/plugin update {pname}@{marketplace_name}",
                             raw={"installed": installed_version, "marketplace": mkt_version,
                                  "stale_copies": stale_copies}))
        else:
            # Downgrade condition (Ruling 3 / ADR-0004 Ruling 5): installed >
            # marketplace, e.g. a stale 1.x line meeting a reconciled 0.9.x.
            # Report the RAW triple; never assert "regression" — the human/
            # update-skill interprets it (blindspot hardening).
            rows.append(_row(surface, STALE,
                             f"installed {installed_version} > marketplace {mkt_version} "
                             "(reconciliation downgrade — see ADR-0004 Ruling 5 / ADR-0005 Ruling 3)",
                             remediation=f"/plugin uninstall {pname}@{marketplace_name} "
                                         f"&& /plugin install {pname}@{marketplace_name}",
                             raw={"installed": installed_version, "marketplace": mkt_version}))
    return rows


# --------------------------------------------------------------------------
# Surface — stale-name plugin/marketplace install (NAM-03). Anyone who
# installed before the profile-a-marketplace/profile-a-kernel/profile-a-extras
# -> brainiac/brainiac-kernel/brainiac-extras rename has old names registered
# in known_marketplaces.json / installed_plugins.json. This is a
# plugin-INDEPENDENT surface (pure Python reading Claude Code's own state
# files) — it survives even if the plugin surface itself is broken, so the
# fix instructions here are the recovery-of-last-resort, not just a nicety.
# --------------------------------------------------------------------------

OLD_MARKETPLACE_NAME = "profile-a-marketplace"
OLD_TO_NEW_PLUGIN_NAMES = {
    "profile-a-kernel": "brainiac-kernel",
    "profile-a-extras": "brainiac-extras",
}
# The verbatim 2-command recovery (also in README's Updating section + the
# CHANGELOG rename entry) — add-new-before-remove-old, never the reverse.
STALE_NAME_RECOVERY = (
    "claude plugin marketplace add Autopsias/brainiac && "
    "claude plugin install brainiac-manager@brainiac  # then run /brainiac-update "
    "to finish migrating off the old names"
)


def check_stale_name_plugins(claude_home: Path) -> list[dict]:
    rows = []
    surface = "Stale-name plugin/marketplace install"
    # known_marketplaces.json is a FLAT dict keyed by marketplace name
    # (verified on-machine 2026-07-11: {"<name>": {"source": ..., "installLocation": ...}, ...}
    # — no "marketplaces" wrapper key).
    known_mkt = _read_json(claude_home / "plugins" / "known_marketplaces.json") or {}
    installed = _read_json(claude_home / "plugins" / "installed_plugins.json") or {}
    has_old_marketplace = bool(
        isinstance(known_mkt, dict) and OLD_MARKETPLACE_NAME in known_mkt
    )
    old_plugin_specs = [
        spec for spec in (installed.get("plugins") or {})
        if isinstance(spec, str) and spec.split("@", 1)[0] in OLD_TO_NEW_PLUGIN_NAMES
    ]
    if not has_old_marketplace and not old_plugin_specs:
        rows.append(_row(surface, NOT_DETECTABLE,
                         "no old-name marketplace or plugin registrations found"))
        return rows
    found = []
    if has_old_marketplace:
        found.append(f"marketplace '{OLD_MARKETPLACE_NAME}'")
    found.extend(f"plugin '{spec}'" for spec in old_plugin_specs)
    rows.append(_row(surface, STALE,
                     f"old-name registration(s) found: {', '.join(found)}",
                     remediation=STALE_NAME_RECOVERY,
                     raw={"old_marketplace": has_old_marketplace, "old_plugins": old_plugin_specs}))
    return rows
