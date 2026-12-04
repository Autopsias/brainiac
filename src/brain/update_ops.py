"""Apply the scheduled engine auto-update policy."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .security import attestation
from . import config
from . import update as brain_update
from .lock import WriterLockBusy, vault_writer_lock, writer_lock
from ._support.core_protocols import CoreBound

#: The host-global update lock (FIX-04, HARDENED:adv-2026-08-20). Update is
#: ONE engine install shared by every vault on this host, so two vaults'
#: hourly maintain runs deciding "available" at the same moment must not both
#: invoke ``run_update()`` — the per-vault ``vault_writer_lock`` below only
#: ever excludes THIS vault's own index writer, never another vault's
#: maintain run. Held only around the retry-decide-and-apply section, never
#: around the whole ``_maybe_auto_update`` call.
UPDATE_LOCK_FILENAME = "update.lock"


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


def _clear_moot_failure(
    brainiac_home: Path, previous: dict[str, Any] | None, installed: Any
) -> dict[str, Any] | None:
    """Remove a failed-version banner once the machine has reached that version."""
    if not (
        previous
        and previous.get("status") == "failed"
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
        return {"auto_update": "applied", "latest": latest}
    attempts = previous_attempts + 1
    brain_update.write_update_state(
        brainiac_home,
        status="failed",
        installed=installed,
        latest=latest,
        source=source,
        at=today.isoformat(),
        detail=(report.get("notes") or "update pipeline reported not-ok")[:200],
        attempts=attempts,
        attempted_on=today.isoformat(),
        escalated=attempts >= brain_update.UPDATE_RETRY_ESCALATE_AFTER,
    )
    return {
        "auto_update": "failed",
        "latest": latest,
        "notes": report.get("notes"),
        "attempts": attempts,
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

    HELD, never FAILED: `failed` means an install was attempted and broke, and
    the retry ladder keys on it. Nothing was attempted here. The owner clears
    it by running `brain update` himself, which does NOT gate — his direction
    is the authority; the risk here is unattended execution, not the upgrade.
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
    return {
        "auto_update": "held",
        "reason": (f"not installed unattended: {verdict['reason']}. "
                   "Run `brain update` yourself to apply it end to end."),
        "installed": installed,
        "latest": latest,
        "notify_key": ATTESTATION_HELD_KEY,
    }


#: A-03. Nothing automated can clear this — installing anyway is exactly what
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
        """
        gated = _auto_update_gate()
        if gated is not None:
            return gated
        brainiac_home = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
        info = brain_update.detect_and_check_update(brainiac_home)
        installed = info.get("installed")
        latest = info.get("latest")
        previous = _clear_moot_failure(
            brainiac_home, brain_update.read_update_state(brainiac_home), installed
        )
        if not info.get("available"):
            _clear_stale_available(brainiac_home, previous)
            return {
                "auto_update": "none",
                "installed": installed,
                "latest": latest,
            }
        previous_attempts = 0
        if (
            previous
            and previous.get("status") == "failed"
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
                    attempts=previous_attempts, escalated=True,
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
        # Host-global: two vaults' hourly maintain runs must not both apply an
        # update at once. Busy defers exactly like a busy per-vault writer.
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
