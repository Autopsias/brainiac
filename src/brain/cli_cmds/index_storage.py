"""Execute index-storage commands."""

from __future__ import annotations

import os
import sys

from .. import classification as cls
from . import _common as shared

_emit = shared._emit
_excluded_note = shared._excluded_note
_filter_dicts = shared._filter_dicts


def _run_draft_capture(args, ctx) -> int:
    core = ctx.core
    content = args.content if args.content is not None else sys.stdin.read()
    try:
        res = core.draft_capture(content, ident=args.id, is_source=args.source)
    except ValueError as exc:  # unsafe id / traversal -> fail closed (C-1)
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"draft refused ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    _emit(
        res
        if args.json
        else f"staged draft {res['id']} -> {res['draft']} "
        f"(signed={res['signed']}, indexed={res['indexed']}); "
        f"host drain will sign + index + snapshot",
        args.json,
    )
    return 0


def _run_rebuild(args, ctx) -> int:
    core = ctx.core
    if getattr(args, "progress", False):
        os.environ["BRAIN_PROGRESS"] = "1"
    try:
        res = core.rebuild(json_mode=args.json)
    except Exception as exc:  # H-4: no raw tracebacks from maintenance cmds  # noqa: BLE001 — prints the rebuild error and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"rebuild failed ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    _emit(
        res
        if args.json
        else f"indexed {res['indexed']} notes ({res['chunks']} chunks) via "
        f"{res['backend']} [{res['embed_model']} d={res['embed_dim']}] -> {res['db']}"
        + _excluded_note(res)
        + (f"\nKEPT the old label on {len(res['refused_downgrades'])} note(s) "
           "lowered outside the audit chain (triage via `brain verify-audit "
           "--check-content` or rewrite through `brain write`)"
           if res.get("refused_downgrades") else ""),
        args.json,
    )
    return 0


def _run_warmup(args, ctx) -> int:
    core = ctx.core
    if getattr(args, "progress", False):
        os.environ["BRAIN_PROGRESS"] = "1"
    try:
        res = core.warmup(json_mode=args.json)
    except Exception as exc:  # H-4: no raw tracebacks from maintenance cmds  # noqa: BLE001 — prints the warmup error and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"warmup failed ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    _emit(
        res
        if args.json
        else (
            f"embedder {res['model_id']} already cached "
            if res["already_cached"]
            else f"downloaded embedder {res['model_id']} "
        )
        + f"({res['elapsed_s']}s). Run `brain sync` to apply it to the index "
        + "if `brain status` shows embedder: pending.",
        args.json,
    )
    return 0


def _run_sync(args, ctx) -> int:
    core = ctx.core
    if getattr(args, "progress", False):
        os.environ["BRAIN_PROGRESS"] = "1"
    try:
        res = core.sync(
            drain=not args.no_drain, publish=args.publish, json_mode=args.json
        )
    except Exception as exc:  # H-4  # noqa: BLE001 — prints the sync error and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"sync failed ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    # C8: sync's "ingest" sub-report carries the identical promoted-note
    # list (with real classifications) that `brain ingest --json` already
    # routes through the egress gate — sync --json printed it RAW, a
    # second content-returning surface bypassing the single chokepoint.
    ingest_res = res.get("ingest") or {}
    if ingest_res.get("processed"):
        surfaced, egress_report = _filter_dicts(
            ingest_res["processed"], cls.DEFAULT_MAX_TIER
        )
        ingest_res["processed"] = surfaced
        ingest_res["egress"] = egress_report
    # E4: "duplicates" carries `existing_id` — a real note id (of a note
    # that may sit above the max tier) — so it is exactly as much a
    # content-returning surface as "processed" and must go through the
    # same gate, not leak raw.
    if ingest_res.get("duplicates"):
        from .ingest_storage import _protected_existing_classification

        gated_dups = [
            {
                **entry,
                "classification": _protected_existing_classification(
                    core,
                    str(entry.get("existing_id") or ""),
                    claimed_tier=entry.get("classification"),
                ),
            }
            for entry in ingest_res["duplicates"]
        ]
        dup_surfaced, dup_egress = _filter_dicts(
            gated_dups, cls.DEFAULT_MAX_TIER
        )
        ingest_res["duplicates"] = dup_surfaced
        ingest_res["duplicates_egress"] = dup_egress
    if args.json:
        _emit(res, True)
    else:
        d = res.get("drain", {})
        snap = res.get("snapshot")
        tail = f"; snapshot gen {snap['generation']}" if snap else ""
        reb = res.get("rebased", 0)
        reb_note = (
            f"; vault root changed — rebased {reb} path(s), no re-embed" if reb else ""
        )
        refused = res.get("refused_downgrades") or []
        refused_note = (
            f"\nREFUSED {len(refused)} unexplained classification downgrade(s) "
            "(index unchanged; triage via `brain verify-audit --check-content` "
            "or rewrite through `brain write`)"
            if refused else ""
        )
        _emit(
            None,
            False,
            f"sync [{res['mode']}]: +{res.get('added', 0)} ~{res.get('updated', 0)} "
            f"-{res.get('deleted', 0)} ={res.get('unchanged', 0)} "
            f"({res['chunks']} chunks); drained {d.get('promoted', 0)} "
            f"(skipped {d.get('skipped', 0)})" + reb_note + tail + _excluded_note(res)
            + refused_note,
        )
    return 0


