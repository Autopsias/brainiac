"""Coordinate one inbox drain."""
from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import Any

from . import handlers as H
from . import pipeline_common as common
from . import pipeline_files as files
from . import pipeline_stages as stages
from . import tierguard as TG


def run_ingest(core: Any, *, dry_run: bool = False, lane: Any) -> dict[str, Any]:
    """Drain the drop zone through the ordered secure stage pipeline.

    ``lane`` is the ``inbox/_deliverables/`` drop lane
    (``brain.deliverables.drop_lane``), passed in by the caller because it sits
    above ``brain.ingest``. It is required, so a caller cannot drain the inbox
    and silently skip that subfolder or its crash-recovery journal."""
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
        candidates, symlinks = _scan_candidates(inbox)
        return _dry_run_preview(
            vault, report, candidates + sorted(deliverables), symlinks,
        )
    failures = files.load_failures(vault)
    manifest = files.load_manifest(vault)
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
    )
    drain = stages.sweep_stage(drain)
    if lane is not None:
        lane.recover(core, report)
    candidates, symlinks = _scan_candidates(inbox)
    candidates = candidates + sorted(deliverables)
    if not _load_release_guard(drain, candidates):
        return report
    _quarantine_symlinks(drain, symlinks)
    for path in candidates:
        record = stages.ClaimRecord(drain=drain, path=path, orig_name=path.name)
        if path in deliverables:
            record.deliverable = True
            record.project = deliverables[path]
            record.requested_classification = lane.classification_for(path, inbox)
            # The lane's default is MNPI and the control file can only lower it,
            # so a drop admitted below that default was DECLASSIFIED by a file
            # sitting in the same tree the payload arrived in. Honoured, and
            # reported — see `drop_lane.classification_for` for why not refused.
            lane.note_declassification(report, record.requested_classification)
        record = stages.claim_stage(record)
        record = stages.nofollow_read_stage(record)
        record = stages.acceptance_anchor_stage(record)
        if record.stop_drain:
            break
        if record.terminal:
            continue
        try:
            record = stages.process_verified_claim(record)
        except Exception as exc:  # noqa: BLE001 — records the failed claim, then stops or continues the drain
            if _handle_processing_exception(record, exc):
                break
            continue
        _finish_successful_attempt(record)
    report["tier_guard"] = drain.guard.counts.as_dict()
    return report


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
                        "file": path.name,
                        "reason": f"systemic_error:{type(exc).__name__}: {exc}",
                    }
                    for path in candidates
                )
                return False
        drain.released_shas = shas
        return True
    return True


def _quarantine_symlinks(drain: stages.DrainRecord, symlinks: list[Path]) -> None:
    for link in symlinks:
        try:
            files.quarantine_claim(
                link,
                drain.quarantine_dir,
                "symlink_rejected",
                ["symlinks are not ingested (would read outside the vault)"],
            )
            drain.report["quarantined"].append({
                "file": link.name,
                "reason": "symlink_rejected",
            })
        except OSError:
            drain.report["skipped"].append({
                "file": link.name,
                "reason": "symlink_rejected",
            })


def _handle_processing_exception(record: stages.ClaimRecord, exc: Exception) -> bool:
    """Account for one failed attempt; return whether the drain must stop."""
    assert record.claimed is not None
    if common._is_systemic_error(exc):
        if record.claimed.exists():
            files.move_path(
                record.claimed,
                files.unique_destination(record.drain.inbox, record.claimed.name),
            )
        record.append("skipped", {
            "file": record.path.name,
            "reason": f"systemic_error:{type(exc).__name__}: {exc}",
        })
        return True
    count = record.drain.failures.get(record.original_sha, 0) + 1
    record.drain.failures[record.original_sha] = count
    files.save_failures(record.drain.vault, record.drain.failures)
    if not record.claimed.exists():
        return False
    if count >= common.MAX_INGEST_FAILURES:
        reason = "repeated_ingest_failure"
        files.quarantine_claim(record.claimed, record.drain.quarantine_dir, reason, [
            f"{type(exc).__name__}: {exc}",
            f"failed {count} time(s), giving up",
        ])
        # A processing failure, not a designed refusal: the run did not index it.
        record.append("quarantined", {"file": record.path.name, "reason": reason, "failed": True})
        record.drain.failures.pop(record.original_sha, None)
        files.save_failures(record.drain.vault, record.drain.failures)
    else:
        files.move_path(
            record.claimed,
            files.unique_destination(record.drain.inbox, record.claimed.name),
        )
        record.append("skipped", {
            "file": record.path.name,
            "reason": (
                f"processing_error:{type(exc).__name__} "
                f"(attempt {count}/{common.MAX_INGEST_FAILURES})"
            ),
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
