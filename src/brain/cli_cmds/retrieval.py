"""Execute ranked retrieval commands."""

from __future__ import annotations

import os
import sys
import time

from . import _common as shared
from ..core._retrieval_ops import project_variant_summary, variant_coverage_limit
from ..retrieval import search_deadline
from ..retrieval.decision_support import (
    CompactDossierTooLarge,
    finalize_dossier as _finalize_dossier,
)

_emit = shared._emit
_filter_dicts = shared._filter_dicts
_freshness_block = shared._freshness_block
_egress_footer = shared._egress_footer
_concealment_notice = shared._concealment_notice
_header_line = shared._header_line
_own_mark = shared._own_mark
_variant_block = shared._variant_block
_render_variant_block = shared._render_variant_block
_render_explain_hit = shared._render_explain_hit
_render_diagnose = shared._render_diagnose
_capture_rerank_metadata = shared._capture_rerank_metadata


def _care_warning(payload, ctx) -> str:
    """Add ``care_warning`` to a JSON reply, and return the text line, only
    when background care is known to have stopped; otherwise change nothing."""
    from ..alerts.care import stopped_warning

    warning = stopped_warning(ctx.core.vault, role=ctx.role)
    if not warning:
        return ""
    payload["care_warning"] = warning
    return f"WARNING: {warning}\n"


def _search_hits(args, core, capture_enabled: bool):
    """Run the selected single-query or fan-out ranking primitive."""
    trace = None
    fanout = None
    # RET-05: the ORIGINAL query is always variant 0 — every identity and
    # create-safety guarantee is anchored to it (see core.search_multi).
    # With no --variant this branch is not taken at all, so the single-query
    # ranking is untouched, byte for byte.
    variants = [args.query] + list(getattr(args, "variant", None) or [])
    if len(variants) > 1:
        fan_hits, fanout = core.search_multi(
            variants,
            k=args.k,
            rerank=args.rerank,
            rerank_top=args.rerank_top,
            rrf_k=args.rrf_k,
            rerank_gate=args.rerank_gate,
            rerank_fused=args.rerank_fused,
            return_trace=True,
            include_retired=getattr(args, "include_retired", False),
        )
        hits = [hit.to_dict() for hit in fan_hits]
    elif args.explain or capture_enabled:
        trace_hits, trace = core.hybrid_search_with_trace(
            args.query,
            k=args.k,
            rerank=args.rerank,
            rerank_top=args.rerank_top,
            rrf_k=args.rrf_k,
            rerank_gate=args.rerank_gate,
            include_retired=getattr(args, "include_retired", False),
        )
        hits = [hit.to_dict() for hit in trace_hits]
    else:
        hits = [
            h.to_dict()
            for h in core.hybrid_search(
                args.query,
                k=args.k,
                rerank=args.rerank,
                rerank_top=args.rerank_top,
                rrf_k=args.rrf_k,
                rerank_gate=args.rerank_gate,
                include_retired=getattr(args, "include_retired", False),
            )
        ]
    return hits, trace, fanout


def _annotate_explain(
    args, trace, surfaced: list[dict], redacted_ids: set[str]
) -> None:
    """Attach post-egress ranking attribution to visible results."""
    if not args.explain or trace is None:
        return
    for final_rank, hit in enumerate(surfaced, start=1):
        hit["explain"] = trace.explain_for_id(
            hit["id"],
            final_rank,
            redact_identity=hit["id"] in redacted_ids,
        )


def _search_payload(args, trace, fanout, surfaced: list[dict], report: dict) -> dict:
    """Build the post-egress search response payload."""
    if args.explain and trace is not None:
        payload = {
            "query": args.query,
            "ranking": {
                "rrf_k": trace.rrf_k,
                "exact_leg_enabled": trace.exact_leg_enabled,
                "rerank_requested": trace.rerank_requested,
                "rerank_applied": trace.rerank_applied,
                "rerank_gate": trace.rerank_gate,
                "family_collapse": trace.family_collapse,
                # How many candidates the retirement filter removed.
                # Without it a caller cannot tell "the filter fired and
                # found nothing to hide" from "the filter never ran".
                "retired_excluded": len(trace.retired_hidden),
            },
            "results": surfaced,
            "candidate_digest": trace.compact_digest({hit["id"] for hit in surfaced}),
            "egress": report,
        }
    else:
        payload = {
            "query": args.query,
            "rerank": args.rerank,
            "results": surfaced,
            "egress": report,
        }
    if fanout is not None:
        payload["variants"] = _variant_block(
            fanout,
            {hit["id"] for hit in surfaced},
            explain=args.explain,
        )
    return payload


