"""Keep the engine snapshot through scheduled staging, guide checks and doctor."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import zipfile

from ..atomic_temp import write_json_atomic
from ..cowork_staging import staging_root_for_write, assert_relocated_vault_leaves_no_note_bodies
from .._support import workspace_release as release
from . import rollback, scheduled, workspace_switch


def _complete(home, journal, result):
    if not result.get("ok"):
        back = rollback.recover_full_update(home, journal)
        step = result.setdefault("steps", {}).setdefault("engine_refresh", {})
        step["rollback"] = {"kept": True, "used": True, **back}
        step["ok"] = False
        if back["recovered"]:
            step["new_version"] = journal["from_version"]
        result["notes"] = f"{back['action']}: {result.get('notes', 'update checks failed')}"
        return result
    if not scheduled.same_job_inputs(journal, home, rollback.job_vaults):
        rollback.mark_job_refresh(home, journal["to_version"])
        result["steps"]["engine_refresh"]["job_refresh"] = {"status": "pending"}
    write_json_atomic(rollback._journal(home), {**journal, "phase": "verified"})
    workspace_switch.finish(home, commit=True)
    rollback.discard(home)
    return result


def run(home, flow):
    """Called under the update lock. Only the complete flow owns the snapshot."""
    token = rollback.full_update.set(True)
    try:
        try:
            result = flow()
        except Exception as exc:  # noqa: BLE001 - Roll back even unexpected failures before returning.
            result = {"ok": False, "notes": f"Update stopped: {exc}", "steps": {}}
        journal = rollback.read_journal(home)
        if journal and journal.get("full_update"):
            return _complete(home, journal, result)
        return result
    finally:
        rollback.full_update.reset(token)


def apply(home, manifest, run):
    from .channels import restage_workspaces

    if not workspace_switch.destinations():
        return []
    archive = release.acquire(home, manifest)

    def stage(_source, vault, *, workspace_path, model_source):
        root = staging_root_for_write(vault, workspace_path)
        if workspace_path:
            assert_relocated_vault_leaves_no_note_bodies(workspace_path, vault, caller="signed update")
        if release.mismatch(root, manifest):
            workspace_switch.switch(home, root, archive, manifest)
        return {"version_ok": True, "skills_shipped": len(release.ALL_SKILLS)}

    # Updates keep the existing model and vendor cache. No model download is
    # needed to replace a damaged program or instruction bundle.
    # uv tool and pipx keep the launcher beside the installed interpreter.
    launcher = Path(sys.executable).with_name("brain.exe" if os.name == "nt" else "brain")
    return restage_workspaces(archive, home, run, stage_workspace=stage,
                              brain_bin=launcher if launcher.is_file() else None,
                              resolve_model_source=lambda: (home, "unchanged"))


def deliver(home, claude_home, manifest, run, callbacks, refresh_hook):
    from . import components

    pending = rollback.read_journal(home) or {}
    commit = False
    steps = {"dist_rebuild": {"ok": True, "detail": "signed workspace release"}}
    try:
        workspace_switch.verify_engine(manifest)
        steps["workspace_restage"] = apply(home, manifest, run)
        if any(row["status"] == "failed" for row in steps["workspace_restage"]):
            return steps, callbacks.run_doctor(brainiac_home=home, claude_home=claude_home)
        if os.environ.get("BRAIN_AUTO_UPDATE") == "1":
            steps["pending_plugins"] = components.refresh_plugins(claude_home, run)
        if refresh_hook:
            steps["session_hook"] = refresh_hook(None, claude_home, dry_run=False)
        report = callbacks.run_doctor(brainiac_home=home, claude_home=claude_home)
        if workspace_switch.needs_repair():
            steps["workspace_restage"].append({"status": "failed", "reason": "Incomplete workspace update"})
        commit = not components.check(steps, report)
        return steps, report
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
        steps["dist_rebuild"] = {"ok": False, "detail": f"Workspace release verification failed: {exc}"}
        return steps, None
    finally:
        if not pending.get("full_update"):
            workspace_switch.finish(home, commit=commit)
