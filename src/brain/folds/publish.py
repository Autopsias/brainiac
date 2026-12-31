"""Publish the reconciled nightly view."""

from __future__ import annotations

import logging
import datetime as dt
import os
from typing import Any

from .context import MaintenanceRun
from .. import config, maintenance
from .._support.core_protocols import CoreBound


# The run succeeds only when every skip, quarantine and draft refusal carries an
# EXPECTED reason: a refusal by design of what the file or draft is. Any other
# reason, a new one included, means a document did not get in.
_DESIGNED_SKIPS = frozenset({
    "symlink_rejected", "no_handler_for_extension", "file_too_large",
    "claimed_elsewhere", "nested_depth_exceeded", "nested_budget_exceeded",
    "approved_anchor_mismatch",
})
_DESIGNED_QUARANTINES = _DESIGNED_SKIPS | frozenset({
    "irregular_entry", "approved_anchor_missing", "concealed_instruction",
    "empty_or_low_text_density", "office_encrypted", "pdf_encrypted",
    "pdf_no_text_layer", "pdf_budget_exceeded", "image_too_many_pixels",
    "text_decode_error", "html_decode_error", "zip_empty", "zip_corrupt",
    "zip_too_many_members", "zip_unsafe_member", "zip_member_too_large",
    "zip_bomb_suspected", "ooxml_expansion_suspected", "ooxml_too_many_members",
    "deliverable_tier_conflict", "python_too_old_for_images",
})
_DESIGNED_FILE_PREFIXES = ("operational_artifact:", "missing_dependency:")
_DESIGNED_DRAFT_PREFIXES = (
    # Only the refusals of the draft itself; a raised or missing hook is a failure.
    "approved-queue refusal (NOT signed): id mismatch",
    "approved-queue refusal (NOT signed): no hook validated item",
    "approved-queue refusal (NOT signed): anchor changed", "refused:", "no-frontmatter", "no frontmatter",
    "unsafe-id", "unsafe id", "unsafe-path (fail-closed): write target escapes", "duplicate-id", "gate-bypass",
    "update-refused", "update-id-mismatch", "update-target-missing",
    "update-target-unparseable", "update-needs-owner", "update-missing-base",
    "stale-base", "host-only provenance forgery", "frontmatter uses YAML",
    "provenance.trust reads", "signed as ",
)


def _designed(entry: Any, names: frozenset[str], prefixes: tuple[str, ...]) -> bool:
    if not isinstance(entry, dict) or entry.get("failed"):
        return False
    reason = entry.get("reason")
    return isinstance(reason, str) and (reason in names or reason.startswith(prefixes))


def _drafts_completed(drain: Any) -> bool:
    if not isinstance(drain, dict):
        return True  # drain off
    skipped = (drain.get("details") or {}).get("skipped") or []
    return all(_designed(e, frozenset(), _DESIGNED_DRAFT_PREFIXES) for e in skipped)


def indexing_outcome(results: dict[str, Any]) -> str:
    """``completed`` or ``failed``: what the scheduled runner records a success
    from. Set only at the end of the daily block, so a raised fold leaves it
    absent. A drop-zone import that raised (core/_capture.py records it in
    ``ingest.error``), or a file or capture draft left out for an unexpected
    reason, also fails, though the sync after it ran."""
    sync = results.get("sync")
    if not isinstance(sync, dict) or not _drafts_completed(sync.get("drain")):
        return "failed"
    ingest = sync.get("ingest")
    if not isinstance(ingest, dict):
        return "completed"  # drain off: nothing was imported
    skipped = ingest.get("skipped") or []
    quarantined = ingest.get("quarantined") or []
    if ingest.get("error") or not isinstance(skipped, list) or not isinstance(quarantined, list):
        return "failed"
    if not all(_designed(e, _DESIGNED_SKIPS, _DESIGNED_FILE_PREFIXES) for e in skipped):
        return "failed"
    if not all(_designed(e, _DESIGNED_QUARANTINES, _DESIGNED_FILE_PREFIXES) for e in quarantined):
        return "failed"
    return "completed"


