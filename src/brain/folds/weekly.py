"""Run the calendar-gated weekly maintenance branches."""

from __future__ import annotations

from typing import Any

from .context import MaintenanceRun
from .. import graph as graph_mod
from .. import maintenance
from .._support.core_protocols import CoreBound
from ..remediation.faults import add_once, attach_fault_key, named


class WeeklyFoldsService(CoreBound):
    """Provide health, integrity, hygiene, and digest folds."""

    def health_fold(self, run: MaintenanceRun) -> None:
        """Run the Monday health branch when due."""
        if "health" not in run.branches:
            return
        try:
            result = self._host.health()
            framework_finding = self._host._framework_sync_finding()
            if framework_finding is not None:
                result["outcomes"]["action_required"].append(framework_finding)
            run.results["health"] = result
            run.action_required += result["outcomes"]["action_required"]
            for item in result["outcomes"]["blocked"]:
                add_once(run.blocked, item)  # CARE-07: one item per named fault
            run.mark("health", True)
        except Exception as exc:  # noqa: BLE001 — records the health branch failure; sibling branches still run
            self._host._record_weekly_failure(run, "health", exc)

    def integrity_fold(self, run: MaintenanceRun) -> None:
        """Run the Tuesday integrity branch when due."""
        if "integrity" not in run.branches:
            return
        try:
            result = self._host.integrity(min_score=run.min_score, k=run.near_dup_k)
            run.results["integrity"] = result
            for item in result.get("blocked", []):
                add_once(run.blocked, item)  # CARE-07: one item per named fault
            for key in ("audit_issue", "anchor_issue"):
                if result.get(key):
                    run.action_required.append(result[key])
            pairs = result.get("near_dup_pairs")
            if pairs:
                run.action_required.append(
                    maintenance.action_required_item(
                        f"{len(pairs)} near-duplicate pair(s) found >= {run.min_score}",
                        "de-dup is a human merge/keep judgment, never auto-merged",
                        "run `brain integrity --json` for the gated pair list and review",
                        "near-dup scan",
                    )
                )
            # The two prompt-injection detectors. COUNTS ONLY, never note ids:
            # `record_current_findings` persists this text into
            # `.brain/notify-sent/current.json`, which the Cowork VM reads, so a
            # name here would carry a title straight past the egress gate (the
            # same rule `ingest_quarantine_findings` follows, and for the same
            # reason). Each carries its own `notify_key` — without one an item
            # stays in the maintain result and never reaches `brain alerts`.
            conceal = [r for r in (result.get("injection_rows") or [])
                       if r.get("verdict") == "conceal"]
            if conceal:
                item = maintenance.action_required_item(
                    f"{len(conceal)} vault note(s) hide instructions from a human "
                    f"reader (names withheld — run the gated command below)",
                    "text concealed from a reader but visible to a model is the "
                    "shape of an indirect prompt injection",
                    "run `brain integrity --injection --json` for the gated list; "
                    "read each note by hand and retire what is not yours",
                    "concealed-instruction scan (SEC-05)",
                )
                item["notify_key"] = "injection:conceal"
                run.action_required.append(item)
            unread = sum(r.get("verdict") == "unreadable"
                         for r in (result.get("injection_rows") or []))
            if unread:
                item = maintenance.action_required_item(
                    f"{unread} vault note(s) could not be read and were not "
                    f"scanned (names withheld — run the gated command below)",
                    "a note nobody scanned is not a clean note",
                    "run `brain integrity --injection --json` for the gated list; "
                    "repair each file (permission or UTF-8 encoding)",
                    "concealed-instruction scan (SEC-05)",
                )
                item["notify_key"] = "injection:unreadable"
                run.action_required.append(item)
            reads = result.get("read_log") or {}
            if reads.get("bulk_reads"):
                item = maintenance.action_required_item(
                    f"{reads['bulk_reads']} bulk read(s) in the last "
                    f"{reads['days']} day(s) (>= {reads['threshold']} notes "
                    f"surfaced in one call)",
                    "a single call surfacing hundreds of notes is a sweep, not a "
                    "question — the shape an injected agent leaves when it "
                    "exfiltrates through the gate",
                    "review the rows; if none was yours, treat it as an incident",
                    reads.get("dir", ""),
                )
                item["notify_key"] = "read-log:bulk"
                run.action_required.append(item)
            run.mark("integrity", True)
        except Exception as exc:  # noqa: BLE001 — records the integrity branch failure; sibling branches still run
            self._host._record_weekly_failure(run, "integrity", exc)

    def graph_hygiene_fold(self, run: MaintenanceRun) -> None:
        """Run the Wednesday graph-hygiene branch when due."""
        if "graph_hygiene" not in run.branches:
            return
        try:
            metrics = graph_mod.graph_hygiene_metrics(self._host.index.conn)
            previous = run.state.get("graph_hygiene")
            previous = previous if isinstance(previous, dict) else {}
            previous_metrics = previous.get("metrics")
            previous_metrics = (
                previous_metrics if isinstance(previous_metrics, dict) else None
            )
            growth = maintenance.graph_hygiene_orphan_growth(previous_metrics, metrics)
            run.results["graph_hygiene"] = metrics
            run.state["graph_hygiene"] = {**previous, "metrics": metrics}
            self._host._surface_graph_hygiene_growth(run, metrics, growth)
            if not run.dry_run:
                try:
                    self._host.graph_report(today=run.date)
                except Exception:  # noqa: BLE001 — graph report rendering must not fail the computed hygiene metrics
                    pass
            run.mark("graph_hygiene", True)
        except Exception as exc:  # noqa: BLE001 — records the graph_hygiene branch failure; sibling branches still run
            self._host._record_weekly_failure(run, "graph_hygiene", exc)

    def _surface_graph_hygiene_growth(
        self,
        run: MaintenanceRun,
        metrics: dict[str, object],
        growth: int,
    ) -> None:
        """Queue an owner finding when graph orphan growth breaches its budget."""
        if run.dry_run or not maintenance.should_alert_graph_hygiene_growth(growth):
            return
        try:
            self._host._append_hot_once(
                f"maintain:graph_hygiene:{run.date.isoformat()}:"
                f"{metrics.get('orphan_count')}",
                maintenance.render_graph_hygiene_hot_entry(metrics, growth, run.date),
            )
        except Exception as exc:  # noqa: BLE001 — a hot-queue write failure is surfaced as action_required
            run.action_required.append(
                maintenance.action_required_item(
                    "graph-hygiene hot-queue entry could not be written",
                    f"{type(exc).__name__}: {exc}",
                    "check .brain/memory/hot.md writability; the metrics "
                    "themselves were computed fine",
                    "graph hygiene",
                )
            )

    def digest_fold(self, run: MaintenanceRun) -> None:
        """Run the Sunday digest, curation, promotion, and retro branch."""
        if "digest" not in run.branches:
            return
        try:
            run.results["digest"] = self._host.digest(days=7)
            curate_result = self._host.curate(dry_run=run.dry_run, today=run.date)
            promote_result = self._host.promote_scan()
            run.results["curate"] = curate_result
            run.results["promote_scan"] = promote_result
            if not run.dry_run:
                self._host._publish_digest_artifacts(run, curate_result, promote_result)
            run.mark("digest", True)
        except Exception as exc:  # noqa: BLE001 — records the digest branch failure; sibling branches still run
            self._host._record_weekly_failure(
                run, "digest", exc, "digest branch (digest/curate/promote-scan) raised"
            )

    def _publish_digest_artifacts(
        self,
        run: MaintenanceRun,
        curate_result: dict[str, Any],
        promote_result: dict[str, Any],
    ) -> None:
        """Publish due Sunday artifacts through idempotent owner-queue keys."""
        stale_links = curate_result.get("stale_links") or []
        revisit_sample = curate_result.get("revisit_sample") or []
        if stale_links or revisit_sample:
            self._host._append_hot_once(
                "maintain:curate:" + maintenance.curation_finding_key(stale_links),
                maintenance.render_curation_hot_entry(
                    stale_links, revisit_sample, run.date
                ),
            )
        candidates = promote_result.get("candidates")
        if candidates:
            self._host._append_hot_once(
                "maintain:promote-scan:"
                + maintenance.promote_scan_finding_key(candidates),
                maintenance.render_promote_scan_hot_entry(candidates, run.date),
            )
        run.results["digest_html"] = self._host.digest_html(days=7, today=run.date)
        retro_result = self._host.retro(today=run.date)
        run.results["retro"] = retro_result
        written = retro_result["feedback_written"]
        if written:
            run.auto_fixed.append(
                maintenance.auto_fixed_item(
                    "retro",
                    "engine-feedback/",
                    f"filed {len(written)} engine bug prompt(s): {', '.join(written)}",
                )
            )

    def _record_weekly_failure(
        self,
        run: MaintenanceRun,
        branch: str,
        exc: Exception,
        description: str | None = None,
    ) -> None:
        """Record one isolated weekly branch failure without aborting siblings."""
        detail = f"{type(exc).__name__}: {exc}"
        db_path = self._host.index.db_path
        finding, retry_when = named(  # CARE-07: a named fault carries its safe step
            description or f"{branch} branch raised", exc,
            "re-run maintain after the underlying error is fixed",
            index_path=db_path)
        item = maintenance.blocked_item(finding, detail, retry_when)
        attach_fault_key(item, exc, index_path=db_path)
        add_once(run.blocked, item)
        run.mark(branch, False, detail)