def _capture_search(
    args,
    ctx,
    querylog,
    capture_started,
    trace,
    fanout,
    surfaced: list[dict],
    redacted_ids: set[str],
) -> None:
    """Append the bounded post-egress query record when capture is enabled."""
    if capture_started is None or fanout is not None:
        return
    capture_top, capture_digest = querylog.projection_from_gated(
        surfaced,
        trace=trace,
        redacted_ids=redacted_ids,
    )
    querylog.capture_post_egress(
        vault=ctx.core.vault,
        role=ctx.role,
        index=ctx.core.index,
        query=args.query,
        mode=args.cmd,
        k=args.k,
        rrf_k=args.rrf_k,
        exact_leg_enabled=bool(getattr(trace, "exact_leg_enabled", False)),
        rerank=_capture_rerank_metadata(ctx.core, trace, args),
        latency_ms=(time.perf_counter() - capture_started) * 1000,
        top=capture_top,
        candidate_digest=capture_digest,
        max_tier=args.max_tier,
    )


def _render_search(
    args,
    payload: dict,
    surfaced: list[dict],
    report: dict,
    fanout,
    notice: str | None,
    freshness: dict | None,
) -> str:
    """Render the human search response."""
    if args.explain and fanout is None:
        lines = [line for hit in surfaced for line in _render_explain_hit(hit)]
    else:
        lines = [
            f"[{hit['source']}] {hit['id']}  <{hit.get('type') or '?'}>"
            f"  ({hit['classification'] or 'UNLABELLED'}){_own_mark(hit)}"
            f"  {hit.get('date') or 'undated'}  "
            f"{hit['score'] if hit.get('score') is not None else 'redacted'}"
            f"{_header_line(hit)}"
            f"\n    {hit['snippet']}"
            + (f"\n{_concealment_notice(hit)}" if _concealment_notice(hit) else "")
            for hit in surfaced
        ]
    footer = _egress_footer(report)
    if fanout is not None:
        footer += "\n" + "\n".join(_render_variant_block(payload["variants"]))
    if notice:
        footer += f"\n-- {notice}"
    if freshness and freshness.get("hint"):
        footer += f"\n-- {freshness['hint']}"
    return "\n".join(lines + [footer]) if lines else footer


def _run_search(args, ctx) -> int:
    """Coordinate retrieval, egress, observability, and presentation."""
    from .. import querylog

    core = ctx.core
    # S02/CS-01: expose a cold hash-placeholder index as FTS-only rather than
    # letting an agent conclude the vault is thin.
    embedder_pending = core.embedder_pending()
    capture_enabled = querylog.capture_requested(ctx.role)
    capture_started = time.perf_counter() if capture_enabled else None
    with search_deadline.started() as deadline:
        hits, trace, fanout = _search_hits(args, core, capture_enabled)
    surfaced, report = _filter_dicts(hits, args.max_tier)
    # ADR-0008: identity ownership is computed before egress, but its
    # create/no-create conclusion must be finalized after the gate so a
    # withheld collision can only yield the conservative ``unknown`` enum.
    identity_redacted_ids = core.annotate_create_safety(
        args.query,
        surfaced,
        args.max_tier,
    )
    freshness = _freshness_block(core, surfaced, args.max_tier)
    notice = (
        "embedder pending — dense/semantic ranking is skipped (FTS-only "
        "results) until the real model is applied to this index; run "
        "`brain warmup` then `brain sync`."
        if embedder_pending
        else None
    )
    _annotate_explain(args, trace, surfaced, identity_redacted_ids)
    payload = _search_payload(args, trace, fanout, surfaced, report)
    if (hit := search_deadline.hit_report(deadline)) is not None:
        payload["deadline"] = hit
    _capture_search(
        args,
        ctx,
        querylog,
        capture_started,
        trace,
        fanout,
        surfaced,
        identity_redacted_ids,
    )
    warning = _care_warning(payload, ctx)
    if args.json:
        if freshness:
            payload["freshness"] = freshness
        if notice:
            payload["embedder_notice"] = notice
        _emit(payload, True)
    else:
        _emit(
            None,
            False,
            warning
            + _render_search(
                args,
                payload,
                surfaced,
                report,
                fanout,
                notice,
                freshness,
            ),
        )
    return 0


