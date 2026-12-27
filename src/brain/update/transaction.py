"""Keep the engine snapshot through scheduled staging, guide checks and doctor."""
from __future__ import annotations

import hmac
import os
from pathlib import Path
import sys
from typing import Any, Callable, cast
import zipfile

from ..atomic_temp import write_json_atomic
from ..cowork_staging import staging_root_for_write, assert_relocated_vault_leaves_no_note_bodies
from .._support import workspace_release as release
from ._rollback_compat import (  # noqa: F401
    MIGRATION_BARRIER_FILENAME as MIGRATION_BARRIER_FILENAME,
    check_rollback_compatibility as check_rollback_compatibility,
    read_migration_barrier as read_migration_barrier,
    record_irreversible_migration as record_irreversible_migration,
    snapshot_compatibility_fields as snapshot_compatibility_fields,
)
from ._tuf_core import is_hex64
from . import rollback, scheduled, workspace_switch

_ALLOWED_CHANNELS = frozenset({"pilot", "stable"})
_INCOMPATIBLE_SNAPSHOT_CODES = frozenset({"unverified_snapshot_refused", "snapshot_digest_mismatch"})


def _nonempty_str(val: Any) -> str | None:
    return val.strip() if isinstance(val, str) and val.strip() else None


def _parse_optional_sha(val: Any, label: str) -> str | None:
    if val is None:
        return None
    if not is_hex64(val):
        raise ValueError(f"{label} must be 64 lowercase hex chars")
    return val


