"""Orchestrate the unconditional nightly fold."""

from __future__ import annotations

from typing import Any

from .context import MaintenanceRun
from .. import maintenance
from ..lock import WriterLockBusy
from .._support.core_protocols import CoreBound


class DailyFoldsService(CoreBound):
    """Provide the daily maintenance branch."""

    def daily_fold(self, run: MaintenanceRun) -> dict[str, Any] | None:
        """Run intake, reconciliation, organization, retention, and publication."""
        if run.dry_run:
            run.results["status"] = self._host.status()
            return None
        self._host.future_artifact_fold(run)
        self._host.workspace_sweep_fold(run)
        self._host.provision_drain_fold(run)
        from .. import host_hooks as _host_hooks

        hooks = _host_hooks.providers_with(
            _host_hooks.load_core_hooks(self._host), "pre_sync_folds",
        )
        if hooks:
            for provider in hooks:
                try:
                    _host_hooks.call_hook_method(provider, "pre_sync_folds", self._host, run)
                except Exception as exc:  # noqa: BLE001 — plugin isolation rule
                    run.blocked.append(
                        maintenance.blocked_item(
                            f"host hook {getattr(provider, 'name', 'unknown')} pre_sync_folds failed",
                            f"{type(exc).__name__}: {exc}",
                            "inspect hook plugin and re-run maintain",
                        )
                    )
        try:
            self._host.sync_reconcile_fold(run)
            # AFTER the sync and BEFORE the publish, and both halves matter.
            # After: `reguard` asks the ENF-04 guard about a corpus that
            # INCLUDES this run's admissions — judged against the pre-sync
            # index, a source whose higher-tier twin arrived this hour is
            # stamped `clear` and leaves the unguarded population for good.
            # Before: `publish_daily_fold` reconciles fold mutations and
            # republishes the snapshot at the end of this block, so a raised
            # tier still reaches the index and the VM's snapshot in the SAME
            # run instead of leaking through the low copy for another hour.
            self._host.remediation_fold(run)
            self._host.version_chain_fold(run)
            self._host.auto_dedup_fold(run)
            # auto_para runs inside sync_reconcile_fold, before its sync.
            # AFTER the first sync and BEFORE the publish: the ring is
            # derived from note frontmatter, so it must see this run's
            # admissions, and the file it writes lives under overlay/ where
            # the snapshot publish picks it up in the same run.
            self._host.egress_ring_fold(run)
            self._host.navigation_fold(run)
            self._host.knowledge_orphan_fold(run)
            self._host.retention_schedule_fold(run)
            self._host.quarantine_summary_fold(run)
            self._host.decision_capture_fold(run)
            # AFTER version_chain_fold, which is what can retire a
            # deliverable this run: the census reads `is_latest_version`
            # from frontmatter, so a supersession applied earlier in this
            # same block must be visible before the shelf is materialized.
            self._host.deliverables_shelf_fold(run)
            # AFTER the shelf fold, for the same reason `remediation_fold`
            # runs after the sync (DLV-05). Three of the eleven corpus
            # invariants compare the marked set against the shelf ledger.
            # Measured BEFORE the fold that materializes the shelf, every
            # deliverable marked since the last nightly would be counted
            # unshelved and fire a ratchet regression on the ordinary act of
            # producing one — and the alert would be gone by the time anyone
            # looked, because the very next fold in this block fixed it.
            self._host.corpus_invariants_fold(run)
            self._host.synthesis_watchdog_fold(run)
            self._host.publish_daily_fold(run)
        except WriterLockBusy as exc:
            self._host._mark_writer_busy(run.state, "daily", run.date, exc)
            self._host._save_maintain_state(run.state)
            return {
                "ritual": "maintain",
                "dry_run": run.dry_run,
                "date": run.date.isoformat(),
                "status": "skipped-writer-busy",
                "note": f"writer busy (held by pid={exc.holder.get('pid')}, "
                f"verb={exc.holder.get('verb')}) — skipping this run",
                "held_by": exc.holder,
                "consecutive_skips": run.state.get("daily", {}).get(
                    "consecutive_skips"
                ),
                "outcomes": run.outcomes(),
            }
        except Exception as exc:
            run.blocked.append(
                maintenance.blocked_item(
                    "daily branch (sync/brief/recommendations-aging) raised",
                    f"{type(exc).__name__}: {exc}",
                    "re-run maintain after the underlying error is fixed",
                )
            )
            run.mark("daily", False, f"{type(exc).__name__}: {exc}")
        return None