def _run_diagnose(args, ctx) -> int:
    core = ctx.core
    # The trace-returning call executes the same production candidate cut,
    # scoring, suppression and reranking as search.  Only after that work
    # is complete do we inspect the requested target out of band.
    trace_hits, trace = core.hybrid_search_with_trace(
        args.query,
        k=args.k,
        rerank=args.rerank,
        rerank_top=args.rerank_top,
        rrf_k=args.rrf_k,
    )
    hits = [hit.to_dict() for hit in trace_hits]
    surfaced, report = _filter_dicts(hits, args.max_tier)
    core.annotate_create_safety(args.query, surfaced, args.max_tier)
    final_ranks = {hit["id"]: rank for rank, hit in enumerate(surfaced, start=1)}
    diagnosis = core.diagnose_target(
        args.query,
        args.target,
        max_tier=args.max_tier,
        trace=trace,
        final_rank=final_ranks.get(args.target),
    )
    if args.json:
        payload = {**diagnosis, "egress": report}
        # The strict withheld response intentionally omits query/target
        # metadata beyond the public sentinel and aggregate gate count.
        if diagnosis.get("verdict") != "withheld":
            payload = {"query": args.query, **payload}
        _emit(payload, True)
    else:
        _emit(None, False, _render_diagnose(diagnosis, report))
    return 0


def _render_tensions(lines: list[str], h: dict) -> None:
    for x in h.get("tensions", []):
        ident = x.get("identity", "")
        caveat = (
            " [identity: %s — title/calendar-derived, weigh accordingly]" % ident
            if ident and ident not in ("content-verified", "filename")
            else ""
        )
        if x.get("review_eligible") is False:
            rel = x.get("relation") or "held"
            lines.append(
                f"    -- newer source ({rel}, held): "
                f"{x['id']} ({x['date']}){_own_mark(x)}{caveat}"
            )
        else:
            lines.append(
                f"    !! newer source post-dates this decision: "
                f"{x['id']} ({x['date']}){_own_mark(x)}{caveat} — report the tension, "
                f"never promote the proposal"
            )
        if _concealment_notice(x):
            lines.append(_concealment_notice(x))


def _render_comparison(lines: list[str], comp: dict | None) -> None:
    if not isinstance(comp, dict):
        return
    lines.append(f"== version comparison ({comp.get('status', 'unknown')}) ==")
    if comp.get("summary"):
        lines.append(f"  {comp['summary']}")
    elif comp.get("message"):
        lines.append(f"  {comp['message']}")
    for c in comp.get("citations") or []:
        prov = f" [provenance: {c['authoring_provenance']}]" if c.get("authoring_provenance") == "sandbox_untrusted" else ""
        lines.append(
            f"  cite: {c['id']} ({c.get('date') or 'undated'}, {c.get('classification') or '?'}){prov}"
        )
    for d in comp.get("differences") or []:
        mark = "-" if d.get("kind") == "removed" else "+"
        lines.append(f"    {mark} {d.get('text', '')}")
    for w in comp.get("warnings") or []:
        lines.append(f"  warning: {w}")
    if comp.get("truncated"):
        lines.append("  -- comparison diff truncated")
    if comp.get("next_action"):
        lines.append(f"  next: {comp['next_action']}")