def _run_snapshot(args, ctx) -> int:
    core = ctx.core
    try:
        res = core.publish_snapshot(args.dest)
    except Exception as exc:  # H-4  # noqa: BLE001 — prints the snapshot error and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"snapshot failed ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    _emit(
        res
        if args.json
        else f"published snapshot gen {res['generation']} "
        f"({res['notes']} notes, {res['chunks']} chunks) -> {res['snapshot_db']}",
        args.json,
    )
    return 0


def _run_restore_index(args, ctx) -> int:
    core = ctx.core
    try:
        res = core.restore_index_from_snapshot(force=args.force, dry_run=args.dry_run)
    except Exception as exc:  # H-4  # noqa: BLE001 — prints the restore-index error and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"restore-index failed ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    if args.json:
        _emit(res, True)
    elif res.get("dry_run"):
        _emit(
            f"[dry-run] would restore {res['snapshot_notes']} notes from the snapshot "
            f"(live index now: {res['live_notes_before']}) — nothing written",
            False,
        )
    else:
        _emit(
            f"restored index from snapshot: {res['live_notes_after']} notes "
            f"(prior index backed up at {res['backup']})",
            False,
        )
    return 0


def _status_skew_lines(res, ver) -> list[str]:
    skew_lines: list[str] = []
    if ver.get("index_newer_than_binary"):
        skew_lines.append(
            f"  WARNING: index schema_version {ver.get('index_schema_version')} > "
            f"binary SCHEMA_VERSION {ver.get('binary_schema_version')} — "
            "index was built by a newer brain; update the engine "
            "(or run `brain sync --rebuild` to force a downgrade)"
        )
    if ver.get("snapshot_newer_than_binary"):
        skew_lines.append(
            f"  WARNING: snapshot schema_version {ver.get('snapshot_schema_version')} > "
            f"binary SCHEMA_VERSION {ver.get('binary_schema_version')} — "
            "snapshot is newer than this CLI; update the engine"
        )
    # LIVENESS (HARDENED:claude-2): an unanswered COS ingestion batch
    # is not an error anywhere — it just quietly re-kills the funnel
    # behind the one-open-batch backpressure. Say so out loud.
    live = (res.get("cos") or {}).get("batch_liveness") or {}
    if live.get("alert"):
        skew_lines.append(f"  WARNING: {live['alert_text']}")
    # R8 (2026-07-30 review): the JSON status and the morning brief both
    # carry `unstamped_batched`, but `brain status` — the primary human
    # diagnostic — printed nothing, so an operator read a healthy status
    # while EVERY candidate was being diverted for a missing stamp.
    if live.get("unstamped_batched"):
        skew_lines.append(
            f"  WARNING: {live['unstamped_batched']} COS candidate(s) sent to "
            f"the owner batch for a missing category/ruleset stamp — "
            f"pattern auto-capture {live.get('pattern_autocapture', 'suspended')}"
        )
    # INS-01: a run the host validator could not certify. Loud here
    # because run 59 skipped its whole self-eval and NOTHING noticed —
    # an instrument that only writes a log is the failure being fixed.
    if live.get("run_validity_text"):
        skew_lines.append(f"  WARNING: {live['run_validity_text']}")
    # STA-01: same treatment for a candidate the host could not
    # attribute to a VALID run — quarantined, never silently bound.
    if live.get("quarantine_text"):
        skew_lines.append(f"  WARNING: {live['quarantine_text']}")
    return skew_lines


def _deliverables_line(res) -> str:
    # DLV-03: the resolved deliverables shelf path, or its refusal — so
    # the folder is discoverable without reading docs.
    dlv = res.get("deliverables") or {}
    if dlv.get("path"):
        return f"deliverables shelf: {dlv['path']}"
    if dlv.get("refused"):
        return (
            f"deliverables shelf: REFUSED ({dlv.get('notify_key', '?')}) "
            f"— {dlv.get('reason', '?')}"
        )
    return f"deliverables shelf: {dlv.get('error', 'unknown')}"


