"""Apply automatic vault organization around the first sync."""

from __future__ import annotations

from pathlib import Path

from .context import MaintenanceRun
from .. import maintenance
from ..lock import vault_writer_lock
from .._support.core_protocols import CoreBound


class OrganizationFoldsService(CoreBound):
    """Provide post-sync metadata organization folds."""

    def sync_reconcile_fold(self, run: MaintenanceRun) -> None:
        """File notes into PARA zones, then drain and reconcile the index.

        auto_para RENAMES notes, so its moves land BEFORE the run's one
        existing sync, which reconciles them before any later fold reads the
        index. Measured 2026-09-27: with auto_para AFTER this sync, the same
        run's `unsigned_notes` judged a moved note by its old path (last
        chain entry a `delete`) and regressed. The read-only PLAN (one index
        query; no note file is read) runs OUTSIDE the writer lock; only the
        APPLY runs inside it, in the same re-entrant
        acquisition as the sync. So an empty plan adds no lock time, and a
        busy lock raises before any file is renamed or signed: the daily
        branch skips cleanly. A note superseded later in this run (drain,
        version_chain, auto_dedup) is filed on the next run.
        """
        plan = self._host._auto_para_plan(run)
        with vault_writer_lock(self._host.vault, verb="sync"):
            self._host.auto_para_fold(run, plan)
            result = self._host.sync(drain=True, publish=False)
        run.sync_completed = True
        if (result.get("ingest") or {}).get("processed"):
            run.vault_mutated = True
        run.results["sync"] = result
        added = result.get("added", 0)
        updated = result.get("updated", 0)
        deleted = result.get("deleted", 0)
        rebased = result.get("rebased", 0)
        if added or updated or deleted or rebased:
            rebased_text = (
                f" ={rebased} path-rebased (move, no re-embed)" if rebased else ""
            )
            run.auto_fixed.append(
                maintenance.auto_fixed_item(
                    "sync",
                    str(self._host.vault),
                    f"index reconciled +{added} ~{updated} -{deleted}{rebased_text}",
                )
            )
        drain = result.get("drain", {}) or {}
        if drain.get("promoted"):
            run.auto_fixed.append(
                maintenance.auto_fixed_item(
                    "drain",
                    str(self._host.capture_inbox_dir()),
                    f"drained {drain['promoted']} pending capture(s)",
                )
            )
        # A quarantined drop is a document the owner MEANT to
        # ingest and did not get — reported the run it happens
        # (see `ingest_quarantine_findings` for why neither the
        # trend metric nor the monthly triage can catch it).
        run.action_required.extend(
            maintenance.ingest_quarantine_findings(
                result.get("ingest", {}), Path(self._host.vault)
            )
        )
        # SEC-07: a deliverable that could not be imported, never silent.
        run.action_required.extend(
            maintenance.held_deliverable_findings(
                result.get("ingest", {}), Path(self._host.vault)
            )
        )
        # DATA-01: originals that the rebuilt import record cannot link, told once.
        run.action_required.extend(
            maintenance.import_record_findings(Path(self._host.vault)))
        # A deliverable admitted BELOW the lane's MNPI default was
        # declassified by a control file in the drop tree — which anything
        # able to write the vault can plant. Honoured, and reported the run
        # it happens (owner ruling 2026-08-26: visibility, not prevention).
        run.action_required.extend(
            maintenance.deliverable_declassification_findings(
                result.get("ingest", {}), Path(self._host.vault)
            )
        )
        # SUP-01: an owner-declared supersession that could not be applied
        # leaves the old version LIVE in search — reported the run it happens.
        from .. import supersede_declared
        run.action_required.extend(
            supersede_declared.findings(result.get("ingest", {}), Path(self._host.vault)))

    def version_chain_fold(self, run: MaintenanceRun) -> None:
        """Stamp explicit version families without overriding manual links."""
        try:
            result = maintenance.auto_version_chains(self._host)
            run.results["version_chains"] = result
            if result["chained"]:
                run.vault_mutated = True
                run.auto_fixed.append(
                    maintenance.auto_fixed_item(
                        "version-chain",
                        str(self._host.vault),
                        f"stamped {len(result['chained'])} supersession link(s) "
                        "across explicit version families",
                    )
                )
            for family in result["skipped_conflict"]:
                run.action_required.append(
                    maintenance.action_required_item(
                        f"version family '{family}' has a manual chain that "
                        "disagrees with the computed order",
                        "auto-chaining never overrides a human supersede",
                        "inspect the family and fix the chain with `brain supersede` "
                        "if the manual link is wrong",
                        family,
                    )
                )
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.vault_mutated = True
            run.blocked.append(
                maintenance.blocked_item(
                    f"auto version-chain fold failed: {exc}",
                    "index/write path",
                    "next maintain run",
                )
            )

    def auto_dedup_fold(self, run: MaintenanceRun) -> None:
        """Retire only DDP-01's safe sha256-identical duplicate pairs."""
        try:
            result = maintenance.auto_dedup_tier1(self._host)
            run.results["autodedup"] = result
            previous = (
                _v
                if isinstance(_v := run.state.get("daily"), dict)
                else {}
            )
            run.state["daily"] = {
                **previous,
                "autodedup_retired": len(result["retired"]),
                "autodedup_skipped_short_body": len(
                    result.get("skipped_short_body", [])
                ),
                "autodedup_skipped_classification": len(
                    result["skipped_classification"]
                ),
                "autodedup_skipped_recurring": len(result["skipped_recurring"]),
                "autodedup_skipped_trust": len(result["skipped_trust"]),
                "autodedup_skipped_unverified": len(result["skipped_unverified"]),
            }
            if result["retired"]:
                run.vault_mutated = True
            self._host._record_auto_dedup_outcomes(run, result)
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.vault_mutated = True
            run.blocked.append(
                maintenance.blocked_item(
                    f"auto-dedup fold failed: {exc}",
                    "index/write path",
                    "next maintain run",
                )
            )

    def _record_auto_dedup_outcomes(self, run: MaintenanceRun, result: dict) -> None:
        """Project dedup decisions and trust/classification refusals into outcomes."""
        if result["retired"]:
            run.auto_fixed.append(
                maintenance.auto_fixed_item(
                    "auto-dedup",
                    str(self._host.vault),
                    f"auto-superseded {len(result['retired'])} sha256-identical "
                    "duplicate pair(s) (DDP-01)",
                )
            )
        if result["skipped_classification"]:
            run.action_required.append(
                maintenance.action_required_item(
                    f"{len(result['skipped_classification'])} sha256-identical "
                    "pair(s) span different classifications",
                    "classification decisions are never automated",
                    "review the pair and `brain supersede` by hand if the duplicate "
                    "really is retired content",
                    "auto-dedup",
                )
            )
        if result["skipped_trust"]:
            run.action_required.append(
                maintenance.action_required_item(
                    f"{len(result['skipped_trust'])} sha256-identical pair(s) span "
                    "different trust levels (one side is a draft/untrusted-provenance note)",
                    "an untrusted draft must never automatically retire a trusted note "
                    "(codex 2026-07-22)",
                    "review the pair and `brain supersede` by hand if the duplicate "
                    "really is retired content",
                    "auto-dedup",
                )
            )
        if not run.dry_run and (result["retired"] or result["truncated"]):
            self._host._record_auto_dedup_hot_entry(run, result)

    def _record_auto_dedup_hot_entry(self, run: MaintenanceRun, result: dict) -> None:
        """Log a completed dedup pass without turning a hot-write failure into failure."""
        try:
            self._host._append_hot_once(
                f"maintain:autodedup:{run.date.isoformat()}:"
                f"{len(result['retired'])}:{result['truncated']}",
                maintenance.render_autodedup_hot_entry(result, run.date),
            )
        except Exception as exc:  # noqa: BLE001 — records an action-required item; the completed dedup pass stands
            run.action_required.append(
                maintenance.action_required_item(
                    "auto-dedup hot-queue entry could not be written",
                    f"{type(exc).__name__}: {exc}",
                    "check .brain/memory/hot.md writability; the dedup pass itself "
                    "completed fine",
                    "auto-dedup",
                )
            )

    def _auto_para_plan(self, run: MaintenanceRun) -> dict:
        """Read-only auto-PARA plan; a failure plans nothing and is reported."""
        try:
            return maintenance.auto_para_plan(Path(self._host.vault), self._host.index.conn)
        except Exception as exc:  # noqa: BLE001 — records a blocked item and returns an empty PARA plan
            from ..remediation.faults import add_once, attach_fault_key, named  # CARE-07: one item, safe step

            db_path = self._host.index.db_path
            finding, retry_when = named(
                f"auto-PARA plan failed: {exc}", exc, "next maintain run",
                index_path=db_path,
            )
            item = maintenance.blocked_item(finding, "filesystem", retry_when)
            attach_fault_key(item, exc, index_path=db_path)
            add_once(run.blocked, item)
            return {"moves": [], "errors": []}

    def auto_para_fold(self, run: MaintenanceRun, plan: dict) -> None:
        """Apply the planned PARA moves (caller holds the writer lock)."""
        try:
            result = maintenance.auto_para_apply(
                Path(self._host.vault), plan, audit=self._host.audit)
            run.results["auto_para"] = result
            if result["moved"]:
                run.auto_fixed.append(
                    maintenance.auto_fixed_item(
                        "auto-para",
                        str(Path(self._host.vault) / "brain"),
                        f"filed {len(result['moved'])} note(s) into their PARA zone "
                        "by metadata",
                    )
                )
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.blocked.append(
                maintenance.blocked_item(
                    f"auto-PARA fold failed: {exc}",
                    "filesystem",
                    "next maintain run",
                )
            )

    def egress_ring_fold(self, run: MaintenanceRun) -> None:
        """Rewrite the generated EGRESS decoder ring from this vault's notes.

        A metadata fold in the 2026-07-11 sense: derived from frontmatter the
        owner already maintains, applied automatically, never asked about. It
        writes ONLY `overlay/keywords-generated/`, which the outbound guard
        reads and ingest classification does not — see
        `brain.overlays.generated` for the measurement behind that split.

        Reports only when the file actually changed: this runs hourly, and a
        fold that logs an identical result every hour trains the reader to
        skip the log.
        """
        try:
            from ..overlays import generated as og

            result = og.regenerate(Path(self._host.vault))
            run.results["egress_ring"] = result
            if result["changed"]:
                run.auto_fixed.append(
                    maintenance.auto_fixed_item(
                        "egress-ring",
                        result["path"],
                        f"regenerated the outbound term guard's ring: "
                        f"{result['terms']} term(s) from {result['sources']} "
                        f"classified note(s)",
                    )
                )
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.blocked.append(
                maintenance.blocked_item(
                    f"egress ring regeneration failed: {exc}",
                    "filesystem",
                    "next maintain run",
                )
            )

    def navigation_fold(self, run: MaintenanceRun) -> None:
        """Regenerate backlinks and zone catalogs from canonical notes."""
        try:
            result = maintenance.refresh_navigation(Path(self._host.vault))
            run.results["navigation"] = result
            if result.get("catalogs_changed", 1):
                run.vault_mutated = True
            run.auto_fixed.append(
                maintenance.auto_fixed_item(
                    "navigation",
                    str(Path(self._host.vault) / "brain"),
                    f"regenerated backlinks ({result['backlink_targets']} targets) + "
                    f"{len(result['catalog_counts'])} zone catalogs",
                )
            )
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.vault_mutated = True
            run.blocked.append(
                maintenance.blocked_item(
                    f"navigation refresh failed: {exc}",
                    "filesystem",
                    "next maintain run",
                )
            )
