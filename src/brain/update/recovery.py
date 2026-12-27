"""Resume post-install checks in the verified engine on the following scheduled run."""
from __future__ import annotations

import json
import subprocess
from typing import Any, cast

from .. import update
from .._version import __version__
from ..atomic_temp import write_text_atomic
from .components import check, matching_source, pending_user_plugins, refresh_plugins

REPAIR_STATE_FILENAME = "workspace-repair-state.json"


def _read_repair_state(home, installed):
    path = home / REPAIR_STATE_FILENAME
    base = {
        "latest": installed,
        "components": ["workspace"],
        "attempts": 0,
        "attempted_on": None,
        "source": "pypi",
        "detail": "",
    }
    if not path.exists():
        return base
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — unreadable repair state resets cleanly
        return base
    if not isinstance(data, dict) or data.get("latest") != installed:
        return base
    return {
        **base,
        "attempts": int(data.get("attempts", 0) or 0),
        "attempted_on": data.get("attempted_on"),
        "detail": str(data.get("detail") or ""),
    }


def _clear_repair_state(home):
    try:
        (home / REPAIR_STATE_FILENAME).unlink()
    except FileNotFoundError:
        pass


def _record_preserved_repair(home, *, installed, report, today, previous_attempts):
    if report.get("ok"):
        _clear_repair_state(home)
        return {"auto_update": "repaired", "latest": installed, "offline_repair": True}
    attempts = previous_attempts + 1
    escalated = attempts >= update.UPDATE_RETRY_ESCALATE_AFTER
    detail = str(report.get("notes") or "Pending component checks")[:200]
    path = home / REPAIR_STATE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(
        path,
        json.dumps({
            "latest": installed,
            "components": report.get("components") or ["workspace"],
            "attempts": attempts,
            "attempted_on": today.isoformat(),
            "escalated": escalated,
            "detail": detail,
        }),
    )
    return {
        "auto_update": "failed" if escalated else "deferred",
        "reason": detail,
        "components": report.get("components") or ["workspace"],
        "latest": installed,
        "attempts": attempts,
    }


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
    repair = bool(previous and previous.get("components") and previous.get("latest") == installed)
    preserve_pending = False
    if not repair and needs_repair():
        preserve_pending = bool(
            previous
            and previous.get("latest") != installed
            and previous.get("status") in ("available", "held", "failed", "repairing")
        )
        if not previous or previous.get("status") == "applied" or preserve_pending:
            previous = (
                _read_repair_state(home, installed)
                if preserve_pending
                else {"latest": installed, "components": ["workspace"], "attempts": 0, "source": "pypi"}
            )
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
            if preserve_pending:
                return _record_preserved_repair(
                    home, installed=installed, report=report, today=today,
                    previous_attempts=int(cast(Any, previous.get("attempts", 0)) or 0),
                )
            if report.get("ok"):
                _clear_repair_state(home)
            return record(home, report=report, installed=installed, latest=installed,
                          source=previous.get("source"), today=today,
                          previous_attempts=previous["attempts"])
    except WriterLockBusy:
        return {"auto_update": "deferred", "reason": "another update is running"}