def _render_compact_notes(lines: list[str], summary: dict | None) -> None:
    if not isinstance(summary, dict):
        return
    cov = summary.get("coverage_limit")
    if isinstance(cov, dict) and cov.get("warning"):
        lines.append(f"WARNING: {cov['warning']}")
    for w in summary.get("safety_warnings") or []:
        lines.append(f"SAFETY: {w}")
    if summary.get("next_action"):
        lines.append(f"next: {summary['next_action']}")


def _render_dossier(
    decisions, sources, res, report, freshness,
    *, unconfirmed=None, outcome=None, comparison=None, decision_summary=None,
) -> str:
    """The human dossier: decision layer, its tensions, then the sources.

    Split out of ``_run_dossier`` for the function-length ratchet when the
    concealment notice landed here (B4, 2026-09-04): ``dossier`` is the
    command AGENTS.md sends a reader to for decision-state questions and it
    printed nothing about hidden text. The notice is the ONE shared renderer,
    so every human surface says the same words.
    """
    lines: list[str] = []
    if outcome and outcome.get("status") != "supported":
        lines.append(f"== outcome: {outcome['status']} ({outcome.get('reason', '')}) ==")
        if outcome.get("hint"):
            lines.append(f"  {outcome['hint']}")
    lines.append(f"== decision layer ({len(decisions)}) ==")
    for h in decisions:
        prov = (
            " [provenance: sandbox_untrusted]"
            if h.get("authoring_provenance") == "sandbox_untrusted"
            else ""
        )
        lines.append(
            f"  {h['id']}  ({h['classification']}){_own_mark(h)}{prov}  {h.get('date') or 'undated'}"
        )
        if _concealment_notice(h):
            lines.append(_concealment_notice(h))
        _render_tensions(lines, h)
    if unconfirmed:
        lines.append(f"== unconfirmed decision candidates ({len(unconfirmed)}) ==")
        for h in unconfirmed:
            reason = h.get("support_reason") or "unconfirmed"
            title = f"  {h['title']}" if h.get("title") else ""
            lines.append(
                f"  {h['id']}  ({h['classification']}){_own_mark(h)}  "
                f"{h.get('date') or 'undated'}{title}  [{reason}]"
            )
            if _concealment_notice(h):
                lines.append(_concealment_notice(h))
            _render_tensions(lines, h)
    lines.append(f"== sources under consideration ({len(sources)}) ==")
    for h in sources:
        lines.append(
            f"  {h['id']}  <{h.get('type') or '?'}>{_own_mark(h)}  {h.get('date') or 'undated'}"
        )
        if _concealment_notice(h):
            lines.append(_concealment_notice(h))
    _render_comparison(lines, comparison)
    _render_compact_notes(lines, decision_summary)
    if res["retired_excluded"]:
        lines.append(f"-- {res['retired_excluded']} retired version(s) excluded")
    footer = _egress_footer(report)
    if freshness and freshness.get("hint"):
        footer += f"\n-- {freshness['hint']}"
    return "\n".join(lines + [footer])


