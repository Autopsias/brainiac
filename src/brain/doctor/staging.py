"""Staged-workspace, marketplace-cache, and registry-drift doctor checks."""
from __future__ import annotations

import json
import os as os
import re as re
import subprocess
from pathlib import Path
from typing import Any as Any, Callable, Optional

from ._common import (
    CURRENT as CURRENT,
    MANUAL_REQUIRED as MANUAL_REQUIRED,
    NOT_DETECTABLE as NOT_DETECTABLE,
    STALE as STALE,
    UNMANAGED as UNMANAGED,
    UNKNOWN as UNKNOWN,
    _read_json as _read_json,
    _row as _row,
    _compare as _compare,
)
from .plugins import _version_tuple as _version_tuple


def check_cos_deployed_skill() -> dict | None:
    """Lane-aware: what registered host hooks report for deployed COS skills.

    NEVER gates the exit code. Returns ``None`` when no registered host hook
    reports deployed COS skill rows.
    """
    from .. import host_hooks as _host_hooks

    hooks = _host_hooks.providers_with(_host_hooks.load_host_hooks(), "doctor_rows")
    for provider in hooks:
        rows = _host_hooks.call_hook_method(
            provider, "doctor_rows", {}, default=[],
        ) or []
        if rows:
            return rows[0]
    return None


# --------------------------------------------------------------------------
# Surface 8 — staged Cowork workspaces (tools/workspace_registry.py entries)
# --------------------------------------------------------------------------

def _cowork_vault_dir(entry: dict) -> str:
    """The dir a cowork-vm entry's `.brain` actually lives under: the
    registry's ``vault_path`` — the same field ``cowork_workspace_install.sh``
    treats as ``$VAULT`` and the Cowork VM reads. ``workspace_path`` is the
    PARENT checkout dir; its own `.brain` (if any) is the unrelated host
    stage — reading it here is exactly the false-green bug (a stale
    cowork-vm engine at `vault_path/.brain` hid behind a current
    `workspace_path/.brain`). Falls back to ``workspace_path`` only if
    ``vault_path`` is absent (malformed/legacy entry)."""
    return entry.get("vault_path") or entry.get("workspace_path", "")


# `check_staged_workspaces` and `check_staged_skill_bundles` are RE-EXPORTS,
# not definitions. They were defined here, hardcoding
# `Path(vault_dir) / ".brain"`. Closed Stacks (2026-08-29) rewrote both in
# `vmstaging.py` against the one relocation-aware resolver and pinned them
# with tests --- but `doctor.py`'s facade still re-exported THESE, so
# `run_doctor` kept running the co-located pair and the fixed pair was dead
# code. Measured 2026-08-31 on a vault `brain provision-local` had just
# wired correctly: two GATING `stale` rows and `brain doctor` exit 1, while
# `vmstaging`'s own resolver read the same vault as `current`. Re-exported
# rather than re-pointed in `doctor.py` so there is ONE definition and no
# second copy to drift. `check_workspace_schema` below keeps its own
# `<vault>/.brain`: the snapshot is not a STAYS-on-the-mount directory.
from .vmstaging import (  # noqa: E402,F401  (facade re-export)
    check_staged_skill_bundles as check_staged_skill_bundles,
    check_staged_workspaces as check_staged_workspaces,
)


def check_workspace_schema(registry_entries: list[dict], binary_schema_version: int) -> list[dict]:
    rows = []
    for entry in registry_entries:
        if entry.get("target") == "host":
            continue
        vault_dir = _cowork_vault_dir(entry)
        snap_meta = Path(vault_dir) / ".brain" / "snapshot" / "snapshot.manifest.json"
        surface = f"Snapshot schema ({vault_dir})"
        data = _read_json(snap_meta)
        if data is None:
            rows.append(_row(surface, NOT_DETECTABLE, f"{snap_meta} not found"))
            continue
        stored: Any = data.get("schema_version")
        try:
            stored_int = int(stored)
        except (TypeError, ValueError):
            rows.append(_row(surface, UNKNOWN, f"schema_version unreadable: {stored!r}"))
            continue
        if stored_int == binary_schema_version:
            rows.append(_row(surface, CURRENT, f"schema {stored_int} == binary {binary_schema_version}",
                             raw={"schema_version": stored_int}))
        elif stored_int > binary_schema_version:
            rows.append(_row(surface, STALE,
                             f"snapshot schema {stored_int} > binary {binary_schema_version} "
                             "(binary is OLDER than the snapshot — refresh the engine, don't rebuild down)",
                             remediation="/brainiac-update", raw={"schema_version": stored_int}))
        else:
            rows.append(_row(surface, STALE,
                             f"snapshot schema {stored_int} < binary {binary_schema_version} (stale snapshot)",
                             remediation="brain snapshot (on the host, then re-stage)",
                             raw={"schema_version": stored_int}))
    return rows


# --------------------------------------------------------------------------
# Surface — marketplace CACHE freshness (local git rev-list only, no fetch).
# Deliberately separate from "published-marketplace freshness" per hardening:
# a local checkout that hasn't been refreshed must never be reported CURRENT
# just because it matches its own stale HEAD.
# --------------------------------------------------------------------------

