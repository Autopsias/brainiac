"""Update execution flow.

``update`` is the ``brain.update`` module, passed in by its callers: an import
of it here, also a lazy one, would close an import cycle (ADR-0016 section 9).
Steps are looked up on it at call time, so a patch on ``brain.update`` works.
"""
from __future__ import annotations

import os
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

from .channels import Runner
from . import scheduled
from ..runtime.reexec import engine_version_moved


def _record_doctor_after(
    result: dict[str, Any],
    update: ModuleType,
    brainiac_home: Path,
    claude_home: Path,
) -> None:
    """Store the post-failure doctor rendering in the update result."""
    result["steps"]["doctor_after"] = update.render_human(
        update.run_doctor(
            brainiac_home=brainiac_home,
            claude_home=claude_home,
        )
    )


def _run_plugin_reinstall(
    before_doctor: dict[str, Any],
    claude_home: Path,
    marketplace_name: str,
    run: Runner,
    *,
    dry_run: bool,
    update: ModuleType,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply the ordered CLI plugin actions selected by the doctor."""
    plugin_rows = [
        row for row in before_doctor["rows"]
        if row["surface"].startswith("Installed CLI plugin")
    ]
    plugin_actions: list[dict[str, Any]] = []
    half_applied: list[dict[str, Any]] = []
    failed_updates: list[dict[str, Any]] = []
    for row in plugin_rows:
        raw = row.get("raw") or {}
        installed = raw.get("installed")
        marketplace = raw.get("marketplace")
        plugin_name = row["surface"].split("(", 1)[1].rstrip(")")
        action = update.decide_plugin_action(installed, marketplace)
        if raw.get("installed_elsewhere"):  # another marketplace's copy: never add a duplicate
            applied = {"action": "skip", "ok": True,
                       "detail": f"installed as {', '.join(raw['installed_elsewhere'])} — not managed here"}
        elif dry_run:
            applied = {"action": action, "ok": True, "detail": f"[dry-run] would {action}"}
        else:
            applied = update.apply_plugin_action(
                action,
                plugin_name,
                marketplace_name,
                run=run,
                **({"targets": raw["stale_copies"]} if raw.get("stale_copies") else {}),
            )
            if action == "update" and applied.get("ok"):
                refreshed = update.check_installed_cli_plugins(
                    claude_home,
                    "",
                    marketplace_name,
                )
                after_row = next(
                    (
                        refreshed_row for refreshed_row in refreshed
                        if refreshed_row["surface"] == row["surface"]
                    ),
                    None,
                )
                after_version = (after_row or {}).get("raw", {}).get("installed")
                if after_version == installed:
                    applied = {
                        **applied,
                        "ok": False,
                        "detail": (
                            f"plugin {plugin_name} still at {installed} after update — "
                            "the claude plugin CLI no-op'd; run `/plugin update "
                            f"{plugin_name}@{marketplace_name}` manually and restart"
                        ),
                    }
        plugin_actions.append({
            "plugin": plugin_name,
            "installed_before": installed,
            "marketplace": marketplace,
            **applied,
        })
        if applied.get("half_applied"):
            half_applied.append(applied)
        elif action == "update" and not applied.get("ok"):
            failed_updates.append(applied)
    return plugin_actions, half_applied, failed_updates


def _run_engine_refresh(
    engine_src: Optional[Path],
    brainiac_home: Path,
    before_table: dict[str, str],
    run: Runner,
    *,
    dry_run: bool,
    update: ModuleType,
    refresh_options: dict[str, Any],
) -> dict[str, Any]:
    """Refresh the selected engine installation or describe a dry run."""
    if dry_run:
        return {
            "ok": True,
            "old_version": before_table.get("Host engine venv", "unknown"),
            "new_version": "[dry-run] not executed",
            "detail": "[dry-run] pip -e skipped",
        }
    result = update.refresh_engine_venv(
        engine_src,
        brainiac_home,
        run=run,
        **refresh_options,
    )
    update.reexec_after_engine_move(result, dry_run=dry_run)
    return result


def _run_dist_rebuild(
    engine_src: Optional[Path],
    run: Runner,
    *,
    dry_run: bool,
    update: ModuleType,
) -> tuple[dict[str, Any], bool, str]:
    """Rebuild distributable client bundles when a checkout is available."""
    engine_src_available = (
        engine_src is not None and (engine_src / "pyproject.toml").exists()
    )
    no_checkout_detail = (
        "skipped — no local checkout resolved (tried explicit/$BRAINIAC_ENGINE_SRC/"
        "__file__/marketplace installLocation) (a PyPI-first install "
        "has none by default; only needed to re-stage Cowork workspaces — clone "
        "https://github.com/Autopsias/brainiac.git and pass --engine-src, or set "
        "$BRAINIAC_ENGINE_SRC, if you use Cowork)"
    )
    if dry_run:
        dist_rebuild = {
            "ok": True,
            "detail": "[dry-run] tools/package_clients.py (skipped)",
        }
    elif not engine_src_available:
        dist_rebuild = {
            "ok": True,
            "skipped": True,
            "detail": no_checkout_detail,
        }
    else:
        dist_rebuild = update.rebuild_dist(engine_src, run=run)
    return dist_rebuild, engine_src_available, no_checkout_detail


def _run_workspace_restage(
    engine_src: Optional[Path],
    brainiac_home: Path,
    run: Runner,
    *,
    dry_run: bool,
    engine_src_available: bool,
    no_checkout_detail: str,
    update: ModuleType,
) -> list[dict[str, Any]]:
    """Restage Cowork workspaces only when the update has a checkout."""
    if dry_run:
        return [{
            "workspace_path": "[dry-run]",
            "target": "n/a",
            "status": "skipped",
            "reason": "dry-run: no re-stage executed",
        }]
    if not engine_src_available:
        return [{
            "workspace_path": "n/a",
            "target": "n/a",
            "status": "skipped",
            "reason": no_checkout_detail,
        }]
    return update.restage_workspaces(
        engine_src,
        brainiac_home,
        run=run,
    )


_DESKTOP_SURFACES = ("Desktop/Cowork plugin store", "Claude Desktop Brainiac servers")


def _doctor_snapshot(report: dict[str, Any], update: ModuleType) -> str:
    """Only final Desktop actions belong in the user steps, never in both snapshots."""
    rows = [dict(row, remediation=None) if row["surface"].startswith(_DESKTOP_SURFACES) else row
            for row in report["rows"]]
    return update.render_human(dict(report, rows=rows))


def _desktop_residual(after_doctor: dict[str, Any], compare: Any) -> list[str]:
    """Prefer the compatibility verdict. Only legacy reports lack action_needed."""
    ssot = after_doctor.get("ssot_version") or "0.0.0"
    steps = []
    for row in after_doctor["rows"]:
        if not row["surface"].startswith(_DESKTOP_SURFACES):
            continue
        raw = row.get("raw") or {}
        need = raw.get("action_needed")
        if need is None:
            need = bool(raw.get("version")) and compare(str(raw["version"]), ssot) < 0
        if need:
            step = row.get("remediation") or f"{row['surface']} is STALE. See brain doctor."
            if step not in steps:
                steps.append(step)
    return steps


def _finalize_update(
    result: dict[str, Any],
    before_table: dict[str, str],
    after_doctor: dict[str, Any],
    update: ModuleType,
) -> None:
    """Build the final before/after table and completion note."""
    result["steps"]["doctor_after"] = _doctor_snapshot(after_doctor, update)
    result["desktop_plugins"] = {
        row["surface"]: row.get("raw", {}) for row in after_doctor["rows"]
        if row["surface"].startswith("Desktop/Cowork plugin store")
    }
    result["residual_human_steps"].extend(_desktop_residual(after_doctor, update._compare))

    table: list[dict[str, str]] = []
    surfaces = sorted(set(before_table) | {
        row["surface"] for row in after_doctor["rows"]
    })
    for surface in surfaces:
        after_value = next(
            (
                row["detail"] for row in after_doctor["rows"]
                if row["surface"] == surface
            ),
            "n/a",
        )
        table.append({
            "surface": surface,
            "before": before_table.get(surface, "n/a"),
            "after": after_value,
        })
    result["before_after"] = table
    result["before_after_rendered"] = update.render_before_after(table)
    result["ok"] = after_doctor["ok"]
    result["notes"] = (
        "update complete, all required surfaces current"
        if after_doctor["ok"]
        else (
            f"update ran to completion but {after_doctor['stale_count']} required "
            "surface(s) still stale — see brain doctor output above"
        )
    )


def _prepare_update(
    marketplace_name: str,
    brainiac_home: Path,
    claude_home: Path,
    run: Runner,
    *,
    skip_capability_probe: bool,
    dry_run: bool,
    update: ModuleType,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, str] | None]:
    """Run the guarded marketplace refresh and capture the before state."""
    result: dict[str, Any] = {
        "ok": False,
        "steps": {},
        "before_after": [],
        "residual_human_steps": [],
    }
    probe: dict[str, Any]
    if skip_capability_probe:
        probe = {"ok": True, "reason": "probe skipped by caller", "manual_commands": []}
    else:
        probe = update.probe_cli_capability(run=run)
    result["steps"]["capability_probe"] = probe
    if not probe["ok"]:
        result["notes"] = (
            "BLOCKED before any destructive call: "
            + probe["reason"]
            + ". Manual commands: "
            + "; ".join(probe["manual_commands"])
        )
        return result, None, None

    if dry_run:
        marketplace_result = {
            "ok": True,
            "detail": (
                "[dry-run] claude plugin marketplace update "
                f"{marketplace_name} (skipped)"
            ),
        }
    else:
        marketplace_result = update.refresh_marketplace(marketplace_name, run=run)
    result["steps"]["marketplace_refresh"] = marketplace_result
    if not marketplace_result["ok"]:
        result["notes"] = (
            f"marketplace refresh failed: {marketplace_result['detail']} — "
            "stopping before any plugin mutation."
        )
        return result, None, None

    before_doctor = update.run_doctor(
        brainiac_home=brainiac_home,
        claude_home=claude_home,
    )
    before_table = {row["surface"]: row["detail"] for row in before_doctor["rows"]}
    result["steps"]["doctor_before"] = _doctor_snapshot(before_doctor, update)
    return result, before_doctor, before_table


def _apply_plugin_actions(
    result: dict[str, Any],
    before_doctor: dict[str, Any],
    claude_home: Path,
    marketplace_name: str,
    brainiac_home: Path,
    run: Runner,
    *,
    dry_run: bool,
    update: ModuleType,
) -> bool:
    """Apply plugin actions and record a post-failure doctor report."""
    plugin_actions, half_applied, failed_updates = _run_plugin_reinstall(
        before_doctor,
        claude_home,
        marketplace_name,
        run,
        dry_run=dry_run,
        update=update,
    )
    result["steps"]["plugin_reinstall"] = plugin_actions
    if half_applied:
        result["notes"] = (
            "update INCOMPLETE — surfaces at mixed versions: a reinstall "
            "half-applied (uninstall ok, install failed). Recovery: "
            + "; ".join(item["recovery_command"] for item in half_applied)
        )
        _record_doctor_after(result, update, brainiac_home, claude_home)
        return False
    if failed_updates:
        result["notes"] = (
            "update INCOMPLETE — plugin update no-op'd: "
            + "; ".join(item["detail"] for item in failed_updates)
        )
        _record_doctor_after(result, update, brainiac_home, claude_home)
        return False
    return True


def _run_session_hook(
    engine_src: Optional[Path], claude_home: Path, *, dry_run: bool,
) -> dict[str, Any]:
    """Re-place and re-register EVERY shipped Claude Code hook on each update.

    It rides the update rather than only the install for the reason every
    other staging leg here does: the hook is a thin caller whose CONTENT this
    engine owns, and a host carrying an older copy has no other way to be
    fixed. Hosts updating from before 0.20.25 carry the pre-0.20.7 INLINE
    implementation of the whole digest — one that reads notify markers and so
    reports findings that cleared two days ago.

    Never fatal to the update: a failed hook refresh costs a banner, while
    stopping here would cost the engine refresh that already succeeded."""
    if dry_run:
        return {"ok": True, "script": "skipped", "settings": "skipped",
                "detail": "dry run"}
    try:
        from ..hooks import session_hook
        from .venv import _packaged_script, _venv_bin

        # A release runs this from its own test venv: pinning that interpreter broke the
        # guard once its folder was cleaned (2026-12-23), so pin the stock venv when it
        # works. Never $BRAINIAC_HOME: a project can set it, and it may not choose the guard's engine.
        brain, python = (_venv_bin(Path.home() / ".brainiac" / "venv", n) for n in ("brain", "python"))
        stock = all(os.access(p, os.X_OK) for p in (brain, python))
        programs = (str(brain), str(python)) if stock else ("", "")
        results = session_hook.install_all(
            claude_home, lambda name: _packaged_script(name, engine_src), programs=programs)
        # Aggregated into ONE step dict: every hook must succeed for the step
        # to be ok, and the per-hook detail rides along so a failure names
        # WHICH hook rather than just the step.
        return {"ok": all(r["ok"] for r in results),
                "script": "; ".join(f"{r['hook']}={r['script']}" for r in results),
                "settings": "; ".join(f"{r['hook']}={r['settings']}" for r in results),
                "hooks": results}
    except Exception as exc:  # noqa: BLE001 — a banner must never fail an update
        return {"ok": False, "script": "error", "settings": "skipped",
                "detail": f"{type(exc).__name__}: {exc}"}


def _refresh_existing_hooks(claude_home, dry_run):
    from ..hooks.session_hook import HOOKS, _is_registered
    return (not dry_run and os.environ.get("BRAIN_AUTO_UPDATE") == "1"
            and os.environ.get("BRAIN_UPDATE_ENGINE_ONLY") != "1"
            and all(_is_registered(claude_home, hook) for hook in HOOKS))


def _post_install(engine_src, brainiac_home, claude_home, run, dry_run, update, engine_only):
    """Rebuild, stage and check once, in the engine that owns these definitions.

    An installed older version calls this with these 7 positional values
    (``scheduled._FINISH``). Keep their number and order."""
    if not dry_run:
        from . import transaction
        from .._support import workspace_release
        manifest = workspace_release.installed()
        if manifest:
            hook = _run_session_hook if _refresh_existing_hooks(claude_home, False) else None
            return transaction.deliver(brainiac_home, claude_home, manifest, run, update, hook)
    if os.environ.get("BRAIN_AUTO_UPDATE") == "1":
        from .._version import __version__
        from .components import matching_source
        if not matching_source(engine_src, __version__):
            engine_src = None
    dist, has_source, no_source = _run_dist_rebuild(
        engine_src, run, dry_run=dry_run, update=update)
    steps = {"dist_rebuild": dist}
    if not dist["ok"] and not dry_run:
        return steps, None
    steps["workspace_restage"] = _run_workspace_restage(
        engine_src, brainiac_home, run, dry_run=dry_run, engine_src_available=has_source,
        no_checkout_detail=no_source, update=update)
    if not dry_run and os.environ.get("BRAIN_AUTO_UPDATE") == "1":
        from .components import refresh_plugins
        steps["pending_plugins"] = refresh_plugins(claude_home, run)
    if not engine_only or _refresh_existing_hooks(claude_home, dry_run):
        steps["session_hook"] = _run_session_hook(engine_src, claude_home, dry_run=dry_run)
    return steps, update.run_doctor(brainiac_home=brainiac_home, claude_home=claude_home)


def _finish(result, table, before, engine_src, brainiac_home, claude_home, run, dry_run, update):
    refresh = result["steps"]["engine_refresh"]
    engine_only = result.get("mode") == "engine-only"
    if refresh.get("installed_python") and engine_version_moved(refresh):
        steps, after = scheduled.finish_in_installed_engine(
            refresh, engine_src, brainiac_home, claude_home, engine_only)
    else:
        steps, after = _post_install(engine_src, brainiac_home, claude_home, run, dry_run,
                                     update, engine_only)
    result["steps"].update(steps)
    if refresh.get("installed_python"):
        from .components import check
        result["components"] = check(steps, after)
    if after is None:
        result["notes"] = f"dist rebuild failed: {steps['dist_rebuild']['detail']}"
        return result
    _finalize_update(result, table, after, update)
    from .components import only_existing_vault_warnings
    if not after["ok"] and only_existing_vault_warnings(before, after):
        result.update(ok=True, notes="Update checks passed. Existing vault warnings remain in brain doctor.")
    if result.get("components"):
        result.update(ok=False, notes="Pending components: " + ", ".join(result["components"]))
    failed = [row for row in steps["workspace_restage"] if row.get("status") == "failed"]
    if failed:
        result["ok"] = False
        result["notes"] = "workspace re-stage failed: " + "; ".join(
            str(row.get("reason") or row.get("workspace_path") or "unknown failure") for row in failed)
    return result


def run_engine_only_flow(
    *, engine_src, brainiac_home, claude_home, run, dry_run, update, refresh_options,
) -> dict:
    """Engine-only update path (explicit opt-in or automatic when ``claude`` CLI
    is missing): keeps engine/channel guards and doctor gate without Claude writes."""
    result = {'ok': False, 'steps': {}, 'before_after': [], 'residual_human_steps': [],
              'mode': 'engine-only'}
    for name in ('capability_probe', 'marketplace_refresh', 'plugin_reinstall', 'session_hook'):
        result['steps'][name] = {'ok': True, 'skipped': True,
                                  'detail': 'engine-only mode; no Claude mutation'}
    before = update.run_doctor(brainiac_home=brainiac_home, claude_home=claude_home)
    table = {row['surface']: row['detail'] for row in before['rows']}
    result['steps']['doctor_before'] = _doctor_snapshot(before, update)
    refreshed = _run_engine_refresh(engine_src, brainiac_home, table, run, dry_run=dry_run,
                                    update=update, refresh_options=refresh_options)
    result['steps']['engine_refresh'] = refreshed
    if not refreshed['ok'] and not dry_run:
        result['notes'] = f"engine refresh failed: {refreshed['detail']}"
        return result
    return _finish(result, table, before, engine_src, brainiac_home, claude_home, run, dry_run, update)


def run_update_flow(
    *,
    marketplace_name: str,
    engine_src: Optional[Path],
    brainiac_home: Path,
    claude_home: Path,
    run: Runner,
    skip_capability_probe: bool,
    dry_run: bool,
    update: ModuleType,
    refresh_options: dict[str, Any],
) -> dict[str, Any]:
    """Execute the ordered update steps."""
    result, before_doctor, before_table = _prepare_update(
        marketplace_name,
        brainiac_home,
        claude_home,
        run,
        skip_capability_probe=skip_capability_probe,
        dry_run=dry_run,
        update=update,
    )
    if before_doctor is None or before_table is None:
        probe = result["steps"].get("capability_probe") or {}
        if probe.get("code") == "cli-missing" or (
            probe.get("code") is None and probe.get("reason") == "`claude` CLI not found on PATH"
        ):
            # CARE-08: a host without Claude Code has no plugins to update, but
            # its engine (first upgrade, unfinished switch, pending job refresh)
            # must still be updated, with the same guards and switch back.
            return run_engine_only_flow(
                engine_src=engine_src, brainiac_home=brainiac_home, claude_home=claude_home,
                run=run, dry_run=dry_run, update=update, refresh_options=refresh_options)
        return result
    if not _apply_plugin_actions(
        result,
        before_doctor,
        claude_home,
        marketplace_name,
        brainiac_home,
        run,
        dry_run=dry_run,
        update=update,
    ):
        return result

    engine_result = _run_engine_refresh(
        engine_src,
        brainiac_home,
        before_table,
        run,
        dry_run=dry_run,
        update=update,
        refresh_options=refresh_options,
    )
    result["steps"]["engine_refresh"] = engine_result
    if not engine_result["ok"] and not dry_run:
        result["notes"] = (
            f"engine venv refresh failed: {engine_result['detail']} — "
            "stopping before workspace re-stage."
        )
        return result

    return _finish(result, before_table, before_doctor, engine_src, brainiac_home, claude_home, run, dry_run, update)
