"""Coordinate one inbox drain."""
from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import Any

from . import deliverable_claims as claims
from . import handlers as H
from . import pipeline_common as common
from . import pipeline_files as files
from . import pipeline_stages as stages
from . import tierguard as TG


def run_ingest(
    core: Any,
    *,
    dry_run: bool = False,
    lane: Any,
    principal: Any = None,
    operation: str = "ingest_dropzone",
    provider_limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Drain the inbox through the ordered host-side admission stages.

    ``lane``: the deliverables drop lane module, passed from above
    (see ``pipeline_run.run_ingest``)."""
    from . import import_record, receipts

    vault = core.vault
    inbox = common.inbox_dir(vault)
    report: dict[str, Any] = {
        "processed": [],
        "quarantined": [],
        "duplicates": [],
        # a second FORMAT of a document already ingested under this id: taken
        # under `<slug>-<ext>` rather than refused (see `_rendition_slug`)
        "renditions": [],
        "skipped": [],
        "dry_run": dry_run,
    }
    if not dry_run:
        import_record.ensure_import_record(vault)
    if not inbox.is_dir():
        report["reason"] = "no-inbox-dir"
        return report
    processing_dir = inbox / common.PROCESSING_DIRNAME
    quarantine_dir = inbox / common.QUARANTINE_DIRNAME
    duplicate_dir = inbox / common.DUPLICATE_DIRNAME
    # DLV-09: `_scan_candidates` sees only the IMMEDIATE files under inbox/, so
    # the deliverables lane is scanned separately and merged in — including for
    # the dry run, which would otherwise under-report what a drain would do.
    deliverables = lane.scan(inbox) if lane is not None else {}
    if dry_run:
        deliverables |= claims.waiting(inbox) if lane is not None else {}
        candidates, symlinks = _scan_candidates(inbox)
        return _dry_run_preview(
            vault, report, candidates + sorted(deliverables), symlinks,
        )
    receipts.reconcile_receipts(core)
    failures = files.load_failures(vault)
    manifest = files.load_manifest(vault)
    norm_principal = (
        receipts.normalize_principal(principal)
        if principal is not None
        else receipts.default_host_principal(role=getattr(core, "role", None) or "host")
    )
    eff_limits = receipts.effective_transfer_limits(provider_limits=provider_limits)
    drain = stages.DrainRecord(
        core=core,
        vault=vault,
        inbox=inbox,
        processing_dir=processing_dir,
        quarantine_dir=quarantine_dir,
        duplicate_dir=duplicate_dir,
        manifest=manifest,
        failures=failures,
        guard=TG.guard_for(core),
        today=_dt.date.today().isoformat(),
        report=report,
        lane=lane,
        principal=norm_principal,
        operation=operation,
        transfer_limits=eff_limits,
    )
    drain = stages.sweep_stage(drain)
    from . import pipeline_conflicts, tier_conflicts

    tier_conflicts.recover_conflict_journal(vault, index=getattr(core, "index", None))
    pipeline_conflicts.recover_unresolved_containers(
        vault, manifest=manifest, index=getattr(core, "index", None),
    )
    if lane is not None:
        # SEC-07: a deliverable whose last import failed waits in its claim folder.
        deliverables = lane.recover_or_hold(core, report, deliverables | claims.waiting(inbox))
    candidates, symlinks = _scan_candidates(inbox)
    candidates = candidates + sorted(deliverables)
    if not _load_release_guard(drain, candidates):
        return report
    _quarantine_symlinks(drain, symlinks)
    batch_state = {"items": 0, "bytes": 0}
    for path in candidates:
        if _drain_one_candidate(drain, path, deliverables, lane, eff_limits, batch_state):
            break
    report["tier_guard"] = drain.guard.counts.as_dict()
    return report


def _drain_one_candidate(
    drain: stages.DrainRecord,
    path: Path,
    deliverables: dict[Path, str],
    lane: Any,
    eff_limits: Any,
    batch_state: dict[str, int],
) -> bool:
    """Drain one candidate; return True when a systemic error stops the batch."""
    from . import receipt_hooks

    if batch_state["items"] >= eff_limits.max_batch_items:
        proj = deliverables.get(path)
        dest = (
            (f"inbox/_deliverables/{proj}" if proj else "inbox/_deliverables")
            if path in deliverables
            else "inbox"
        )
        tier = (
            lane.classification_for(path, drain.inbox)
            if path in deliverables
            else "Internal"
        )
        rid = receipt_hooks.record_preflight_receipt(
            drain,
            path.name,
            "failed",
            "batch_quota_exceeded",
            destination=dest,
            classification=tier,
        )
        entry = {"file": path.name, "reason": "batch_quota_exceeded", "failed": True,
                 **claims.claim_fields(path)}
        vis = receipt_hooks.visible_receipt_id(drain, rid, min_classification=tier)
        if vis:
            entry["receipt_id"] = vis
        drain.report["skipped"].append(entry)
        return False
    record = stages.ClaimRecord(drain=drain, path=path, orig_name=path.name)
    if path in deliverables:
        record.deliverable = True
        record.project = deliverables[path]
        record.requested_classification = lane.classification_for(path, drain.inbox)
        lane.note_declassification(drain.report, record.requested_classification)
    record = stages.claim_stage(record)
    record = stages.nofollow_read_stage(record)
    if not record.terminal and record.original_bytes is not None:
        if batch_state["bytes"] + len(record.original_bytes) > eff_limits.max_batch_bytes:
            assert record.claimed is not None
            files.give_back(record.claimed, record.path.parent)
            receipt_hooks.record_claim_outcome(
                record,
                "failed",
                reason="batch_quota_exceeded",
                classification=record.requested_classification or None,
            )
            record.append("skipped", {
                "file": record.path.name,
                "reason": "batch_quota_exceeded",
                "failed": True,
            })
            record.terminal = True
        else:
            batch_state["items"] += 1
            batch_state["bytes"] += len(record.original_bytes)
    record = stages.acceptance_anchor_stage(record)
    if record.stop_drain:
        return True
    if record.terminal:
        return False
    try:
        record = stages.process_verified_claim(record)
    except Exception as exc:  # noqa: BLE001 — records the failed claim, then stops or continues the drain
        return _handle_processing_exception(record, exc)
    _finish_successful_attempt(record)
    return False


def _scan_candidates(inbox: Path) -> tuple[list[Path], list[Path]]:
    reserved = {
        common.PROCESSING_DIRNAME,
        common.QUARANTINE_DIRNAME,
        common.DUPLICATE_DIRNAME,
    }
    candidates = sorted(
        path
        for path in inbox.iterdir()
        if not path.is_symlink()
        and path.is_file()
        and not path.name.startswith(".")
        and path.parent.name not in reserved
    )
    candidates = [path for path in candidates if path.name not in reserved]
    symlinks = [
        path
        for path in inbox.iterdir()
        if path.is_symlink() and not path.name.startswith(".")
    ]
    return candidates, symlinks


def _dry_run_preview(
    vault: Path,
    report: dict[str, Any],
    candidates: list[Path],
    symlinks: list[Path],
) -> dict[str, Any]:
    for link in symlinks:
        report["skipped"].append({
            "file": link.name,
            "reason": "symlink_rejected",
        })
    for path in candidates:
        handler = H.handler_for(path)
        if handler is None:
            report["skipped"].append({
                "file": path.name,
                "reason": "no_handler_for_extension",
            })
            continue
        if not handler.available():
            report["skipped"].append({
                "file": path.name,
                "reason": f"missing_dependency:{handler.dependency_name}",
            })
            continue
        try:
            preview = files.read_nofollow(path, max_bytes=common.MAX_INGEST_BYTES)
        except files.ReadTooLarge:
            report["quarantined"].append({
                "file": path.name,
                "reason": "file_too_large",
            })
            continue
        except files.ReadRefused:
            report["skipped"].append({"file": path.name, "reason": "unreadable"})
            continue
        result = files.extract_verified_buffer(handler, preview, path.suffix, vault)
        if result.ok:
            report["processed"].append({"file": path.name, "would_write": True})
        else:
            report["quarantined"].append({
                "file": path.name,
                "reason": result.quarantine_reason,
            })
    return report


def _load_release_guard(drain: stages.DrainRecord, candidates: list[Path]) -> bool:
    from .. import host_hooks as _host_hooks
    from . import pipeline_anchor

    all_hooks = _host_hooks.load_host_hooks(vault=drain.vault)
    hooks = _host_hooks.providers_with(all_hooks, "ingest_released_shas")
    if hooks:
        shas: set[str] = set()
        for provider in hooks:
            try:
                got = _host_hooks.call_hook_method(
                    provider, "ingest_released_shas",
                    drain.vault, drain.manifest, default=set(),
                )
                if got:
                    shas.update(got)
            except Exception as exc:  # noqa: BLE001 — fail closed on unreadable release store
                pipeline_anchor._log_defect_via_hooks(
                    all_hooks,
                    drain.vault,
                    "attachment-release-records-unreadable",
                    f"{exc} — no file ingested this run",
                )
                drain.report["skipped"].extend(
                    {
                        "file": path.name, **claims.claim_fields(path),
                        "reason": f"systemic_error:{type(exc).__name__}: {exc}",
                    }
                    for path in candidates
                )
                return False
        drain.released_shas = shas
        return True
    return True


def _quarantine_symlinks(drain: stages.DrainRecord, symlinks: list[Path]) -> None:
    from . import receipt_hooks

    for link in symlinks:
        rid = receipt_hooks.record_preflight_receipt(
            drain,
            link.name,
            "quarantined",
            "symlink_rejected",
            warnings=["symlinks are not ingested (would read outside the vault)"],
        )
        vis = receipt_hooks.visible_receipt_id(drain, rid)
        try:
            files.quarantine_claim(
                link,
                drain.quarantine_dir,
                "symlink_rejected",
                ["symlinks are not ingested (would read outside the vault)"],
            )
            entry = {
                "file": link.name,
                "reason": "symlink_rejected",
            }
            if vis:
                entry["receipt_id"] = vis
            drain.report["quarantined"].append(entry)
        except OSError:
            entry = {
                "file": link.name,
                "reason": "symlink_rejected",
            }
            if vis:
                entry["receipt_id"] = vis
            drain.report["skipped"].append(entry)


def _handle_processing_exception(record: stages.ClaimRecord, exc: Exception) -> bool:
    """Account for one failed attempt; return whether the drain must stop."""
    from . import receipt_hooks

    assert record.claimed is not None
    if common._is_systemic_error(exc):
        if record.claimed.exists():
            files.give_back(record.claimed, record.drain.inbox)
        reason = f"systemic_error:{type(exc).__name__}: {exc}"
        receipt_hooks.record_claim_outcome(record, "skipped", reason=reason)
        record.append("skipped", {
            "file": record.path.name,
            "reason": reason,
        })
        return True
    count = record.drain.failures.get(record.original_sha, 0) + 1
    record.drain.failures[record.original_sha] = count
    files.save_failures(record.drain.vault, record.drain.failures)
    if not record.claimed.exists():
        return False
    if count >= common.MAX_INGEST_FAILURES:
        reason = "repeated_ingest_failure"
        warnings = [
            f"{type(exc).__name__}: {exc}",
            f"failed {count} time(s), giving up",
        ]
        record.held = files.quarantine_claim(
            record.claimed, record.drain.quarantine_dir, reason, warnings)
        receipt_hooks.record_claim_outcome(
            record, "failed", reason=reason, warnings=warnings,
        )
        # A processing failure, not a designed refusal: the run did not index it.
        record.append("quarantined", {"file": record.path.name, "reason": reason, "failed": True})
        record.drain.failures.pop(record.original_sha, None)
        files.save_failures(record.drain.vault, record.drain.failures)
    else:
        files.give_back(record.claimed, record.drain.inbox)
        reason = (
            f"processing_error:{type(exc).__name__} "
            f"(attempt {count}/{common.MAX_INGEST_FAILURES})"
        )
        receipt_hooks.record_claim_outcome(record, "processing", reason=reason)
        record.append("skipped", {
            "file": record.path.name,
            "reason": reason,
            "failed": True,
        })
    return False


def _finish_successful_attempt(record: stages.ClaimRecord) -> None:
    if record.original_sha in record.drain.failures:
        record.drain.failures.pop(record.original_sha, None)
        files.save_failures(record.drain.vault, record.drain.failures)
    _retire_spent_anchor(record)


def _retire_spent_anchor(record: stages.ClaimRecord) -> None:
    """Only bytes the manifest now names are spent (signed, or filed as a
    duplicate of a note). A quarantine also ends the pass without raising,
    and retiring the anchor there refused every later retry of the same
    bytes `approved_anchor_missing` — `released_without_anchor` uses the
    same manifest test for "spent"."""
    from .. import host_hooks as _host_hooks

    hooks = _host_hooks.providers_with(
        _host_hooks.load_host_hooks(vault=record.drain.vault), "ingest_retire_anchor",
    )
    if hooks:
        if record.anchor is not None and record.original_sha in record.drain.manifest:
            for provider in hooks:
                try:
                    _host_hooks.call_hook_method(
                        provider, "ingest_retire_anchor",
                        record.drain.vault,
                        record.anchor.get("dest") or record.path,
                        record.original_sha,
                    )
                except Exception:  # noqa: BLE001 — anchor retirement must not abort post-commit
                    pass
        return
    return


def released_without_anchor(vault: Path, manifest: dict[str, str]) -> set[str]:
    """Return released attachment hashes that no longer have a live anchor."""
    from .. import host_hooks as _host_hooks

    hooks = _host_hooks.providers_with(
        _host_hooks.load_host_hooks(vault=vault), "ingest_released_shas",
    )
    shas: set[str] = set()
    for provider in hooks:
        got = _host_hooks.call_hook_method(
            provider, "ingest_released_shas", vault, manifest, default=set(),
        )
        if got:
            shas.update(got)
    return shas