def check_marketplace_cache(marketplace_dir: Path) -> dict:
    surface = "Marketplace cache freshness"
    if not (marketplace_dir / ".git").exists():
        return _row(surface, NOT_DETECTABLE, f"{marketplace_dir} is not a git checkout")
    try:
        head = subprocess.run(
            ["git", "-C", str(marketplace_dir), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
        upstream = subprocess.run(
            ["git", "-C", str(marketplace_dir), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
        if not upstream:
            return _row(surface, NOT_DETECTABLE, "no upstream tracking branch configured", raw={"head": head})
        behind = subprocess.run(
            ["git", "-C", str(marketplace_dir), "rev-list", "--count", f"HEAD..{upstream}"],
            capture_output=True, text=True, timeout=15,
        )
        if behind.returncode != 0:
            return _row(surface, UNKNOWN, behind.stderr.strip() or "git rev-list failed")
        count = int(behind.stdout.strip() or "0")
    except Exception as exc:  # noqa: BLE001 — report path: any git or parse error returns an UNKNOWN row
        return _row(surface, UNKNOWN, f"{type(exc).__name__}: {exc}")
    # HARDEN:codex-HIGH — this is LOCAL cache state only (no fetch was run),
    # so "0 commits behind the last-known origin ref" is NOT the same claim as
    # "current vs what's actually published". Never collapse the two.
    if count == 0:
        return _row(surface, CURRENT,
                    "0 commits behind local cache of origin — cache not refreshed this run; "
                    "run `brain update`/`git fetch` to compare against published",
                    raw={"commits_behind_cache": 0})
    return _row(surface, STALE,
                f"{count} commit(s) behind local cache of origin (cache not refreshed — "
                "run `brain update` to pull and compare against published)",
                remediation="git -C <marketplace-dir> pull  # or: /brainiac-update",
                raw={"commits_behind_cache": count})


# --------------------------------------------------------------------------
# Registry-drift visibility (PyPI publish addendum). OPT-IN ONLY (see
# run_doctor's ``registry_fetch`` param) — this is the one surface allowed to
# touch the network, and even then only via an injected fetcher, a single
# cached HTTPS metadata read, never by default and never inside a fixture
# test. Compares three numbers: the repo's latest git release tag, the
# locally-installed engine version, and the latest published PyPI version.
# Degrades to NOT_DETECTABLE/UNKNOWN silently offline — never raises, never
# gates (informational: a human decides whether "marketplace ahead of
# published engine" matters right now).
# --------------------------------------------------------------------------

def _latest_git_tag(repo_root: Path) -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "tag", "--list", "v*", "--sort=-v:refname"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:  # fail-open: no git or no tags: version unknown  # noqa: BLE001 — best-effort probe: any git error returns None
        return None
    for line in (out.stdout or "").splitlines():
        line = line.strip()
        if line:
            return line.lstrip("v")
    return None


def fetch_pypi_latest_version(dist_name: str = "brainiac-cli", timeout: float = 3.0) -> Optional[str]:
    """Real HTTPS fetcher — the one function in this module allowed to reach
    the network, and only ever called when a caller explicitly opts in
    (``brain doctor --check-registry``). Any failure (offline, DNS, 404
    pre-publish) degrades to ``None``, never an exception."""
    import urllib.request

    url = f"https://pypi.org/pypi/{dist_name}/json"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - fixed https host
            data = json.loads(resp.read().decode("utf-8"))
        return data.get("info", {}).get("version")
    except Exception:  # fail-open: offline or PyPI unreachable: version unknown  # noqa: BLE001 — best-effort probe: any fetch or parse error returns None
        return None


def check_pypi_registry_drift(
    repo_root: Path, installed_version: str, *, fetch: Callable[[], Optional[dict]],
) -> dict:
    """``fetch`` returns a dict ``{"pypi_version": str|None}`` (or None on
    total failure) — injected so this stays testable without a live network
    call; ``brain doctor --check-registry`` wires up a real fetcher built on
    ``fetch_pypi_latest_version``."""
    surface = "PyPI registry drift"
    repo_tag = _latest_git_tag(repo_root)
    try:
        result = fetch() or {}
    except Exception as exc:  # noqa: BLE001 — report path: the injected fetcher may raise anything; returns a NOT_DETECTABLE row
        return _row(surface, NOT_DETECTABLE, f"fetch failed: {type(exc).__name__}: {exc}",
                    raw={"repo_tag": repo_tag, "installed": installed_version})
    pypi_version = result.get("pypi_version")
    if pypi_version is None:
        return _row(surface, NOT_DETECTABLE,
                    "no PyPI metadata (offline, or brainiac-cli not yet published — "
                    "use the clone/dev install until it is)",
                    raw={"repo_tag": repo_tag, "installed": installed_version})
    detail = (f"repo tag {repo_tag or 'none'} / installed {installed_version} / "
              f"PyPI latest {pypi_version}")
    if _compare(repo_tag or "0.0.0", pypi_version) > 0 or _compare(installed_version, pypi_version) > 0:
        return _row(surface, UNMANAGED,
                    f"{detail} — marketplace/skills are AHEAD of the published PyPI engine; "
                    "do not publish clean-room export docs referencing an unpublished version",
                    raw={"repo_tag": repo_tag, "installed": installed_version, "pypi": pypi_version})
    return _row(surface, CURRENT if installed_version == pypi_version else UNMANAGED, detail,
                raw={"repo_tag": repo_tag, "installed": installed_version, "pypi": pypi_version})


# --------------------------------------------------------------------------
# VM leg (role-aware doctor, 2026-07-07 addendum to ADR-0005 Ruling 2) — the
# Cowork VM only ever sees the staged zero-install copy
# (cowork_workspace_install.sh: src/brain -> .brain/engine/brain, plus
# .brain/{skills,snapshot,model,maintain-state.json}). None of the HOST-only
# surfaces above (venv, pyproject SSOT, ~/.claude plugins, marketplace clone,
# Desktop store, tools/workspace_registry.py) exist there. These checks read
# ONLY what the staged workspace itself carries.
# --------------------------------------------------------------------------