def _run_status(args, ctx) -> int:
    core = ctx.core
    res = core.status(args.snapshot_dest)
    if args.json:
        _emit(res, True)
    else:
        ix, sn, ver = (
            res.get("index", {}),
            res.get("snapshot", {}),
            res.get("version", {}),
        )
        emb = res.get("embedder", {})
        emb_line = f"embedder: {emb.get('state', '?')} [{emb.get('model_id', '?')}]"
        if emb.get("state") == "pending":
            hint = emb.get("download_size_hint")
            emb_line += (
                " — run `brain warmup`"
                + (f" ({hint} download)" if hint else "")
                + " then `brain sync` for real semantic search"
            )
        skew_lines = _status_skew_lines(res, ver)
        deliverables_line = _deliverables_line(res)
        _emit(
            None,
            False,
            f"brain {ver.get('package_version', '?')}\n"
            f"index: {ix.get('notes', '?')} notes / {ix.get('chunks', '?')} chunks "
            f"[{ix.get('embed_model', '?')} d={ix.get('embed_dim', '?')}]\n"
            f"{emb_line}\n"
            f"snapshot: {sn.get('snapshot', '?')} "
            + (
                f"gen {sn.get('generation')} age {sn.get('age_human')}"
                if sn.get("snapshot") == "present"
                else ""
            )
            + ("\n" + "\n".join(skew_lines) if skew_lines else "")
            + f"\n{deliverables_line}"
            + (f"\nWARNING: {res['care_warning']}" if res.get("care_warning") else ""),
        )
    return 0


def _run_project(args, ctx) -> int:
    core = ctx.core
    from ..runtime.projection import project_workspace

    res = project_workspace(core.vault, args.dest, max_tier=args.max_tier).to_dict()
    _emit(
        res
        if args.json
        else f"projected {res['copied']} notes (<= {res['max_tier']}) to {res['dest']}; "
        f"excluded {res['excluded']} ({res['excluded_unlabelled']} unlabelled); "
        f"refused {res['excluded_unsafe_note']} unsafe note(s)",
        args.json,
    )
    return 0


def _run_authorize_original(args, ctx) -> int:
    """Decide whether ONE archived original may be disclosed, and record it.

    Prints nothing about the file until :func:`brain.cli_cmds.originals_resolve.authorize`
    has confirmed its authorisation record reached disk — the path and the
    resolved tier ARE the released decision here, so they are what the record
    gates. A refusal (unresolvable, orphaned, unlabelled owner, owners
    disagreeing on letter case, unrecorded) exits 1 and names the
    machine-readable reason — and names the caller's OWN reference in its
    detail, never the resolved path, because a refusal precedes any record.
    """
    from .originals_resolve import AUTHORIZE_CMD, DisclosureRefused, authorize

    try:
        auth = authorize(ctx.core.vault, args.path, role=ctx.role)
    except DisclosureRefused as exc:
        _emit(
            {"authorized": False, "reason": exc.reason, "detail": exc.detail}
            if args.json
            else f"refused ({exc.reason}): {exc.detail}",
            args.json,
        )
        return 1
    res = auth.resolution
    if args.json:
        _emit(auth.to_dict(), True)
    else:
        owners = ", ".join(f"{o.id} [{o.classification}]" for o in res.owners)
        _emit(
            None,
            False,
            f"authorized: {res.rel}\n"
            f"  tier:    {res.tier} (maximum over {len(res.owners)} owning note(s): {owners})\n"
            f"  record:  {auth.outcome} as {AUTHORIZE_CMD} — this AUTHORISES a disclosure, "
            "it does not perform one\n"
            f"  ceiling: {auth.ceiling_case}\n"
            "  disclosure: this decision is NOT a licence to send the file anywhere. "
            "The resolved tier says what the document IS, never where it may go — "
            "`docs/harness-allowlist.json` caps a PENDING harness at a "
            "sensitive-tier-free projection, and `brain project` copies NOTES only, "
            "never files out of raw/originals/",
        )
    return 0


_HANDLERS = {
    "authorize-original": _run_authorize_original,
    "draft-capture": _run_draft_capture,
    "rebuild": _run_rebuild,
    "warmup": _run_warmup,
    "sync": _run_sync,
    "snapshot": _run_snapshot,
    "restore-index": _run_restore_index,
    "status": _run_status,
    "project": _run_project,
}

COMMANDS = tuple(_HANDLERS)


def run(args, ctx) -> int:
    return _HANDLERS[args.cmd](args, ctx)
