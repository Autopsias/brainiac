"""``brain update`` (ADR-0005 Ruling 3, UP-01/UP-02) — the self-executing
refresh: marketplace refresh -> downgrade-safe CLI-plugin reinstall -> engine
venv refresh -> dist/ rebuild -> workspace re-stage -> ``brain doctor`` verify,
with one before->after version table and one pass/fail.

This module RUNS the operations; it does not print instructions for a human
to copy-paste (that was the old ``/brainiac-update`` skill's failure mode —
ADR-0005 Ruling 3 amends ADR-0004 Ruling 5's "print exactly that instruction"
migration prose into an automatic clean reinstall).

Every external effect (subprocess call, filesystem mutation) goes through the
injectable ``runner`` so tests exercise the real decision logic against
fixtures/fakes with zero live-machine or plugin-store mutation — required for
this session's unattended, non-destructive contract.

Preflight capability probe (HARDEN:consensus-HIGH): before any destructive
`claude plugin` call, confirm the CLI surface this module depends on
(marketplace update / list / uninstall / install) actually exists. Never
drive an unversioned CLI blind.
"""
from __future__ import annotations

import datetime
import functools
import os
import re
import shutil
import subprocess
import sys as sys
import tempfile as tempfile
from pathlib import Path
from typing import Any, Callable, Optional


from ..runtime.reexec import reexec_after_engine_move  # noqa: F401
from .host_lock import run_exclusive
from ..doctor.staging import _is_valid_version_string
from ..doctor.vmstaging import stage_vm_binaries, vm_binaries_verdict
from ..setup.claude_cli import resolve_claude_bin as resolve_claude_bin
from ..doctor import (
    CHANNEL_EDITABLE,
    CHANNEL_PIP_USER,
    CHANNEL_PIPX,
    CHANNEL_PYPI_UV,
    CHANNEL_VENV_WHEEL,
    _compare,
    _ssot_version,
    check_installed_cli_plugins,
    detect_install_channel,
    fetch_pypi_latest_version,
    marketplace_install_location as marketplace_install_location,
    render_human,
    run_doctor,
)
from .channels import (
    WorkspaceStageCallbacks,
    refresh_engine_channel as refresh_engine_channel,
    stage_engine_and_skills as stage_engine_and_skills_impl,
    restage_workspaces as restage_workspaces_impl,
)
from .flow import UpdateFlowCallbacks, run_update_flow
from . import release_policy as release_policy  # noqa: F401  (registers host policy resolvers)
from .plugins import _default_runner as _default_runner  # noqa: F401
from .state import (  # noqa: F401  (facade re-export)
    LOOKUP_LOCK_FILENAME as LOOKUP_LOCK_FILENAME,
    LOOKUP_STATE_FILENAME as LOOKUP_STATE_FILENAME,
    LOOKUP_STATE_SCHEMA_VERSION as LOOKUP_STATE_SCHEMA_VERSION,
    UPDATE_RETRY_ESCALATE_AFTER as UPDATE_RETRY_ESCALATE_AFTER,
    cached_lookup_is_fresh as cached_lookup_is_fresh,
    coordinated_lookup as coordinated_lookup,
    failure_is_moot as failure_is_moot,
    lookup_state_path as lookup_state_path,
    read_lookup_state as read_lookup_state,
    read_update_state as read_update_state,
    record_lookup_state as record_lookup_state,
    retry_decision as retry_decision,
    run_pypi_fetch as run_pypi_fetch,
    update_state_path as update_state_path,
    write_update_state as write_update_state,
)

# --------------------------------------------------------------------------
# Runner abstraction — the ONLY place subprocess.run is called from this
# module. Tests inject a fake that records calls instead of executing them
# (dry-run-by-construction), so the version-compare/downgrade-decision logic
# is exercised without ever touching a real plugin store or venv.
# --------------------------------------------------------------------------

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


