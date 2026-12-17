"""Resume post-install checks in the verified engine on the following scheduled run."""
from __future__ import annotations

import subprocess

from .. import update
from .._version import __version__
from .components import check, matching_source, pending_user_plugins, refresh_plugins


def retry(home, previous):
    """Re-resolve trusted inputs. The record carries only component names, never paths or commands."""
    from .flow import _post_install

    claude = update.claude_home_default()
    pending = previous["components"]
    if {"distribution", "workspace"}.intersection(pending):
        source = update.resolve_engine_source(claude_home=claude)
        from .._support import workspace_release
        if not workspace_release.installed() and not matching_source(source, __version__):
            return {"ok": False, "components": pending, "notes": "Waiting for matching workspace files."}
        steps, doctor = _post_install(source, home, claude, update._default_runner, False, update, True)
    else:
        steps = {"pending_plugins": refresh_plugins(claude, update._default_runner)}
        if "session hook" in pending:
            from .flow import _refresh_existing_hooks, _run_session_hook
            if _refresh_existing_hooks(claude, False):
                steps["session_hook"] = _run_session_hook(None, claude, dry_run=False)
        doctor = update.run_doctor(brainiac_home=home, claude_home=claude)
    remaining = sorted(set(check(steps, doctor) + pending_user_plugins(claude, pending)))
    if doctor is None:
        remaining = sorted(set(remaining + pending))
    return {"ok": not remaining, "components": remaining, "notes": ", ".join(remaining)}


def resume(home, installed, previous, today, record):
    """Reuse the host lock and daily retry limit. No second installer or stored commands."""
    from ..lock import WriterLockBusy, writer_lock
    from . import rollback
    from .host_lock import UPDATE_LOCK_FILENAME

    if installed != __version__:
        return None
    from .workspace_switch import needs_repair

    original = previous
    repair = previous and previous.get("components") and previous.get("latest") == installed
    if not repair and (not previous or previous.get("status") == "applied") and needs_repair():
        previous = {"latest": installed, "components": ["workspace"], "attempts": 0, "source": "pypi"}
        repair = True
    if not repair:
        return None
    try:
        with writer_lock(home / UPDATE_LOCK_FILENAME, verb="update-retry", timeout=0.1):
            if rollback.journal_present(home) or update.read_update_state(home) != original:
                return {"auto_update": "deferred", "reason": "update state changed"}
            decision = update.retry_decision(previous, today)
            if decision != "retry":
                return {"auto_update": "escalated" if decision == "escalate" else "skipped",
                        "reason": previous.get("detail") or "Pending component checks",
                        "components": previous["components"], "latest": installed}
            try:
                report = retry(home, previous)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                report = {"ok": False, "notes": str(exc), "components": previous["components"]}
            return record(home, report=report, installed=installed, latest=installed,
                          source=previous.get("source"), today=today,
                          previous_attempts=previous["attempts"])
    except WriterLockBusy:
        return {"auto_update": "deferred", "reason": "another update is running"}