def _extract_expected_identity(
    journal: dict[str, Any],
    result: Any = None,
    *,
    expected_version: str | None = None,
    expected_artifact: dict[str, Any] | None = None,
    expected_artifact_sha256: str | None = None,
    expected_channel: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve and cross-check expected version, wheel SHA-256, and channel."""
    e_ver = _nonempty_str(expected_version)
    if expected_version is not None and e_ver is None:
        raise ValueError("expected_version must be a non-empty string")
    j_ver = _nonempty_str(journal.get("to_version"))
    if e_ver and j_ver and e_ver != j_ver:
        raise ValueError(f"expected version {e_ver!r} disagrees with journal to_version {j_ver!r}")
    art_sha: str | None = None
    if expected_artifact is not None:
        if not isinstance(expected_artifact, dict) or not is_hex64(expected_artifact.get("sha256")):
            raise ValueError("expected_artifact must be a mapping with a 64 lowercase hex sha256")
        art_sha = expected_artifact["sha256"]
    arg_sha = _parse_optional_sha(expected_artifact_sha256, "expected_artifact_sha256")
    j_sha = _parse_optional_sha(journal.get("to_artifact_sha256"), "journal.to_artifact_sha256")
    steps = result.get("steps") if isinstance(result, dict) else None
    refresh = steps.get("engine_refresh") if isinstance(steps, dict) else None
    dep = refresh.get("dependency_update") if isinstance(refresh, dict) else None
    r_sha = _parse_optional_sha(dep.get("wheel_sha256") if isinstance(dep, dict) else None, "dependency_update.wheel_sha256")
    shas = [s for s in (art_sha, arg_sha, j_sha, r_sha) if s is not None]
    if any(not hmac.compare_digest(s, shas[0]) for s in shas[1:]):
        raise ValueError("activated artifact digest disagrees across expected, journal, and result")
    if expected_channel is not None and expected_channel not in _ALLOWED_CHANNELS:
        raise ValueError(f"unsupported expected_channel {expected_channel!r}")
    j_ch = journal.get("to_channel")
    if j_ch is not None and j_ch not in _ALLOWED_CHANNELS:
        raise ValueError(f"unsupported journal to_channel {j_ch!r}")
    if expected_channel and j_ch and expected_channel != j_ch:
        raise ValueError(f"expected channel {expected_channel!r} disagrees with journal to_channel {j_ch!r}")
    return e_ver or j_ver, (shas[0] if shas else None), expected_channel or j_ch


def _verify_policy_verdict(
    verdict: Any,
    *,
    expected_version: str | None,
    expected_sha256: str | None,
    expected_channel: str | None,
    require_artifact_digest: bool,
) -> tuple[bool, str, str]:
    """Require strict boolean eligibility plus exact version, channel, and digest match."""
    if not isinstance(verdict, dict) or verdict.get("eligible") is not True:
        code = verdict.get("reason_code") if isinstance(verdict, dict) and isinstance(verdict.get("reason_code"), str) else "release_withdrawn"
        detail = str((verdict if isinstance(verdict, dict) else {}).get("detail") or "release withdrawn before confirmation")
        return False, code, detail
    verdict_ver = _nonempty_str(verdict.get("version"))
    if expected_version is not None and verdict_ver != expected_version:
        return False, "feed_untrusted", f"policy verdict version {verdict_ver!r} disagrees with activated version {expected_version!r}"
    if expected_channel is not None and verdict.get("channel") != expected_channel:
        return False, "feed_untrusted", f"policy verdict channel {verdict.get('channel')!r} disagrees with activated channel {expected_channel!r}"
    if require_artifact_digest or expected_sha256 is not None or verdict.get("tuf_verified") is True:
        if expected_version is None:
            return False, "policy_missing", "missing target version for post-activation policy check"
        if not is_hex64(expected_sha256):
            return False, "feed_untrusted", "missing expected artifact sha256 for post-activation policy check"
        assert expected_sha256 is not None
        art = verdict.get("artifact")
        art_sha = art.get("sha256") if isinstance(art, dict) else None
        if not is_hex64(art_sha) or not hmac.compare_digest(cast(str, art_sha), expected_sha256):
            return False, "feed_untrusted", "activated artifact digest disagrees with fresh signed release policy"
    return True, "ok_eligible", ""


def _default_policy_recheck(
    home: Path,
    journal: dict[str, Any],
    *,
    expected_version: str | None = None,
    expected_sha256: str | None = None,
    expected_channel: str | None = None,
) -> dict[str, Any]:
    from . import release_policy

    to_ver = expected_version or _nonempty_str(journal.get("to_version"))
    if not to_ver:
        return {"ok": False, "eligible": False, "reason_code": "policy_missing", "detail": "missing target version for post-activation policy check"}
    to_sha = expected_sha256 or _nonempty_str(journal.get("to_artifact_sha256"))
    if not is_hex64(to_sha):
        return {"ok": False, "eligible": False, "reason_code": "feed_untrusted", "detail": "missing expected artifact sha256 for post-activation policy check"}
    return release_policy.evaluate_release_eligibility(
        home, requested_version=to_ver, expected_sha256=to_sha, channel=expected_channel,
    )


def _resolve_policy_recheck(
    home: Path,
    policy_recheck: Callable[[dict[str, Any]], dict[str, Any]] | None,
    *,
    require_policy: bool,
    expected_version: str | None,
    expected_sha256: str | None,
    expected_channel: str | None,
) -> tuple[Callable[[dict[str, Any]], dict[str, Any]] | None, bool]:
    """Return ``(policy_fn, require_artifact_digest)`` for policy-gated or configured updates."""
    if policy_recheck is not None:
        return policy_recheck, bool(require_policy or expected_sha256 is not None)
    from . import release_policy

    if require_policy or release_policy.policy_configured(home):
        return (
            lambda j: _default_policy_recheck(
                home, j, expected_version=expected_version, expected_sha256=expected_sha256, expected_channel=expected_channel,
            ),
            True,
        )
    return None, False


def _default_activation_check(result: Any) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def _check(journal: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(result, dict) or result.get("ok") is not True:
            notes = result.get("notes") if isinstance(result, dict) else None
            return {"ok": False, "reason": str(notes or "update verification failed")}
        comps = result.get("components")
        if comps is not None and (not isinstance(comps, list) or len(comps) > 0):
            return {"ok": False, "reason": "pending components remain after activation"}
        steps = result.get("steps")
        if not isinstance(steps, dict):
            return {"ok": False, "reason": "update result missing steps mapping"}
        refresh = steps.get("engine_refresh")
        if not isinstance(refresh, dict) or refresh.get("ok") is not True:
            detail = refresh.get("detail") if isinstance(refresh, dict) else None
            return {"ok": False, "reason": str(detail or "engine refresh did not confirm ok")}
        return {"ok": True, "version": journal.get("to_version")}
    return _check


def _safe_read_journal(home: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        journal = rollback.read_journal(home)
    except Exception as exc:  # noqa: BLE001 — unreadable journal must yield an explicit safe hold
        return None, f"failed to read activation journal: {type(exc).__name__}: {exc}"
    if journal is None:
        try:
            present = rollback.journal_present(home)
        except Exception as exc:  # noqa: BLE001
            return None, f"failed to inspect activation journal: {type(exc).__name__}: {exc}"
        return (None, "the activation journal cannot be read") if present else (None, None)
    if not isinstance(journal, dict):
        return None, "the activation journal is not a JSON object"
    return journal, None


def _safe_recover(home: Path, journal: dict[str, Any]) -> dict[str, Any]:
    try:
        back = rollback.recover_full_update(home, journal)
    except Exception as exc:  # noqa: BLE001 — recovery failure becomes an explicit safe hold
        return {
            "restored": False, "recovered": False, "held": True, "interrupted": True,
            "reason_code": "rollback_error_held",
            "reason": f"rollback recovery failed: {type(exc).__name__}: {exc}",
            "action": "rollback held",
        }
    if not isinstance(back, dict):
        return {
            "restored": False, "recovered": False, "held": True, "interrupted": True,
            "reason_code": "rollback_error_held",
            "reason": "rollback recovery returned non-mapping result",
            "action": "rollback held",
        }
    return back


def _held_or_action(back: dict[str, Any], failure_action: str) -> tuple[bool, str, str | None]:
    recovered = back.get("recovered") is True
    held = back.get("held") is True or not recovered
    back_code = back.get("reason_code") if isinstance(back.get("reason_code"), str) else None
    if not held:
        return False, failure_action, back_code
    if back_code == "incompatible_rollback_held":
        return True, "held_incompatible_migration", back_code
    if back_code in _INCOMPATIBLE_SNAPSHOT_CODES:
        return True, "held_incompatible_snapshot", back_code
    return True, "held_rollback_failed", back_code


def _fail_activation(
    home: Path,
    journal: dict[str, Any],
    *,
    failure_action: str,
    default_code: str,
    reason: str,
    reason_code: str | None = None,
    policy_checked: bool,
    check: Any = None,
) -> dict[str, Any]:
    """Single fail-closed exit for post-activation rejection or callback error."""
    back = _safe_recover(home, journal)
    held, action, back_code = _held_or_action(back, failure_action)
    out: dict[str, Any] = {
        "ok": False,
        "held": held,
        "action": action,
        "reason_code": back_code or reason_code or default_code,
        "reason": reason,
        "policy_checked": policy_checked,
        "rollback": back,
    }
    if check is not None:
        out["check"] = check
    return out


def _apply_rollback_to_result(result: dict[str, Any], journal: dict[str, Any], back: dict[str, Any], notes: str) -> dict[str, Any]:
    steps = result.get("steps")
    if not isinstance(steps, dict):
        steps = {}
        result["steps"] = steps
    step = steps.get("engine_refresh")
    if not isinstance(step, dict):
        step = {}
        steps["engine_refresh"] = step
    recovered = back.get("recovered") is True
    held = back.get("held") is True or not recovered
    step["rollback"] = {"kept": True, "used": recovered, **back}
    step["ok"] = False
    if recovered and "from_version" in journal:
        step["new_version"] = journal["from_version"]
    result["ok"] = False
    if held:
        result["held"] = True
    result["notes"] = notes
    return result


def _complete(
    home,
    journal,
    result: Any,
    *,
    post_activation_check=None,
    policy_recheck=None,
    require_policy=False,
    expected_version=None,
    expected_artifact=None,
    expected_channel=None,
):
    if not isinstance(result, dict):
        result = {"ok": False, "notes": "update flow returned non-mapping result", "steps": {}}
    if result.get("ok") is not True:
        back = _safe_recover(home, journal)
        return _apply_rollback_to_result(
            result, journal, back, f"{back.get('action') or 'rollback held'}: {result.get('notes', 'update checks failed')}",
        )
    try:
        eff_ver, eff_sha, eff_ch = _extract_expected_identity(
            journal, result,
            expected_version=expected_version,
            expected_artifact=expected_artifact,
            expected_channel=expected_channel,
        )
        needs_refresh, target_vaults = rollback.schedule_refresh_targets(
            home, journal, same_inputs_fn=scheduled.same_job_inputs,
        )
        check_fn = post_activation_check or _default_activation_check(result)
        policy_fn, require_digest = _resolve_policy_recheck(
            home, policy_recheck, require_policy=require_policy,
            expected_version=eff_ver, expected_sha256=eff_sha, expected_channel=eff_ch,
        )
    except Exception as exc:  # noqa: BLE001 — any preparation failure rolls back or holds safely
        conf = _fail_activation(
            home, journal,
            failure_action="rolled_back_faulty",
            default_code="feed_untrusted" if isinstance(exc, ValueError) else "post_activation_error",
            reason=f"post-activation setup failed: {exc}",
            policy_checked=bool(require_policy or policy_recheck is not None),
        )
        result["post_activation"] = conf
        return _apply_rollback_to_result(result, journal, conf["rollback"], f"{conf['action']}: {conf['reason']}")

    conf = confirm_post_activation(
        home,
        check_fn=check_fn,
        policy_recheck_fn=policy_fn,
        commit=not needs_refresh,
        require_policy=require_policy,
        expected_version=eff_ver,
        expected_artifact_sha256=eff_sha,
        expected_channel=eff_ch,
        require_artifact_digest=require_digest,
    )
    result["post_activation"] = conf
    if conf.get("ok") is not True:
        raw_back = conf.get("rollback")
        back: dict[str, Any] = raw_back if isinstance(raw_back, dict) else {}
        return _apply_rollback_to_result(
            result, journal, back, f"{conf.get('action', 'post_activation_failed')}: {conf.get('reason', 'post-activation confirmation failed')}",
        )
    if needs_refresh:
        try:
            steps_dict = cast("dict[str, Any]", result.setdefault("steps", {}))
            step = steps_dict.setdefault("engine_refresh", {})
            info = rollback.record_pending_schedule_refresh(
                home,
                journal,
                to_version=str(eff_ver or journal.get("to_version") or ""),
                vaults=target_vaults,
                channel=str(step.get("channel") or rollback.CHANNEL_VENV_WHEEL),
            )
            step["job_refresh"] = info
        except Exception as exc:  # noqa: BLE001 — failed handoff recording must recover or hold safely
            latest_journal, _ = _safe_read_journal(home)
            conf_err = _fail_activation(
                home, latest_journal or journal,
                failure_action="rolled_back_handoff_error",
                default_code="schedule_refresh_error",
                reason=f"recording pending schedule refresh failed: {type(exc).__name__}: {exc}",
                policy_checked=bool(conf.get("policy_checked")),
            )
            result["post_activation"] = conf_err
            return _apply_rollback_to_result(result, journal, conf_err["rollback"], f"{conf_err['action']}: {conf_err['reason']}")
    return result


def _confirmation_required(
    home: Path, *, require_policy: bool, policy_recheck: Any, post_activation_check: Any,
) -> bool:
    if require_policy or policy_recheck is not None or post_activation_check is not None:
        return True
    try:
        from . import release_policy

        return release_policy.policy_configured(home)
    except OSError:
        return True


def _hold_missing_journal(result: Any, *, journal: dict[str, Any] | None) -> dict[str, Any]:
    """Fail closed when mandatory confirmation cannot run due to an absent or non-full_update journal."""
    if journal is None and isinstance(result, dict) and result.get("ok") is False:
        return result
    if journal is not None:
        code = "invalid_journal_held"
        reason = "activation journal is missing full_update=true; mandatory confirmation could not run"
    else:
        code = "missing_journal_held"
        reason = "activation journal is missing after update; mandatory confirmation could not run"
    out = dict(result) if isinstance(result, dict) else {"steps": {}}
    if not isinstance(out.get("steps"), dict):
        out["steps"] = {}
    out["post_activation"] = {
        "ok": False, "held": True, "action": "held_missing_journal",
        "reason_code": code, "reason": reason, "policy_checked": False,
    }
    out["ok"] = False
    out["held"] = True
    out["reason_code"] = code
    out["notes"] = f"held_missing_journal: {reason}"
    return out


def run(
    home,
    flow,
    *,
    post_activation_check=None,
    policy_recheck=None,
    require_policy=False,
    expected_version=None,
    expected_artifact=None,
    expected_channel=None,
):
    """Called under the update lock. Only the complete flow owns the snapshot."""
    token = rollback.full_update.set(True)
    try:
        try:
            result = flow()
        except Exception as exc:  # noqa: BLE001 — Roll back even unexpected failures before returning.
            result = {"ok": False, "notes": f"Update stopped: {exc}", "steps": {}}
        journal, j_err = _safe_read_journal(home)
        if j_err is not None:
            return {"ok": False, "held": True, "reason_code": "corrupt_journal_held", "notes": j_err, "steps": {}}
        if journal is not None and journal.get("full_update") is True:
            return _complete(
                home, journal, result,
                post_activation_check=post_activation_check,
                policy_recheck=policy_recheck,
                require_policy=require_policy,
                expected_version=expected_version,
                expected_artifact=expected_artifact,
                expected_channel=expected_channel,
            )
        if (
            journal is not None
            or _confirmation_required(
                home, require_policy=require_policy,
                policy_recheck=policy_recheck, post_activation_check=post_activation_check,
            )
            or (isinstance(result, dict) and bool(result.get("ok")))
        ):
            return _hold_missing_journal(result, journal=journal)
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


def _run_policy_step(
    policy_recheck_fn: Callable[[dict[str, Any]], dict[str, Any]] | None,
    journal: dict[str, Any],
    *,
    require_policy: bool,
    expected_version: str | None,
    expected_sha256: str | None,
    expected_channel: str | None,
    require_artifact_digest: bool,
) -> tuple[bool, str, str, str]:
    if policy_recheck_fn is None:
        if require_policy:
            return False, "rolled_back_withdrawn", "policy_missing", "release policy check is required before confirmation"
        return True, "", "", ""
    try:
        policy = policy_recheck_fn(journal)
    except Exception as exc:  # noqa: BLE001 — policy callback error must trigger rollback or safe hold
        return False, "rolled_back_policy_error", "policy_recheck_error", f"policy recheck raised {type(exc).__name__}: {exc}"
    ok, code, reason = _verify_policy_verdict(
        policy,
        expected_version=expected_version,
        expected_sha256=expected_sha256,
        expected_channel=expected_channel,
        require_artifact_digest=require_artifact_digest,
    )
    return (True, "", "", "") if ok else (False, "rolled_back_withdrawn", code, reason)


def _run_health_step(
    check_fn: Callable[[dict[str, Any]], dict[str, Any]], journal: dict[str, Any],
) -> tuple[bool, str, str, Any]:
    try:
        check = check_fn(journal)
    except Exception as exc:  # noqa: BLE001 — health callback error must trigger rollback or safe hold
        return False, "post_activation_error", f"post-activation check raised {type(exc).__name__}: {exc}", None
    if isinstance(check, dict) and check.get("ok") is True:
        return True, "ok", "", check
    reason = str((check if isinstance(check, dict) else {}).get("reason") or "post-activation check failed")
    return False, "post_activation_failed", reason, check


def _commit_verified_activation(
    home: Path,
    journal: dict[str, Any],
    *,
    policy_checked: bool,
    check: Any,
    eff_sha: str | None,
    eff_ch: str | None,
) -> dict[str, Any]:
    verified_journal = {
        **journal,
        "phase": "verified",
        **({"to_artifact_sha256": eff_sha} if eff_sha else {}),
        **({"to_channel": eff_ch} if eff_ch else {}),
    }
    try:
        write_json_atomic(rollback._journal(home), verified_journal)
    except Exception as exc:  # noqa: BLE001 — phase not yet verified; safe to roll back
        return _fail_activation(
            home, journal, failure_action="rolled_back_faulty", default_code="commit_error_held",
            reason=f"failed to persist verified activation phase: {type(exc).__name__}: {exc}",
            policy_checked=policy_checked, check=check,
        )
    try:
        workspace_switch.finish(home, commit=True)
        rollback.discard(home)
    except Exception as exc:  # noqa: BLE001 — verified phase recorded; hold so next run completes commit
        return {
            "ok": False, "held": True, "action": "held_commit_error", "reason_code": "commit_error_held",
            "reason": f"verified activation commit did not finish: {type(exc).__name__}: {exc}",
            "policy_checked": policy_checked, "check": check,
        }
    return {"ok": True, "action": "confirmed", "version": journal.get("to_version"), "policy_checked": policy_checked, "check": check}


def confirm_post_activation(
    home: Path,
    *,
    check_fn: Callable[[dict[str, Any]], dict[str, Any]],
    policy_recheck_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    commit: bool = True,
    require_policy: bool = False,
    expected_version: str | None = None,
    expected_artifact_sha256: str | None = None,
    expected_channel: str | None = None,
    require_artifact_digest: bool = False,
) -> dict[str, Any]:
    """Confirm an activated release while retaining its compatible program snapshot.

    Binds confirmation to the exact activated version, channel, and artifact
    SHA-256 digest when supplied or required. Any callback exception, missing
    field, non-boolean verdict, or mismatch funnels through ``_fail_activation``
    so the host restores only a previously verified compatible snapshot or
    returns an explicit safe hold (``held=True``) without reversing user writes
    or crossing an irreversible migration.
    """
    journal, j_err = _safe_read_journal(home)
    if j_err is not None:
        return {"ok": False, "held": True, "action": "held_journal_unreadable", "reason_code": "corrupt_journal_held", "reason": j_err, "policy_checked": False}
    if not journal:
        return {
            "ok": False,
            "held": bool(require_policy),
            "action": "no_journal",
            **({"reason_code": "missing_journal_held"} if require_policy else {}),
            "reason": "no retained activation snapshot",
            "policy_checked": False,
        }
    policy_checked = policy_recheck_fn is not None or require_policy
    try:
        eff_ver, eff_sha, eff_ch = _extract_expected_identity(
            journal,
            expected_version=expected_version,
            expected_artifact_sha256=expected_artifact_sha256,
            expected_channel=expected_channel,
        )
    except Exception as exc:  # noqa: BLE001
        return _fail_activation(
            home, journal, failure_action="rolled_back_withdrawn", default_code="feed_untrusted",
            reason=f"invalid expected release identity: {exc}", policy_checked=policy_checked,
        )
    pol_ok, pol_action, pol_code, pol_reason = _run_policy_step(
        policy_recheck_fn, journal,
        require_policy=require_policy,
        expected_version=eff_ver,
        expected_sha256=eff_sha,
        expected_channel=eff_ch,
        require_artifact_digest=require_artifact_digest,
    )
    if not pol_ok:
        return _fail_activation(
            home, journal, failure_action=pol_action, default_code=pol_code,
            reason=pol_reason, reason_code=pol_code, policy_checked=True,
        )
    chk_ok, chk_code, chk_reason, check = _run_health_step(check_fn, journal)
    if not chk_ok:
        return _fail_activation(
            home, journal, failure_action="rolled_back_faulty", default_code=chk_code,
            reason=chk_reason, reason_code=chk_code, policy_checked=policy_checked, check=check,
        )
    if commit:
        return _commit_verified_activation(home, journal, policy_checked=policy_checked, check=check, eff_sha=eff_sha, eff_ch=eff_ch)
    return {
        "ok": True,
        "action": "confirmed_pending_schedule_refresh",
        "version": journal.get("to_version"),
        "snapshot_retained": True,
        "policy_checked": policy_checked,
        "check": check,
    }
