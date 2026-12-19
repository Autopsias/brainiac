"""Apply the scheduled engine auto-update policy."""

from __future__ import annotations

import hmac
import os
import re
import threading
from pathlib import Path
from typing import Any

from .security import attestation
from . import config
from . import update as brain_update
from .lock import WriterLockBusy, vault_writer_lock, writer_lock
from .update.host_lock import UPDATE_LOCK_FILENAME
from .update import rollback as engine_rollback
from ._support.core_protocols import CoreBound

def _auto_update_gate() -> dict[str, Any] | None:
    """Return a disabled result unless scheduled auto-update is explicitly armed."""
    if os.environ.get("BRAIN_NO_AUTO_UPDATE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return {"auto_update": "disabled", "reason": "BRAIN_NO_AUTO_UPDATE set"}
    if os.environ.get("BRAIN_AUTO_UPDATE") != "1":
        return {
            "auto_update": "disabled",
            "reason": "BRAIN_AUTO_UPDATE!=1 (scheduled-task only)",
        }
    if config.is_managed():
        return {"auto_update": "skipped", "reason": "managed endpoint"}
    return None


def _recover_interrupted(brainiac_home: Path) -> dict[str, Any] | None:
    """CARE-08: an update that a crash or a kill cut short left a journal; put
    the engine right before anything else, whether or not updates are on.
    Busy lock: the update that wrote the journal is still running. A managed
    machine's engine belongs to its administrator: report the journal, never
    restore."""
    has_engine = engine_rollback.journal_present(brainiac_home)
    if not has_engine and not (brainiac_home / "workspace-switch.json").exists():
        return None  # a damaged journal still counts: recovery reports it and keeps the copy
    if config.is_managed():
        return {"interrupted": True, "recovered": False, "action": "left for the administrator",
                "detail": f"an engine update was cut short; its kept copy is in "
                          f"{engine_rollback.rollback_dir(brainiac_home)}"}
    try:
        with writer_lock(brainiac_home / UPDATE_LOCK_FILENAME,
                         verb="update-recover", timeout=0.1):
            if not has_engine:
                from .update.workspace_switch import finish
                finish(brainiac_home, commit=False)
                return None
            return engine_rollback.recover_interrupted(
                brainiac_home, brain_update._default_runner)
    except WriterLockBusy:
        return None


def _clear_moot_failure(
    brainiac_home: Path, previous: dict[str, Any] | None, installed: Any
) -> dict[str, Any] | None:
    """Remove a failed-version banner once the machine has reached that version."""
    if not (
        previous
        and previous.get("status") in ("failed", "held", "repairing")
        and brain_update.failure_is_moot(previous, installed)
    ):
        return previous
    try:
        brain_update.update_state_path(brainiac_home).unlink()
    except FileNotFoundError:
        pass
    return None


def _clear_stale_available(
    brainiac_home: Path, previous: dict[str, Any] | None
) -> None:
    """Remove an availability banner once no newer version remains available."""
    if not previous or previous.get("status") != "available":
        return
    try:
        brain_update.update_state_path(brainiac_home).unlink()
    except FileNotFoundError:
        pass


def _defer_for_writer(
    core: Any,
    *,
    brainiac_home: Path,
    installed: Any,
    latest: Any,
    source: Any,
    today: Any,
) -> dict[str, Any] | None:
    """Defer an update cleanly while another host writer owns the index lock."""
    try:
        with vault_writer_lock(core.vault, verb="update-probe", timeout=0.1):
            pass
    except WriterLockBusy as exc:
        brain_update.write_update_state(
            brainiac_home,
            status="available",
            installed=installed,
            latest=latest,
            source=source,
            at=today.isoformat(),
            detail=f"deferred — writer busy (pid={exc.holder.get('pid')})",
        )
        return {
            "auto_update": "deferred",
            "reason": "writer busy",
            "latest": latest,
        }
    return None


def _record_update_report(
    brainiac_home: Path,
    *,
    report: dict[str, Any],
    installed: Any,
    latest: Any,
    source: Any,
    today: Any,
    previous_attempts: int = 0,
) -> dict[str, Any]:
    """Persist the verified update outcome for the session-start banner.

    FIX-04: a success zeroes the retry counter (a later version failing has
    nothing to do with THIS one's history); a failure carries
    ``previous_attempts + 1`` forward so ``retry_decision`` can count to
    ``UPDATE_RETRY_ESCALATE_AFTER`` across runs."""
    # CARE-08: show a switch back and a pending job refresh in the nightly report.
    refresh = (report.get("steps") or {}).get("engine_refresh") or {}
    care = {k: refresh[k] for k in ("rollback", "job_refresh", "recovered") if refresh.get(k)}
    if report.get("ok"):
        brain_update.write_update_state(
            brainiac_home,
            status="applied",
            installed=installed,
            latest=latest,
            source=source,
            at=today.isoformat(),
            detail="auto-applied by brain-nightly",
            attempts=0,
        )
        return {"auto_update": "applied", "latest": latest, **care}
    attempts = previous_attempts + 1
    repairing = bool(report.get("components")) and attempts < brain_update.UPDATE_RETRY_ESCALATE_AFTER
    brain_update.write_update_state(
        brainiac_home,
        status="repairing" if repairing else "failed",
        installed=installed,
        latest=latest,
        source=source,
        at=today.isoformat(),
        detail=(report.get("notes") or "update pipeline reported not-ok")[:200],
        attempts=attempts,
        attempted_on=today.isoformat(),
        escalated=attempts >= brain_update.UPDATE_RETRY_ESCALATE_AFTER,
        components=report.get("components"),
    )
    return {
        "auto_update": "deferred" if repairing else "failed",
        "latest": latest,
        "notes": report.get("notes"),
        "attempts": attempts,
        **care,
    }


def _source_channel(source: Any) -> str | None:
    if source == "pilot-feed":
        return "pilot"
    if source == "pypi":
        return "stable"
    return None


def _hold_ineligible(
    brainiac_home: Path,
    *,
    installed: Any,
    latest: Any,
    source: Any,
    today: Any,
    attempts: int,
    policy_box: dict[str, Any] | None = None,
    write_state: bool = True,
    channel: str | None = None,
    expected_sha256: str | None = None,
) -> dict[str, Any] | None:
    """Release eligibility gate (RELEASE-11), separate from publisher attestation.

    Requires fresh signed TUF 1.0 release eligibility for every unattended
    auto-update (stable and private pilot alike). Fails closed on missing,
    stale, replayed, clock-skewed, invalid, withdrawn, or pilot-failed policy
    without consuming an install attempt and while keeping verified offline
    repairs available.
    """
    from .update import release_policy

    eff_channel = channel if channel is not None else _source_channel(source)
    kw: dict[str, Any] = {"requested_version": str(latest)}
    if eff_channel is not None:
        kw["channel"] = eff_channel
    if expected_sha256 is not None:
        kw["expected_sha256"] = expected_sha256
    verdict = release_policy.evaluate_release_eligibility(brainiac_home, **kw)
    if verdict.get("eligible") is True:
        if policy_box is not None:
            policy_box["verdict"] = verdict
        return None
    detail = str(verdict.get("detail") or "release not eligible")
    if write_state:
        brain_update.write_update_state(
            brainiac_home,
            status="held",
            installed=installed,
            latest=latest,
            source=source,
            at=today.isoformat(),
            detail=detail,
            attempts=attempts,
        )
    return {
        "auto_update": "held",
        "installed": installed,
        "latest": latest,
        "reason_code": verdict.get("reason_code") or "policy_missing",
        "detail": detail,
        "reason": f"release policy held {latest}: {detail}",
        "offline_repair_allowed": True,
    }


def _check_policy_or_repair(
    brainiac_home: Path,
    *,
    installed: Any,
    latest: Any,
    source: Any,
    today: Any,
    previous: dict[str, Any] | None,
    previous_attempts: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Enforce release eligibility; if held, run offline repairs BEFORE updating state."""
    policy_box: dict[str, Any] = {}
    policy_held = _hold_ineligible(
        brainiac_home,
        installed=installed,
        latest=latest,
        source=source,
        today=today,
        attempts=previous_attempts,
        policy_box=policy_box,
        write_state=False,
    )
    if policy_held is None:
        return None, policy_box
    from .update.recovery import resume
    repair = resume(brainiac_home, installed, previous, today, _record_update_report)
    after_state = brain_update.read_update_state(brainiac_home)
    pending_repair_kept = bool(
        after_state
        and after_state.get("components")
        and after_state.get("latest") == installed
    )
    if not pending_repair_kept:
        brain_update.write_update_state(
            brainiac_home,
            status="held",
            installed=installed,
            latest=latest,
            source=source,
            at=today.isoformat(),
            detail=str(policy_held.get("detail") or policy_held["reason"]),
            attempts=previous_attempts,
        )
    if repair is not None:
        return {**policy_held, "offline_repair": repair}, policy_box
    return policy_held, policy_box


def _hold_unattested(
    brainiac_home: Path, *, installed: Any, latest: Any, source: Any,
    today: Any, attempts: int, artifact_box: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The A-03 publisher-attestation gate: ``None`` to proceed, a HELD result to stop.

    Owner decision, 2026-08-25. Publisher attestation proves *where* bytes came
    from and is distinct from release eligibility (``_hold_ineligible``).
    For public PyPI releases, verifies PEP 740 Trusted Publisher provenance via
    ``attestation.verify_publisher``. For locally enrolled private pilot feeds,
    verifies TUF target origin binding and acquires the SHA-256-verified pilot
    wheel without contacting public PyPI.

    A hold consumes no install attempt. Each eligible run checks again.
    """
    artifact_box = {} if artifact_box is None else artifact_box
    policy_verdict = artifact_box.get("policy_verdict")
    if source == "pilot-feed":
        if not isinstance(policy_verdict, dict):
            verdict = {"ok": False, "reason": "private pilot artifact lacks verified TUF policy verdict", "publisher": None}
        else:
            from .update import release_policy
            verdict = attestation.verify_pilot_artifact_origin(policy_verdict)
            if verdict["ok"]:
                try:
                    artifact_box["artifact"] = release_policy.acquire_policy_wheel(
                        brainiac_home, policy_verdict,
                    )
                    return None
                except release_policy.TufVerificationError as exc:
                    verdict = {"ok": False, "reason": str(exc), "publisher": None}
    else:
        verdict = attestation.verify_publisher(str(latest))
    if verdict["ok"]:
        raw_arts = verdict.get("artifacts")
        picked = attestation.pick_pin_artifact(raw_arts if isinstance(raw_arts, list) else None)
        if isinstance(policy_verdict, dict) and (
            isinstance(policy_verdict.get("artifact"), dict) or policy_verdict.get("tuf_verified") is True
        ):
            pol_art = policy_verdict.get("artifact")
            expected_sha = pol_art.get("sha256") if isinstance(pol_art, dict) else None
            picked_sha = picked.get("sha256") if isinstance(picked, dict) else None
            if not isinstance(expected_sha, str) or not isinstance(picked_sha, str) or not hmac.compare_digest(picked_sha, expected_sha):
                verdict = {
                    "ok": False,
                    "reason": "attested wheel digest disagrees with signed release policy",
                    "publisher": verdict.get("publisher"),
                }
            else:
                artifact_box["artifact"] = picked
                return None
        else:
            # Stash the attested file for the install (F36/F37): the caller reads it.
            artifact_box["artifact"] = picked
            return None
    brain_update.write_update_state(
        brainiac_home, status="held", installed=installed, latest=latest,
        source=source, at=today.isoformat(), detail=str(verdict.get("reason") or ""),
        attempts=attempts,
    )
    if verdict.get("metadata_pending"):
        return {"auto_update": "held", "installed": installed, "latest": latest,
                "reason": "PyPI does not list this release yet. Brainiac will check again on the next run."}
    return {
        "auto_update": "held",
        "reason": (f"not installed unattended: {verdict['reason']}. "
                   "Run `brain update` yourself to apply it end to end."),
        "installed": installed,
        "latest": latest,
        "notify_key": ATTESTATION_HELD_KEY,
    }


#: A-03. A failed publisher check cannot be bypassed automatically. Installing anyway is what
#: is being refused — so it banners for the owner, who answers it by running
#: `brain update` himself. Read by `remediation`'s registry and by the
#: enumeration test; never retyped as a literal.
ATTESTATION_HELD_KEY = "update:attestation-held"


def _lookup_outcome(info: dict[str, Any]) -> str:
    explicit = info.get("lookup_outcome")
    if isinstance(explicit, str) and explicit:
        return explicit
    if info.get("available"):
        return "update_available"
    if info.get("installed") and info.get("latest"):
        return "current"
    return "lookup_failed"


def _no_update_result(
    brainiac_home: Path,
    *,
    info: dict[str, Any],
    outcome: str,
    previous: dict[str, Any] | None,
) -> dict[str, Any]:
    installed = info.get("installed")
    latest = info.get("latest")
    last_trusted_at = info.get("last_trusted_at")
    if last_trusted_at is None:
        lookup_rec = brain_update.read_lookup_state(brainiac_home)
        if lookup_rec and not lookup_rec.get("corrupt"):
            last_trusted_at = lookup_rec.get("last_trusted_at")
    if outcome == "lookup_failed":
        out: dict[str, Any] = {
            "auto_update": "lookup_failed",
            "installed": installed,
            "latest": None,
            "lookup_outcome": "lookup_failed",
            "reason_code": info.get("reason_code") or "lookup_network_error",
            "reason": info.get("lookup_detail") or "update lookup failed",
            "last_trusted_at": last_trusted_at,
        }
        if info.get("incident"):
            out["incident"] = info["incident"]
        return out
    _clear_stale_available(brainiac_home, previous)
    return {
        "auto_update": "none",
        "installed": installed,
        "latest": latest,
        "lookup_outcome": "current",
        "reason_code": info.get("reason_code") or "ok_current",
        "last_trusted_at": last_trusted_at,
    }


def _probe_live_installed(brain_bin: Any) -> str | None:
    if not brain_bin or not Path(brain_bin).exists():
        return None
    try:
        out = brain_update._default_runner([str(brain_bin), "--version"])
        if getattr(out, "returncode", 0) != 0:
            return None
        txt = (out.stdout or out.stderr or "").strip()
        m = re.search(r"(\d+\.\d+\.\d+\S*)", txt)
        return m.group(1) if m else (txt or None)
    except Exception:  # noqa: BLE001 - best-effort live version re-check under lock
        return None


def _already_handled_under_lock(
    brainiac_home: Path,
    *,
    previous: dict[str, Any] | None,
    installed: Any,
    latest: Any,
    brain_bin: Any,
    today: Any,
) -> dict[str, Any] | None:
    """Re-verify state under the host update lock so concurrent vaults never install twice."""
    if engine_rollback.journal_present(brainiac_home):
        return {
            "auto_update": "deferred",
            "reason": "an earlier switch journal appeared before install",
            "latest": latest,
        }
    current_state = brain_update.read_update_state(brainiac_home)
    if current_state != previous:
        if (
            current_state
            and current_state.get("status") == "applied"
            and brain_update.failure_is_moot({"latest": latest}, current_state.get("latest"))
        ):
            return {
                "auto_update": "none",
                "installed": current_state.get("latest"),
                "latest": latest,
                "reason": "already applied by another vault",
            }
        return {
            "auto_update": "deferred",
            "reason": "update state changed concurrently",
            "latest": latest,
        }
    if (
        current_state
        and current_state.get("status") == "applied"
        and current_state.get("installed") == installed
        and current_state.get("at") == today.isoformat()
        and brain_update.failure_is_moot({"latest": latest}, current_state.get("latest"))
    ):
        return {
            "auto_update": "none",
            "installed": current_state.get("latest"),
            "latest": latest,
            "reason": "already applied by another vault",
        }
    live_installed = _probe_live_installed(brain_bin)
    if live_installed and brain_update.failure_is_moot({"latest": latest}, live_installed):
        return {
            "auto_update": "none",
            "installed": live_installed,
            "latest": latest,
            "reason": "already installed by another vault",
        }
    return None


_UPDATE_THREAD_LOCK = threading.Lock()


def _recheck_mismatch_reason(
    verdict: dict[str, Any],
    *,
    pinned_art: Any,
    expected_version: str,
    expected_channel: str | None,
) -> str | None:
    if str(verdict.get("version") or "").strip() != expected_version:
        return "rechecked policy version changed between verification and switch"
    if expected_channel is not None and verdict.get("channel") != expected_channel:
        return "rechecked policy channel changed between verification and switch"
    recheck_art = verdict.get("artifact")
    recheck_sha = recheck_art.get("sha256") if isinstance(recheck_art, dict) else None
    pinned_sha = pinned_art.get("sha256") if isinstance(pinned_art, dict) else None
    if verdict.get("tuf_verified") is True or recheck_sha is not None or pinned_sha is not None:
        if not isinstance(recheck_sha, str) or not isinstance(pinned_sha, str) or not hmac.compare_digest(pinned_sha, recheck_sha):
            return "pinned wheel digest changed between verification and switch"
    return None


def _apply_update_locked(
    brainiac_home: Path,
    *,
    previous: dict[str, Any] | None,
    installed: Any,
    latest: Any,
    info: dict[str, Any],
    attested: dict[str, Any],
    today: Any,
    previous_attempts: int,
) -> dict[str, Any]:
    """Serialize host installs across threads and processes; re-check state under lock."""
    if not _UPDATE_THREAD_LOCK.acquire(timeout=0.1):
        return {
            "auto_update": "deferred",
            "reason": "another host update in progress (same process)",
            "latest": latest,
        }
    try:
        with writer_lock(brainiac_home / UPDATE_LOCK_FILENAME, verb="update-retry", timeout=0.1):
            handled = _already_handled_under_lock(
                brainiac_home,
                previous=previous,
                installed=installed,
                latest=latest,
                brain_bin=info.get("brain_bin"),
                today=today,
            )
            if handled is not None:
                return handled
            # RELEASE-11: recheck fresh signed eligibility (bound to exact version,
            # channel, and artifact digest) under the host update lock before switching.
            pinned_art = attested.get("artifact")
            pinned_sha = pinned_art.get("sha256") if isinstance(pinned_art, dict) else None
            initial_channel = (attested.get("policy_verdict") or {}).get("channel") or _source_channel(info.get("source"))
            recheck_box: dict[str, Any] = {}
            recheck_held = _hold_ineligible(
                brainiac_home,
                installed=installed,
                latest=latest,
                source=info.get("source"),
                today=today,
                attempts=previous_attempts,
                policy_box=recheck_box,
                channel=initial_channel if isinstance(initial_channel, str) else None,
                expected_sha256=pinned_sha if isinstance(pinned_sha, str) else None,
            )
            if recheck_held is not None:
                return recheck_held
            raw_verdict = recheck_box.get("verdict")
            recheck_verdict: dict[str, Any] = raw_verdict if isinstance(raw_verdict, dict) else {}
            mismatch = _recheck_mismatch_reason(
                recheck_verdict,
                pinned_art=pinned_art,
                expected_version=str(latest),
                expected_channel=initial_channel if isinstance(initial_channel, str) else None,
            )
            if mismatch is not None:
                brain_update.write_update_state(
                    brainiac_home, status="held", installed=installed, latest=latest,
                    source=info.get("source"), at=today.isoformat(), detail=mismatch,
                    attempts=previous_attempts,
                )
                return {
                    "auto_update": "held",
                    "installed": installed,
                    "latest": latest,
                    "reason_code": "feed_untrusted",
                    "reason": mismatch,
                    "offline_repair_allowed": True,
                }
            eff_channel = recheck_verdict.get("channel") or initial_channel
            report = brain_update.run_update(
                brainiac_home=brainiac_home,
                pin_version=str(latest),
                pin_artifact=pinned_art,
                require_policy=True,
                expected_channel=eff_channel if isinstance(eff_channel, str) else None,
            )
            return _record_update_report(
                brainiac_home,
                report=report,
                installed=installed,
                latest=latest,
                source=info.get("source"),
                today=today,
                previous_attempts=previous_attempts,
            )
    except WriterLockBusy as exc:
        return {
            "auto_update": "deferred",
            "reason": f"another host update in progress (pid={exc.holder.get('pid')})",
            "latest": latest,
        }
    finally:
        _UPDATE_THREAD_LOCK.release()


class UpdateOpsService(CoreBound):
    """Provide BrainCore's scheduled auto-update operation."""

    def _maybe_auto_update(self, today: Any) -> dict[str, Any]:
        """Apply a newer version once per release under the nightly opt-in.

        Owner decision 2026-07-25: the scheduler must explicitly arm this path;
        managed endpoints and interactive maintenance remain non-mutating.
        Automatic recovery of an interrupted update journal runs only when
        ``BRAIN_AUTO_UPDATE=1`` (unmanaged); interactive ``maintain`` reports a
        pending journal without modifying the engine (Claude F6).
        """
        brainiac_home = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
        auto_armed = _auto_update_gate() is None
        if auto_armed:
            recovered = _recover_interrupted(brainiac_home)
        elif engine_rollback.journal_present(brainiac_home):
            unreadable = engine_rollback.read_journal(brainiac_home) is None
            detail = (
                "the switch journal cannot be read; run `brain update` to inspect or recover"
                if unreadable
                else "an engine update was cut short; run `brain update` to finish recovery"
            )
            recovered = {
                "interrupted": True,
                "recovered": False,
                "action": "left for the administrator" if config.is_managed() else "pending manual recovery",
                "detail": detail,
            }
        else:
            recovered = None
        result = self._auto_update_after_recovery(today, brainiac_home, recovered)
        if engine_rollback.job_refresh_pending(brainiac_home) and not result.get("job_refresh"):
            # Every run reports it until done: a re-exec after an upgrade drops
            # the run that recorded it, and one missed notice must not be the last.
            result = {**result, "job_refresh": {"status": "pending", "reason": (
                "recorded by an earlier update; the next attended `brain update` refreshes it")}}
        # CARE-08: every outcome carries the repair, so the nightly report shows it.
        return {**result, "recovered": recovered} if recovered else result

    def _auto_update_after_recovery(
        self, today: Any, brainiac_home: Path, recovered: dict[str, Any] | None,
    ) -> dict[str, Any]:
        gated = _auto_update_gate()
        if gated is not None:
            return gated
        info = brain_update.detect_and_check_update(brainiac_home)
        installed = info.get("installed")
        latest = info.get("latest")
        previous = _clear_moot_failure(
            brainiac_home, brain_update.read_update_state(brainiac_home), installed
        )
        if recovered and not recovered.get("recovered"):
            # Nothing was installed, so no failed try is counted: the kept copy
            # waits for the next run, and FIX-04 must not escalate meanwhile.
            return {"auto_update": "skipped", "reason": (
                f"an earlier switch is not finished ({recovered.get('action')}); "
                "nothing installed"), "latest": latest}
        if info.get("available") and recovered and recovered.get("action") != (
                "kept the engine on disk"):
            # An install was killed and switched back: that is a failed attempt,
            # so FIX-04 bounds the retries instead of installing again at once.
            same = previous and previous.get("latest") == latest
            return _record_update_report(
                brainiac_home, report={"ok": False, "notes": (
                    f"an earlier install was cut short: {recovered.get('action')}")},
                installed=installed, latest=latest, source=info.get("source"), today=today,
                previous_attempts=int(previous.get("attempts", 0) or 0) if same else 0)
        outcome = _lookup_outcome(info)
        if not info.get("available"):
            from .update.recovery import resume
            repair = resume(brainiac_home, installed, previous, today, _record_update_report)
            if repair is not None:
                return {
                    **repair,
                    "lookup_outcome": outcome,
                    **({"last_trusted_at": info["last_trusted_at"]} if info.get("last_trusted_at") else {}),
                }
            return _no_update_result(
                brainiac_home, info=info, outcome=outcome, previous=previous,
            )
        previous_attempts = 0
        if (
            previous
            and previous.get("status") in ("failed", "repairing")
            and previous.get("latest") == latest
        ):
            # FIX-04: a failed update retries itself, bounded, instead of
            # nagging forever unattempted. See `brain_update.retry_decision`.
            previous_attempts = int(previous.get("attempts", 0) or 0)
            decision = brain_update.retry_decision(previous, today)
            if decision == "escalate":
                brain_update.write_update_state(
                    brainiac_home, status="failed", installed=installed,
                    latest=latest, source=info.get("source"),
                    at=today.isoformat(), detail=str(previous.get("detail") or ""),
                    attempts=previous_attempts, escalated=True, components=previous.get("components"),
                )
                return {
                    "auto_update": "escalated",
                    "reason": (f"retried {previous_attempts} time(s) and still "
                              "failing — escalated, no more automatic retries "
                              "for this version"),
                    "latest": latest,
                    "attempts": previous_attempts,
                }
            if decision == "wait":
                return {
                    "auto_update": "skipped",
                    "reason": "already retried today; waiting for tomorrow",
                    "latest": latest,
                    "attempts": previous_attempts,
                }
        policy_held, policy_box = _check_policy_or_repair(
            brainiac_home,
            installed=installed,
            latest=latest,
            source=info.get("source"),
            today=today,
            previous=previous,
            previous_attempts=previous_attempts,
        )
        if policy_held is not None:
            return policy_held
        attested: dict[str, Any] = (
            {"policy_verdict": policy_box["verdict"]}
            if policy_box.get("verdict") is not None
            else {}
        )
        held = _hold_unattested(
            brainiac_home, installed=installed, latest=latest,
            source=info.get("source"), today=today, attempts=previous_attempts,
            artifact_box=attested,
        )
        if held is not None:
            return held
        deferred = _defer_for_writer(
            self._host,
            brainiac_home=brainiac_home,
            installed=installed,
            latest=latest,
            source=info.get("source"),
            today=today,
        )
        if deferred is not None:
            return deferred
        # Host-global (FIX-04): `run_update` takes this lock itself and waits;
        # the unattended path takes it first so that busy DEFERS instead, like a
        # busy per-vault writer.
        return _apply_update_locked(
            brainiac_home,
            previous=previous,
            installed=installed,
            latest=latest,
            info=info,
            attested=attested,
            today=today,
            previous_attempts=previous_attempts,
        )
