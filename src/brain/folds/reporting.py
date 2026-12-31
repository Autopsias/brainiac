"""Finalize one maintenance run into durable operational reporting."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .context import MaintenanceRun
from ..exceptions import page as exceptions_page
from .. import maintenance
from ..remediation import questions as remediation_questions, routing as remediation_routing
from .._support.core_protocols import CoreBound


class ReportingFoldsService(CoreBound):
    """Provide health-history, update, and state-finalization folds."""

    def _publish_exceptions_to_workspaces(self) -> None:
        """MED-09: for every registered Cowork workspace this vault stages
        into, mirror ``exceptions.json``/``exceptions.html`` there too — the
        SAME registry lookup ``update_channels.restage_workspaces`` uses, so
        this never invents a second notion of "which workspace does this
        vault belong to". A vault with no registered workspace (or none of
        target ``cowork-vm``) is a no-op, not an error.

        ``$BRAINIAC_HOME`` resolved HERE, at call time, so an env pin (a test
        fixture's ``monkeypatch.setenv``, or a real per-session override) set
        after this module first loads still applies."""
        import os

        from ..security import exceptions_verify as _exc_verify
        from ..runtime.pathkey import real_key
        from ..setup.workspaces import list_entries

        registry_path = (Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
                         / "workspaces.json")
        vault = Path(self._host.vault)
        vault_key = real_key(str(vault))
        for entry in list_entries(registry_path=registry_path, target="cowork-vm"):
            if real_key(str(entry.get("vault_path") or "")) != vault_key:
                continue
            workspace_path = entry.get("workspace_path") or None
            _exc_verify.publish_summary(
                vault, Path(workspace_path) if workspace_path else None)

    def health_history_fold(self, run: MaintenanceRun) -> None:
        """Evaluate findings and append ONE OBS health record with post-evaluation alert counts."""
        health_record: dict[str, Any] | None = None
        trend_findings: list[dict[str, Any]] = []
        notifications: list[str] = []
        vault = Path(self._host.vault)
        if not run.dry_run:
            # CARE-08 (Codex M10): surface pending update recovery or job refresh
            # BEFORE metrics and notifications run so alerts reach the feed in the same run.
            try:
                import os as _os
                from ..update import rollback as _rb

                _bhome = Path(_os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
                if _rb.journal_present(_bhome):
                    run.blocked.append(maintenance.blocked_item(
                        "an engine update was cut short and is not finished",
                        "update pipeline",
                        "run `brain update` manually",
                    ))
                if _rb.job_refresh_pending(_bhome):
                    run.blocked.append(maintenance.blocked_item(
                        "the engine was updated but the scheduled job still runs the old "
                        "definition",
                        "update pipeline",
                        "run `brain update` manually",
                    ))
            except Exception:  # noqa: BLE001 — best-effort pre-notify check
                pass
        try:
            health_record = maintenance.collect_health_metrics(
                self._host,
                outcomes=run.outcomes(),
                results=run.results,
                run_id=maintenance.new_health_run_id(),
            )
        except Exception as exc:  # noqa: BLE001 — records a blocked item; trend and notification steps still run
            run.blocked.append(
                maintenance.blocked_item(
                    f"health-history/trend/notify fold failed: {exc}",
                    "metrics collection or file I/O",
                    "next maintain run",
                )
            )
        if not run.dry_run:
            trend_findings = self._host._read_health_trend(run, current_record=health_record)
            alert_eval: dict[str, Any] = {}
            notifications = self._host._fire_health_notifications(
                run, trend_findings, eval_out=alert_eval,
            )
            check_rec = self._record_post_eval_alerts(
                vault, run, alert_eval, ts=health_record.get("ts") if health_record else None,
            )
            if health_record is not None:
                if check_rec is not None:
                    health_record["alerts_raised"] = len(check_rec["pre_router_keys"])
                    health_record["alerts_shown"] = len(check_rec["shown_keys"])
                    health_record["alerts_hidden"] = len(check_rec["hidden_keys"])
                    health_record["critical_faults_raised"] = len(check_rec["critical_keys"])
                    health_record["critical_faults_missed"] = len(check_rec["missed_critical_keys"])
                try:
                    from ..maintenance import interview_detect as _iv_det  # noqa: PLC0415

                    hb = _iv_det.read_held_back_reviews(vault)
                    health_record["held_back_reviews"] = int(hb.get("total") or 0)
                except Exception:  # noqa: BLE001 — held-back review count is optional in the health record
                    pass
                try:
                    maintenance.append_health_record(vault, health_record)
                except Exception as exc:  # noqa: BLE001 — a history write failure is recorded as blocked, not raised
                    run.blocked.append(
                        maintenance.blocked_item(
                            f"health-history/trend/notify fold failed: {exc}",
                            "metrics collection or file I/O",
                            "next maintain run",
                        )
                    )
                    notifications.extend(
                        self._host._fire_health_notifications(run, trend_findings)
                    )
        run.results["health_history"] = health_record
        run.results["health_trend"] = trend_findings
        run.results["notifications"] = notifications

    def _record_post_eval_alerts(
        self, vault: Path, run: MaintenanceRun, alert_eval: dict[str, Any],
        *, ts: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist post-evaluation alert keys and channel visibility for local month tracking."""
        if not alert_eval:
            return None
        try:
            from ..maintenance import healthlog as _hlog  # noqa: PLC0415

            pre_keys = list(alert_eval.get("pre_router_keys") or [])
            routed_keys = list(alert_eval.get("routed_keys") or [])
            hidden_keys = list(alert_eval.get("hidden_keys") or [])
            feed_ok = bool(alert_eval.get("alerts_feed_ok", False))
            desktop_enabled = bool(alert_eval.get("desktop_enabled", False))
            shown: set[str] = set()
            if feed_ok:
                shown.update(routed_keys)
            if desktop_enabled:
                shown.update(alert_eval.get("desktop_keys") or [])
            return _hlog.record_alert_check(
                vault,
                day=run.date,
                ts=ts,
                pre_router_keys=pre_keys,
                shown_keys=sorted(shown),
                hidden_keys=hidden_keys,
                alerts_feed_ok=feed_ok,
                desktop_enabled=desktop_enabled,
            )
        except Exception:  # noqa: BLE001 — alert bookkeeping is best-effort; None means not recorded
            return None

    def _read_health_trend(
        self, run: MaintenanceRun, *, current_record: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Read best-effort health trends from dense and sparse histories."""
        try:
            history = maintenance.read_health_history(Path(self._host.vault))
            if current_record is not None:
                history = [*history, current_record]
            sparse_history = maintenance.read_sparse_history(Path(self._host.vault))
            return maintenance.health_trend(
                history, run.date, sparse_history=sparse_history
            )
        except Exception:  # noqa: BLE001 — trend is read-only and optional; an empty trend is safe
            return []

    def _fire_health_notifications(
        self, run: MaintenanceRun, trend_findings: list[dict[str, Any]],
        *, eval_out: dict[str, Any] | None = None,
    ) -> list[str]:
        """Fire best-effort alarms from the post-fold outcome snapshot.

        REG-03: every finding is ROUTED first. What a live, converging branch
        owns is suppressed to a ``hot.md`` line, owner-class findings become
        one inbox question each, log-class findings never banner — and only
        what is left reaches the marker/notification path unchanged. The
        router's state is read HOST-PRIVATE; ``run.state`` (the mount-visible
        maintain-state) is passed on only for the ES-01 branch-escalation
        findings it has always produced, never as suppression evidence."""
        try:
            router = remediation_routing.router_for(
                self._host, run.date,
                targets=remediation_routing.target_signatures(run.results),
                # EXC-01: what each owner-class finding is ABOUT. `subjects`
                # keys a singleton question on the population the detector
                # found (and names it in the question); `pairs` is what the
                # cross-tier batch stages one proposal from. Both come from
                # THIS run's `corpus_invariants` metrics — a run without them
                # converts nothing and the findings banner, unchanged.
                subjects=remediation_questions.subjects_from_results(
                    run.results, run.date.isoformat()),
                pairs=remediation_questions.pairs_from_results(run.results))
        except Exception:  # noqa: BLE001 — no router means everything banners
            router = None
        try:
            candidates = maintenance.pending_notifications(
                Path(self._host.vault),
                run.outcomes(),
                trend_findings,
                run.date,
                maintain_state=run.state,
                router=router,
                eval_out=eval_out,
            )
            sent = maintenance.fire_and_mark_notifications(
                Path(self._host.vault), candidates, run.date
            )
            if eval_out is not None:
                eval_out["desktop_keys"] = [k for k, _ in candidates]
            return sent
        except Exception:  # noqa: BLE001 — a notification failure must never fail the maintain run
            return []

    def finalize_maintenance_fold(self, run: MaintenanceRun) -> dict[str, Any]:
        """Persist the authoritative state then render the public run result."""
        if not run.dry_run:
            self._host.auto_update_fold(run)
            try:
                self._host._rotate_hot_md(run.date)
            except Exception:  # noqa: BLE001 — hot.md rotation is best-effort housekeeping
                pass
            self._host._save_maintain_state(run.state)
            try:
                self._host.health_report(today=run.date)
            except Exception:  # noqa: BLE001 — health report rendering must never fail the maintain run
                pass
            # EXC-02: the exceptions page reads the owner queue + the
            # findings feed `health_history_fold` (above) just settled, so
            # it regenerates AFTER both, same best-effort posture as the
            # health report right above it — a rendering bug here must
            # never fail the maintain run.
            try:
                run.results["exceptions_page"] = exceptions_page.generate(
                    self._host, today=run.date)
            except Exception:  # noqa: BLE001 — exceptions page rendering must never fail the maintain run
                pass
            else:
                # MED-09: mirror the summary/page just written into any
                # registered Cowork workspace's staging root, so a relocated
                # vault's VM leg can actually verify it (staging the pin
                # alone left `verify` reading the summary from the real,
                # off-mount vault). Same best-effort posture — a publish
                # failure must never fail the maintain run.
                try:
                    self._host._publish_exceptions_to_workspaces()
                except Exception:  # noqa: BLE001 — workspace publish must never fail the maintain run
                    pass
        try:
            from ..maintenance import interview_detect as _iv_det  # noqa: PLC0415

            run.results["held_back_reviews"] = _iv_det.read_held_back_reviews(
                self._host.vault,
            )
        except Exception:  # noqa: BLE001 — held-back review count is optional in the run result
            pass
        return {
            "ritual": "maintain",
            "dry_run": run.dry_run,
            "date": run.date.isoformat(),
            "weekday": run.date.strftime("%A"),
            "branches_due": run.branches,
            "results": run.results,
            "outcomes": run.outcomes(),
        }

    def auto_update_fold(self, run: MaintenanceRun) -> None:
        """Apply the scheduled engine update without failing maintenance."""
        try:
            result = self._host._maybe_auto_update(run.date)
            run.results["auto_update"] = result
            # CARE-08: two states only a person can finish; never only in the JSON.
            recovered = result.get("recovered") or {}
            if recovered and recovered.get("recovered") is False:
                finding = (
                    f"an engine update was cut short and is not finished: "
                    f"{recovered.get('action')} ({recovered.get('detail') or recovered.get('reason')})"
                )
                if not any("cut short and is not finished" in str(b.get("finding", "")) for b in run.blocked):
                    run.blocked.append(maintenance.blocked_item(
                        finding,
                        "update pipeline",
                        "tell your IT administrator" if recovered.get("action") == "left for the administrator"
                        else "run `brain update` manually"))
            if (result.get("job_refresh") or {}).get("status") in ("pending", "failed"):
                if not any("still runs the old definition" in str(b.get("finding", "")) for b in run.blocked):
                    run.blocked.append(maintenance.blocked_item(
                        "the engine was updated but the scheduled job still runs the old "
                        "definition", "update pipeline", "run `brain update` manually"))
            if result.get("auto_update") == "applied":
                run.auto_fixed.append(
                    maintenance.auto_fixed_item(
                        "auto-update",
                        "brain update",
                        f"auto-updated engine to {result.get('latest')}",
                    )
                )
                # FIX-04/registry: `update:applied` is LOG, not a banner —
                # "good news is not an alert". A dated hot.md line is the
                # whole record; `brain alerts`' `update_alerts()` no longer
                # surfaces this status at all (the dead banner it used to
                # repeat for up to 7 days is deleted, not just quieted here).
                self._host._append_hot_once(
                    f"maintain:auto-update:{run.date.isoformat()}",
                    f"## {run.date.isoformat()} — auto-update\n"
                    f"- **Applied:** engine auto-updated to "
                    f"{result.get('latest')}\n",
                )
            elif result.get("auto_update") == "failed":
                run.blocked.append(
                    maintenance.blocked_item(
                        f"auto-update to {result.get('latest')} FAILED: "
                        f"{result.get('notes')}",
                        "update pipeline",
                        "run `brain update` manually",
                    )
                )
            elif result.get("auto_update") == "escalated":
                # FIX-04: bounded retries exhausted (`brain_update.
                # retry_decision`) — no more automatic attempts for this
                # version. `brain alerts`' `update_alerts()` already renders
                # this from the host-global state; the blocked entry is this
                # RUN's own record of it.
                run.blocked.append(
                    maintenance.blocked_item(
                        f"auto-update to {result.get('latest')}: "
                        f"{result.get('reason')}",
                        "update pipeline",
                        "run `brain update` manually",
                    )
                )
        except Exception as exc:  # noqa: BLE001 — an auto-update failure is recorded as blocked, not raised
            run.blocked.append(
                maintenance.blocked_item(
                    f"auto-update check/apply raised: {type(exc).__name__}: {exc}",
                    "update machinery",
                    "next maintain run",
                )
            )
