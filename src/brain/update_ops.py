"""Apply the scheduled engine auto-update policy."""

from __future__ import annotations

import os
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


def _hold_unattested(
    brainiac_home: Path, *, installed: Any, latest: Any, source: Any,
    today: Any, attempts: int, artifact_box: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The A-03 gate: ``None`` to proceed, a HELD result to stop.

    Owner decision, 2026-08-25. An UNATTENDED upgrade must come from our own
    CI. PyPI accepts a PEP 740 attestation only from a Trusted Publisher, so
    this asks the one question that catches an account takeover — did this
    version come out of the same publisher every other version did?

    A hold consumes no install attempt. Each eligible run checks again.
    A missing release listing can be temporary. Other verification failures
    still alert the owner.
    """
    artifact_box = {} if artifact_box is None else artifact_box
    verdict = attestation.verify_publisher(str(latest))
    if verdict["ok"]:
        # Stash the attested file for the install (F36/F37): the caller reads it.
        artifact_box["artifact"] = attestation.pick_pin_artifact(verdict.get("artifacts"))
        return None
    brain_update.write_update_state(
        brainiac_home, status="held", installed=installed, latest=latest,
        source=source, at=today.isoformat(), detail=verdict["reason"],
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
        if not info.get("available"):
            from .update.recovery import resume
            repair = resume(brainiac_home, installed, previous, today, _record_update_report)
            if repair is not None:
                return repair
            _clear_stale_available(brainiac_home, previous)
            return {
                "auto_update": "none",
                "installed": installed,
                "latest": latest,
            }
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
        attested: dict[str, Any] = {}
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
        try:
            with writer_lock(brainiac_home / UPDATE_LOCK_FILENAME,
                             verb="update-retry", timeout=0.1):
                report = brain_update.run_update(
                    brainiac_home=brainiac_home, pin_version=str(latest),
                    pin_artifact=attested.get("artifact"))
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