# --------------------------------------------------------------------------
# Update-available detection (RC5) + the update-state record. `brain doctor`'s
# maintainer-facing `--check-registry` row answers "is the marketplace ahead of
# PyPI"; this is the CONSUMER-facing "is a newer version available to ME, on my
# channel" — channel-aware and zero-network when a local checkout is the SSOT.
# --------------------------------------------------------------------------

def check_update_available_detailed(
    installed: Optional[str],
    channel: str,
    engine_src: Optional[Path],
    *,
    fetch: Callable[[], Any] = fetch_pypi_latest_version,
    brainiac_home: Optional[Path] = None,
) -> dict[str, Any]:
    """Only editable installations follow local source. Compare them against the
    checkout's own SSOT (``pyproject.toml`` — no network); a PyPI channel does
    the bounded PyPI fetch (or private pilot TUF policy lookup when locally enrolled).
    Returns existing public fields plus an explicit ``lookup_outcome``
    (``current`` | ``update_available`` | ``lookup_failed``) and bounded
    ``reason_code`` so callers never confuse an outage with current."""
    latest: Optional[str] = None
    source: Optional[str] = None
    policy_verdict: Optional[dict[str, Any]] = None
    has_checkout = engine_src is not None and (engine_src / "pyproject.toml").exists()
    if channel == CHANNEL_EDITABLE and has_checkout:
        source = "local-ssot"
        ssot = _ssot_version(engine_src)  # type: ignore[arg-type]
        if not _is_valid_version_string(ssot):
            return {
                "available": False, "installed": installed, "latest": None, "source": source,
                "lookup_outcome": "lookup_failed", "reason_code": "lookup_malformed",
                "lookup_detail": "missing or invalid version in pyproject.toml",
            }
        latest = str(ssot).strip()
    elif channel in (CHANNEL_PYPI_UV, CHANNEL_PIPX, CHANNEL_PIP_USER, CHANNEL_VENV_WHEEL):
        source = "pypi"
        if fetch is fetch_pypi_latest_version and brainiac_home is not None:
            from . import release_policy
            if release_policy.policy_configured(brainiac_home):
                from ..doctor.staging import fetch_release_candidate_detailed
                fetched = run_pypi_fetch(lambda: fetch_release_candidate_detailed(brainiac_home))
            else:
                fetched = run_pypi_fetch(fetch)
        else:
            fetched = run_pypi_fetch(fetch)
        if fetched.get("source"):
            source = str(fetched["source"])
        policy_verdict = fetched.get("policy_verdict")
        if not fetched["ok"]:
            return {
                "available": False, "installed": installed, "latest": None, "source": source,
                "lookup_outcome": "lookup_failed", "reason_code": fetched["reason_code"],
                "lookup_detail": fetched["detail"],
                **({"policy_verdict": policy_verdict} if policy_verdict is not None else {}),
            }
        latest = fetched["version"]
    else:
        return {
            "available": False, "installed": installed, "latest": None, "source": None,
            "lookup_outcome": "lookup_failed", "reason_code": "lookup_malformed",
            "lookup_detail": f"unsupported or incomplete channel: {channel}",
        }
    if not installed or not _is_valid_version_string(installed):
        return {
            "available": False, "installed": installed, "latest": latest, "source": source,
            "lookup_outcome": "lookup_failed", "reason_code": "installed_version_unknown",
            "lookup_detail": "installed version is missing or invalid",
        }
    cmp_val = _compare(installed, latest)
    if cmp_val < 0:
        return {
            "available": True, "installed": installed, "latest": latest, "source": source,
            "lookup_outcome": "update_available", "reason_code": "ok_update_available",
            "lookup_detail": f"newer release {latest} available",
            **({"policy_verdict": policy_verdict} if policy_verdict is not None else {}),
        }
    detail = (
        "installed version matches latest release"
        if cmp_val == 0
        else f"installed version {installed} is ahead of {latest}"
    )
    return {
        "available": False, "installed": installed, "latest": latest, "source": source,
        "lookup_outcome": "current", "reason_code": "ok_current", "lookup_detail": detail,
        **({"policy_verdict": policy_verdict} if policy_verdict is not None else {}),
    }