def _run_dossier(args, ctx) -> int:
    core = ctx.core
    role = ctx.role
    from .. import querylog

    capture_enabled = querylog.capture_requested(role)
    capture_started = time.perf_counter() if capture_enabled else None
    compact = bool(getattr(args, "compact", False))
    variants = [v for v in (getattr(args, "variant", None) or []) if str(v or "").strip()]
    compare_ids = getattr(args, "compare", None)
    try:
        res = core.dossier(
            args.query,
            k=args.k,
            grade_support=False,
            variants=variants or None,
            compare_ids=compare_ids,
        )
    except TypeError:
        res = core.dossier(args.query, k=args.k)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    fanout = res.get("_fanout") if isinstance(res, dict) else None
    variants_summary = project_variant_summary(fanout) if isinstance(fanout, dict) else None
    coverage_limit = variant_coverage_limit(variants_summary)
    try:
        payload = _finalize_dossier(
            core,
            args.query,
            res,
            max_tier=args.max_tier,
            gate_fn=_filter_dicts,
            k=args.k,
            include_egress_hint=True,
            suppress_elevation_hint=shared._SUPPRESS_ELEVATION_HINT,
            surface="cli",
            compact=compact,
            variants_summary=variants_summary,
            coverage_limit=coverage_limit,
        )
    except CompactDossierTooLarge as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    decisions = payload["decisions"]
    unconfirmed = payload.get("unconfirmed_decisions", [])
    sources = payload["sources"]
    report = payload["egress"]
    freshness = _freshness_block(core, decisions + unconfirmed + sources, args.max_tier)
    if freshness:
        payload["freshness"] = freshness
    if capture_enabled and capture_started is not None:
        # A dossier composes hybrid candidates with a targeted decision
        # probe, so it has no one production trace to expose.  The shared
        # serializer still produces the bounded S03-compatible final-list
        # digest from its gated decision/source response.
        capture_top, capture_digest = querylog.projection_from_gated(
            decisions + unconfirmed + sources,
        )
        querylog.capture_post_egress(
            vault=core.vault,
            role=role,
            index=core.index,
            query=args.query,
            mode="dossier",
            k=args.k,
            rrf_k=60,
            exact_leg_enabled=os.environ.get("BRAIN_EXACT_LEG_ENABLED", "1")
            .strip()
            .lower()
            not in {"0", "false", "no", "off"},
            rerank={"requested": False, "applied": False, "model": None, "top_n": 0},
            latency_ms=(time.perf_counter() - capture_started) * 1000,
            top=capture_top,
            candidate_digest=capture_digest,
            max_tier=args.max_tier,
        )
    warning = _care_warning(payload, ctx)
    if args.json:
        _emit(payload, True)
    else:
        _emit(
            None,
            False,
            warning + _render_dossier(
                decisions, sources, res, report, freshness,
                unconfirmed=unconfirmed, outcome=payload.get("outcome"),
                comparison=payload.get("comparison"),
                decision_summary=payload.get("decision_summary"),
            ),
        )
    return 0


def _run_grep(args, ctx) -> int:
    core = ctx.core
    # Drop above-ceiling notes BEFORE matching (broker parity, 2026-09-01):
    # the withheld count was an oracle over content the caller may not read.
    items = core.grep(args.pattern, k=args.k, regex=args.regex, max_tier=args.max_tier,
                      include_retired=getattr(args, "include_retired", False))
    surfaced, report = _filter_dicts(items, args.max_tier)
    if args.json:
        _emit({"pattern": args.pattern, "results": surfaced, "egress": report}, True)
    else:
        lines = [
            f"{h['id']} ({h['classification'] or 'UNLABELLED'}) "
            f"x{h['match_count']}{_own_mark(h)}"
            + (" RETIRED" if str(h.get("is_latest_version", "")).lower() == "false" else "")
            + f"{_header_line(h)}\n    {h['snippet']}"
            + (f"\n{_concealment_notice(h)}" if _concealment_notice(h) else "")
            for h in surfaced
        ]
        footer = _egress_footer(report)
        _emit(None, False, "\n".join(lines + [footer]) if lines else footer)
    return 0


def _run_bases_query(args, ctx) -> int:
    core = ctx.core
    filters: dict[str, str] = {}
    for clause in args.where:
        if "=" in clause:
            key, val = clause.split("=", 1)
            filters[key.strip()] = val.strip()
    items = core.bases_query(
        filters, k=args.k, latest_only=args.latest_only, as_of=args.as_of
    )
    surfaced, report = _filter_dicts(items, args.max_tier)
    if args.json:
        _emit({"filters": filters, "results": surfaced, "egress": report}, True)
    else:
        lines = [
            f"{h['id']}  type={h.get('type', '?')}  ({h['classification'] or 'UNLABELLED'}){_own_mark(h)}"
            + (f"\n{_concealment_notice(h)}" if _concealment_notice(h) else "")
            for h in surfaced
        ]
        footer = _egress_footer(report)
        _emit(None, False, "\n".join(lines + [footer]) if lines else footer)
    return 0


_HANDLERS = {
    "search": _run_search,
    "hybrid-search": _run_search,
    "diagnose": _run_diagnose,
    "dossier": _run_dossier,
    "grep": _run_grep,
    "bases-query": _run_bases_query,
}

COMMANDS = tuple(_HANDLERS)


def run(args, ctx) -> int:
    return _HANDLERS[args.cmd](args, ctx)