class PublishFoldsService(CoreBound):
    """Provide final daily publication folds."""

    def _daily_note_fold(self, today: Any, brief_result: Any = None) -> dict[str, Any]:
        """Create today's linked ``type: daily`` note exactly once."""
        note_id = f"daily-{today.isoformat()}"
        if self._host.get(note_id) is not None:
            return {"created": False, "id": note_id}
        lines = [
            f"# {today.isoformat()} ({today.strftime('%A')})",
            "",
            "## Session Summary",
        ]
        try:
            for note in (brief_result or {}).get("recent_notes") or []:
                title = (
                    (note.get("title") or note.get("id") or "").strip()
                    if isinstance(note, dict)
                    else str(note).strip()
                )
                if title:
                    lines.append(f"- {title}")
        except Exception as exc:  # noqa: BLE001 — logs a warning and builds the daily note with the items read so far
            logging.getLogger(__name__).warning("publish fold: could not read a summary item; skipping it: %s", exc)
            pass
        lines += [
            "",
            "## Work Done",
            "",
            "## Open Threads",
            "",
            "## Next Session",
            "",
        ]
        previous_id = f"daily-{(today - dt.timedelta(days=1)).isoformat()}"
        if self._host.get(previous_id) is not None:
            lines += ["## Related", f"- [[{previous_id}]]", ""]
        body = "\n".join(lines).rstrip() + "\n"
        self._host.capture(
            body,
            note_id=note_id,
            note_type="daily",
            classification="Confidential",
            reason="brain-nightly daily-note fold",
        )
        return {"created": True, "id": note_id}

    def _recommendations_aging_fold(self, today: Any) -> dict[str, Any]:
        """Surface each aged open recommendation into hot.md exactly once."""
        from ..ingest import pinned_text

        open_path = config.recommendations_open_path(self._host.vault)
        # Read and rewritten through pinned folders (F7): .brain/ is VM-writable.
        open_text = pinned_text.read_text(open_path, 2)
        if open_text is None:
            return {"scanned": 0, "surfaced": 0, "appended_to_hot": 0}
        entries = maintenance.parse_recommendation_lines(open_text)
        updated, newly = maintenance.recommendations_aging_scan(entries, today)
        appended = 0
        for entry in newly:
            if self._host._append_hot_once(
                f"rec:{entry.get('id')}",
                maintenance.render_recommendation_hot_entry(entry, today),
            ):
                appended += 1
        if newly:
            pinned_text.replace_text(
                open_path, maintenance.render_recommendation_lines(updated), 2
            )
        return {
            "scanned": len(entries),
            "surfaced": len(newly),
            "appended_to_hot": appended,
        }

    def publish_daily_fold(self, run: MaintenanceRun) -> None:
        """Reconcile fold mutations, publish the snapshot, and render daily artifacts."""
        skip_sync = bool(getattr(run, "sync_completed", False)) and not bool(
            getattr(run, "vault_mutated", True)
        )
        if skip_sync:
            run.results["sync_publish"] = {
                "added": 0,
                "updated": 0,
                "deleted": 0,
                "skipped_redundant_sync": True,
            }
            snapshot = self._host.publish_snapshot(skip_unchanged=True)
        else:
            synced = self._host.sync(drain=False, publish=True, skip_unchanged=True)
            run.results["sync_publish"] = {
                key: synced.get(key) for key in ("added", "updated", "deleted")
            }
            snapshot = synced.get("snapshot")
        if snapshot:
            run.results["snapshot"] = {
                "generation": snapshot.get("generation"),
                "created_iso": snapshot.get("created_iso"),
                "skipped_unchanged": bool(snapshot.get("skipped_unchanged")),
            }
        if snapshot and not snapshot.get("skipped_unchanged"):
            run.auto_fixed.append(
                maintenance.auto_fixed_item(
                    "snapshot",
                    str(snapshot.get("snapshot_db", "")),
                    f"published snapshot gen {snapshot.get('generation')}",
                )
            )
        self._host._brief_fold(run)
        recommendation_result = self._host._recommendations_aging_fold(run.date)
        run.results["recommendations_aging"] = recommendation_result
        if recommendation_result.get("surfaced"):
            run.auto_fixed.append(
                maintenance.auto_fixed_item(
                    "recommendations-aging",
                    str(config.recommendations_open_path(self._host.vault)),
                    f"surfaced {recommendation_result['surfaced']} aged "
                    "recommendation(s) into hot.md",
                )
            )
        self._host._optional_daily_note_fold(run)
        # The verdict decides the daily status too, so the engine's record and
        # the runner's success record never disagree.
        indexing = run.results["indexing"] = indexing_outcome(run.results)
        run.mark("daily", indexing == "completed", None if indexing == "completed" else "indexing failed")
        from ..alerts.scheduled import clock_stamp
        run.results["awake_clock"] = clock_stamp()

    def _brief_fold(self, run: MaintenanceRun) -> None:
        """Render the structured and HTML morning brief independently."""
        try:
            run.results["brief"] = self._host.brief(drain=False)
        except Exception as exc:  # noqa: BLE001 — records a blocked item; the HTML brief is still attempted
            run.blocked.append(
                maintenance.blocked_item(
                    "could not generate the morning brief",
                    f"{type(exc).__name__}: {exc}",
                    "re-run after the underlying error is fixed",
                )
            )
        try:
            run.results["brief_html"] = self._host.brief_html(drain=False, today=run.date)
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.blocked.append(
                maintenance.blocked_item(
                    "could not write the HTML morning brief",
                    f"{type(exc).__name__}: {exc}",
                    "re-run after the underlying error is fixed",
                )
            )

    def _optional_daily_note_fold(self, run: MaintenanceRun) -> None:
        """Create a signed daily note only when BRAIN_DAILY_NOTE opts in."""
        try:
            result = (
                self._host._daily_note_fold(run.date, run.results.get("brief"))
                if os.environ.get("BRAIN_DAILY_NOTE")
                else {"created": False, "skipped": "BRAIN_DAILY_NOTE unset"}
            )
            run.results["daily_note"] = result
            if result.get("created"):
                run.auto_fixed.append(
                    maintenance.auto_fixed_item(
                        "daily-note",
                        str(self._host.vault),
                        f"created daily note {result['id']}",
                    )
                )
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.blocked.append(
                maintenance.blocked_item(
                    "could not create today's daily note",
                    f"{type(exc).__name__}: {exc}",
                    "create it manually with tools/brain_daily.py",
                )
            )