def check_update_available(
    installed: Optional[str],
    channel: str,
    engine_src: Optional[Path],
    *,
    fetch: Callable[[], Any] = fetch_pypi_latest_version,
) -> dict[str, Any]:
    """Preserve the 4-key public dict for legacy callers; use
    ``check_update_available_detailed`` for explicit lookup outcome and reason."""
    res = check_update_available_detailed(installed, channel, engine_src, fetch=fetch)
    return {k: res[k] for k in ("available", "installed", "latest", "source")}


def detect_and_check_update(
    brainiac_home: Path,
    claude_home: Optional[Path] = None,
    run: Runner = _default_runner,
    *,
    now: Optional[datetime.datetime] = None,
    cooldown_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """One-call detection the hourly maintain auto-apply uses: resolve the live
    channel + installed version + engine source, coordinate via a host-private
    lookup lock + cooldown cache to avoid duplicate registry requests from
    multiple vaults, and persist lookup state separately from install state."""
    claude_home = claude_home or claude_home_default()
    legacy_bin = _venv_bin(brainiac_home / "venv", "brain")
    which_brain = shutil.which("brain")
    brain_bin: Optional[Path] = legacy_bin if legacy_bin.exists() else (
        Path(which_brain) if which_brain else None
    )
    channel = detect_install_channel(brain_bin) if brain_bin else CHANNEL_EDITABLE
    installed: Optional[str] = None
    if brain_bin and Path(brain_bin).exists():
        try:
            out = run([str(brain_bin), "--version"])
            if getattr(out, "returncode", 0) == 0:
                txt = (out.stdout or out.stderr or "").strip()
                m = re.search(r"(\d+\.\d+\.\d+\S*)", txt)
                installed = m.group(1) if m else (txt or None)
        except Exception:  # fail-open: version probe; None means unknown  # noqa: BLE001 — sets installed=None, meaning version unknown
            installed = None
    engine_src = resolve_engine_source(claude_home=claude_home)
    return coordinated_lookup(
        brainiac_home,
        installed=installed,
        channel=channel,
        engine_src=engine_src,
        brain_bin=brain_bin,
        check_fn=lambda: check_update_available_detailed(
            installed, channel, engine_src, brainiac_home=brainiac_home,
        ),
        now=now,
        cooldown_seconds=cooldown_seconds,
    )

# --------------------------------------------------------------------------
# Workspace re-stage — thin wrapper delegating to workspace_registry; never
# reimplements its locking/schema. For target "cowork-vm" this re-runs the
# (a) engine-source and (d) skill-bundle legs of
# tools/cowork_workspace_install.sh directly in Python (not by shelling into
# the whole script, which also re-rebuilds the host index and re-scaffolds
# the overlay every run — steps the `brain sync --publish` call right after
# already covers for a routine update). Doing the copy in Python keeps it
# testable with plain tmp-path fixtures instead of a real bash subprocess.
# --------------------------------------------------------------------------

def stage_engine_and_skills(
    engine_src: Path,
    vault_path: str,
    *,
    workspace_path: str | None = None,
    model_source: tuple[Path, str] | None = None,
) -> dict:
    """(a)+(b)+(d) legs of cowork_workspace_install.sh for one cowork-vm
    workspace: re-copy the engine source into the staging root's
    ``engine/brain/`` and refresh the ``.skill`` bundles into its ``skills/``
    from whatever ``dist/cowork-skills/*.skill`` currently ships in
    ``engine_src`` (tools/release.py already runs tools/package_clients.py
    before every cut, so that dir is the SSOT-version build by the time
    `brain update` runs).

    The second positional argument is the VAULT. It was named
    ``workspace_path`` and called with ``vault_path``; the two are the same
    shape only while the vault sits inside the workspace. ``workspace_path``
    is now a separate keyword and
    :func:`brain.cowork_staging.staging_root` resolves the staging root from
    both, so the VM keeps executing an engine ON the mount after the notes
    leave it.

    Returns a dict with the SSOT/staged versions and skill count so the
    caller can assert-and-fail rather than silently report ok.
    """
    from ..cowork_staging import staging_root_for_write

    callbacks = WorkspaceStageCallbacks(
        packaged_script=_packaged_script,
        resolve_model_source=_resolve_shipped_model_source,
        stage_model_cache=_stage_model_cache,
        ssot_version=_ssot_version,
        read_version_stamp=_read_version_stamp,
    )
    staged = stage_engine_and_skills_impl(
        engine_src,
        vault_path,
        workspace_path=workspace_path,
        model_source=model_source,
        callbacks=callbacks,
    )
    # The frozen VM binaries go to the SAME staging root as the engine they
    # run --- `Path(workspace_path) / ".brain"` split them apart the moment
    # the two paths differ, staging an engine the ELFs could not find.
    bin_status = stage_vm_binaries(
        staging_root_for_write(vault_path, workspace_path), engine_src / "dist"
    )
    binaries_ok, binaries_detail = vm_binaries_verdict(
        bin_status, staged.get("ssot_version")
    )
    return {
        **staged,
        "binaries": bin_status,
        "binaries_ok": binaries_ok,
        "binaries_detail": binaries_detail,
    }


def restage_workspaces(
    engine_src: Path, brainiac_home: Path, run: Runner = _default_runner,
) -> list[dict]:
    return restage_workspaces_impl(
        engine_src,
        brainiac_home,
        run,
        stage_workspace=stage_engine_and_skills,
        resolve_model_source=_resolve_shipped_model_source,
    )


# --------------------------------------------------------------------------
# Before -> after version table
# --------------------------------------------------------------------------

def render_before_after(table: list[dict]) -> str:
    lines = ["Before -> after version table", "-" * 32]
    surface_w = max((len(r["surface"]) for r in table), default=8) + 2
    for r in table:
        lines.append(f"{r['surface']:<{surface_w}}{r['before']:<16} -> {r['after']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# UP-02 — the single top-level orchestrating entry point
# --------------------------------------------------------------------------

def run_update(
    *,
    marketplace_name: str = "brainiac",
    engine_src: Optional[str] = None,
    brainiac_home: Optional[Path] = None,
    claude_home: Optional[Path] = None,
    run: Runner = _default_runner,
    skip_capability_probe: bool = False,
    dry_run: bool = False,
    pin_version: Optional[str] = None,
    pin_artifact: Optional[dict[str, Any]] = None,
    dependency_release: Optional[dict[str, Any]] = None,
    trusted_public_key: Optional[str] = None,
    stage_options: Optional[Any] = None,
    require_policy: bool = False,
    expected_channel: Optional[str] = None,
) -> dict[str, Any]:
    """Chain, in order: capability probe -> marketplace refresh -> per-plugin
    downgrade-safe reinstall -> engine venv refresh -> dist/ rebuild ->
    workspace re-stage -> `brain doctor` verify. One pass/fail, one
    before->after table.

    ``dry_run=True`` runs every read/decision step for real but skips every
    mutating call (marketplace update, plugin install/uninstall, pip install,
    workspace re-stage) — used by the evidence transcript in this session so
    no live plugin store or venv is touched.

    The delegated flow preserves the source ordering contract:
    ``refresh_marketplace(marketplace_name, run=run)`` precedes
    ``before_doctor = run_doctor(``.
    """
    brainiac_home = brainiac_home or Path(
        os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac")
    )
    claude_home = claude_home or claude_home_default()
    resolved_engine_src = resolve_engine_source(
        explicit=engine_src,
        claude_home=claude_home,
    )
    # A marketplace checkout can lag or lead the verified wheel. Never let
    # a different release supply the installer, VM assets or plugin actions.
    scheduled = os.environ.get("BRAIN_AUTO_UPDATE") == "1" and pin_version is not None
    if scheduled:
        from .components import matching_source
        if not matching_source(resolved_engine_src, pin_version):
            resolved_engine_src = None
    callbacks = UpdateFlowCallbacks(
        probe_capability=probe_cli_capability,
        refresh_marketplace=refresh_marketplace,
        run_doctor=run_doctor,
        render_human=render_human,
        decide_plugin_action=decide_plugin_action,
        apply_plugin_action=apply_plugin_action,
        check_installed_cli_plugins=check_installed_cli_plugins,
        # A-03 / RELEASE-09: pass the attested version, artifact, and any verified dependency release.
        refresh_engine_venv=functools.partial(
            refresh_engine_venv,
            pin_version=pin_version,
            pin_artifact=pin_artifact,
            dependency_release=dependency_release,
            trusted_public_key=trusted_public_key,
            stage_options=stage_options,
        ),
        rebuild_dist=rebuild_dist,
        restage_workspaces=restage_workspaces,
        render_before_after=render_before_after,
        compare=_compare,
        reexec_after_engine_move=reexec_after_engine_move,
    )
    if scheduled or os.environ.get('BRAIN_UPDATE_ENGINE_ONLY') == '1':
        from .engine_only import run_engine_only_flow
        flow = functools.partial(
            run_engine_only_flow, engine_src=resolved_engine_src, brainiac_home=brainiac_home,
            claude_home=claude_home, run=run, dry_run=dry_run, callbacks=callbacks)
    else:
        flow = functools.partial(
            run_update_flow,
            marketplace_name=marketplace_name,
            engine_src=resolved_engine_src,
            brainiac_home=brainiac_home,
            claude_home=claude_home,
            run=run,
            skip_capability_probe=skip_capability_probe,
            dry_run=dry_run,
            callbacks=callbacks,
        )
    if scheduled and not dry_run:
        from .transaction import run as run_transaction
        flow = functools.partial(
            run_transaction,
            brainiac_home,
            flow,
            require_policy=require_policy,
            expected_version=pin_version,
            expected_artifact=pin_artifact,
            expected_channel=expected_channel,
        )
    return flow() if dry_run else run_exclusive(brainiac_home, flow)


# The plugin-channel steps live in update/plugins.py and the dist/model staging
# legs in update/model.py since the 2026-08-16 size ratchet; re-exported so
# every `brain.update.<name>` caller and monkeypatch target is unchanged.
# The engine-source and venv-refresh legs live in update/venv.py since the
# 2026-09-04 size ratchet; re-exported so every `brain.update.<name>` caller
# and monkeypatch target is unchanged.
from .venv import (  # noqa: E402,F401  (facade re-export)
    CLAUDE_HOME_ENV_VAR as CLAUDE_HOME_ENV_VAR,
    claude_home_default as claude_home_default,
    _owned_by_current_uid as _owned_by_current_uid,
    _packaged_script as _packaged_script,
    _venv_bin as _venv_bin,
    refresh_engine_venv as refresh_engine_venv,
    resolve_engine_source as resolve_engine_source,
)

from .model import (  # noqa: E402,F401  (facade re-export)
    _VERSION_STAMP_RE as _VERSION_STAMP_RE,
    _read_version_stamp as _read_version_stamp,
    _resolve_shipped_model_source as _resolve_shipped_model_source,
    _stage_model_cache as _stage_model_cache,
    rebuild_dist as rebuild_dist,
)
from .plugins import (  # noqa: E402,F401  (facade re-export)
    REQUIRED_SUBCOMMANDS as REQUIRED_SUBCOMMANDS,
    apply_plugin_action as apply_plugin_action,
    decide_plugin_action as decide_plugin_action,
    probe_cli_capability as probe_cli_capability,
    refresh_marketplace as refresh_marketplace,
)
