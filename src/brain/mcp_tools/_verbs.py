"""Implement MCP read-verb bodies."""
from __future__ import annotations

import os
import sqlite3
import time
from typing import Any

from .. import classification as cls
from .. import egress
from .. import querylog
from ..core._retrieval_ops import project_variant_summary, variant_coverage_limit
from ..retrieval import search_deadline
from ..retrieval.decision_support import (
    COMPACT_DOSSIER_LIMIT_BYTES,
    finalize_dossier as _finalize_dossier,
)
from ..retrieval.rerank import RERANK_TOP_DEFAULT, rerank_enabled


EGRESS_CEILING_ENV_VAR = "BRAIN_MAX_EGRESS_TIER"
# The ceiling for the HOST MCP transport is the full vault (owner ruling
# 2026-08-17). `brain-mcp` runs on the host, as the owner, over a
# single-owner vault — the same trust context the CLI already resolves in
# full since 2026-07-10. Borrowing the VM leg's conservative tier here was
# measured starvation: Confidential/Restricted notes are where a curated
# vault keeps its substance, so Desktop and Cowork's MCP-on-host path saw
# only scraps. An operator narrows it back with $BRAIN_MAX_EGRESS_TIER; the
# clamp below still binds whatever that resolves to.
DEFAULT_EGRESS_CEILING_TIER = cls.HOST_MCP_DEFAULT_MAX_TIER
#: The verbs the untrusted VM leg may dispatch through the broker. It grows
#: ONLY with verbs the s01 survey classifies `add_read` — a verb `cli.VM_ALLOWED`
#: already trusts that leg with over the CLI (`vault_languages` predates this
#: rule and is MCP-only: no such verb exists in `cli.py`, so it is not in
#: `cli.VM_ALLOWED`, and the survey lists it under `mcp_registered_tools`
#: rather than scoring it as a CLI verb).
#: The 28 `host_only_never` verbs
#: (`write`, `rebuild`, `maintain`, `ingest`, `verify-audit`, `sync`, `snapshot`,
#: `anchor`, …) must never be admitted here to close a "gap": that inverts the
#: trust split the closed-stacks plan exists to build. See
#: docs/operations/cowork-skill-verb-survey.json.
#:
#: This is the READ set specifically. A future write-adjacent verb (s04's
#: capture is a quasi-write) gets its own set and its own gate — see
#: :data:`brain.mcp_adapter.WRITE_TOOLS` — never a quiet admission here.
#:
#: ``alerts``/``exceptions``/``inbox`` (S03, DESK-03) are reads too, but of
#: HOUSEKEEPING status, never of note bodies — they carry no ``max_tier`` and
#: are already CLI ``VM_ALLOWED`` (``alerts``, ``exceptions``) or deliberately
#: NOT a CLI verb at all (``inbox`` is MCP-only, an alias of ``exceptions`` —
#: see :func:`dispatch_exceptions`).
VM_READ_ALIASES = frozenset(
    {"search", "hybrid-search", "hybrid_search", "get", "read", "recent",
     "bases-query", "bases_query", "dossier", "vault_languages",
     "vault-languages", "grep", "graph-expand", "graph_expand", "diagnose",
     "alerts", "exceptions", "inbox", "evidence_view"}
)

#: The WRITE-adjacent verbs the VM leg may dispatch. ``capture`` (S04,
#: DESK-04) is the first member — a quasi-write (AGENTS.md §5), so it belongs
#: HERE, never quietly inside :data:`VM_READ_ALIASES`. The role gate in
#: ``mcp_adapter.dispatch`` BRANCHES on this set before it consults
#: :data:`VM_READ_ALIASES` — membership here takes the write branch, defined
#: in :mod:`brain.mcp_tools._capture_verbs` (host-side staging, the untrusted-author
#: sanitisation already shared with ``brain write --untrusted-author``, and a
#: distinct write-shaped read-log ``cmd`` prefix, ``mcp:capture``). So
#: admitting a write-adjacent verb is one explicit line in one obvious place
#: and every assertion about what is a READ stays true for everything else.
VM_WRITE_ALIASES: frozenset[str] = frozenset({"capture"})


def _egress_ceiling_tier() -> str:
    """The operator-configured hard ceiling for MCP egress.

    UNSET means the shipped default: the full vault, same as the host CLI
    (owner ruling 2026-08-17). A SET-BUT-UNRECOGNISED value is different and
    stays fail-CLOSED at the conservative tier: the only reason to set this
    var is to NARROW the gate, so a typo must never silently hand back more
    than the operator asked for — which is exactly what falling back to the
    permissive default would do."""
    raw = os.environ.get(EGRESS_CEILING_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_EGRESS_CEILING_TIER
    return raw if raw in cls.RANK else cls.VM_DEFAULT_MAX_TIER


def _clamp_max_tier(requested_tier: str) -> str:
    """Clamp a valid request to the configured MCP ceiling."""
    requested = requested_tier.strip()
    if requested not in cls.RANK:
        return requested_tier
    ceiling_rank = cls.RANK[_egress_ceiling_tier()]
    clamped_rank = min(cls.RANK[requested], ceiling_rank)
    return cls.TIERS[clamped_rank]


def _filtered(
    items: list[dict[str, Any]], max_tier: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Apply the shared egress gate to MCP-visible rows."""
    return egress.apply_gate(items, max_tier)


def _variant_queries(args: dict[str, Any]) -> list[str]:
    """Return the original query plus non-empty caller-supplied variants."""
    raw = args.get("variants") or []
    if isinstance(raw, str):
        raw = [raw]
    query = str(args.get("query", "") or "")
    extras = [text for item in raw if (text := str(item or "")) and text.strip()]
    if not extras:
        return [query] if query.strip() else []
    return [query, *extras] if query.strip() else extras


def _capture_rerank_metadata(
    core: Any, trace: Any | None, *, requested: bool, rerank_top: int,
) -> dict[str, Any]:
    """Record the ranking mode used by the MCP search body."""
    applied = bool(getattr(trace, "rerank_applied", False))
    model = None
    if applied:
        cache = getattr(getattr(core, "index", None), "_reranker_cache", None)
        if isinstance(cache, tuple) and len(cache) == 2:
            model = getattr(cache[1], "model_id", None) or cache[0]
    return {
        "requested": requested,
        "applied": applied,
        "model": str(model) if model else None,
        "top_n": rerank_top if applied else 0,
    }


def _add_care_warning(output: dict[str, Any], core: Any) -> None:
    """``care_warning`` only when background care is known to have stopped;
    absent otherwise. The check never raises, so the reply stays as it was."""
    from ..alerts.care import stopped_warning

    warning = stopped_warning(getattr(core, "vault", None),
                              role=getattr(core, "role", "host"))
    if warning:
        output["care_warning"] = warning


def dispatch_search(
    tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Run the MCP search body, including gated capture projection."""
    role = getattr(core, "role", "host")
    capture_enabled = querylog.capture_requested(role)
    started = time.perf_counter() if capture_enabled else None
    trace = None
    fanout: dict[str, Any] | None = None
    use_rerank = rerank_enabled()
    rerank_top = RERANK_TOP_DEFAULT
    variants = _variant_queries(args)
    include_retired = bool(args.get("include_retired", False))
    with search_deadline.started() as deadline:
        if len(variants) > 1:
            fan_hits, fanout = core.search_multi(
                variants,
                k=int(args.get("k", 10)),
                rerank=use_rerank,
                rerank_top=rerank_top,
                return_trace=True,
                include_retired=include_retired,
            )
            hits = [hit.to_dict() for hit in fan_hits]
        elif capture_enabled:
            trace_hits, trace = core.hybrid_search_with_trace(
                str(args["query"]),
                k=int(args.get("k", 10)),
                rerank=use_rerank,
                rerank_top=rerank_top,
                include_retired=include_retired,
            )
            hits = [hit.to_dict() for hit in trace_hits]
        else:
            hits = [
                hit.to_dict()
                for hit in core.hybrid_search(
                    str(args["query"]),
                    k=int(args.get("k", 10)),
                    rerank=use_rerank,
                    rerank_top=rerank_top,
                    include_retired=include_retired,
                )
            ]
    surfaced, report = _filtered(hits, max_tier)
    redacted_ids = core.annotate_create_safety(
        str(args["query"]), surfaced, max_tier,
    )
    output: dict[str, Any] = {"results": surfaced, "egress": report}
    if (hit := search_deadline.hit_report(deadline)) is not None:
        output["deadline"] = hit
    if fanout is not None:
        output["variants"] = project_variant_summary(
            fanout, include_mcp_compat=True,
        )
    _add_care_warning(output, core)
    dates = [hit.get("date", "") for hit in surfaced if hit.get("date")]
    if dates:
        try:
            freshness = core.source_freshness(max(dates), max_tier)
        except Exception:  # noqa: BLE001 — freshness must never break search
            freshness = None
        if freshness and freshness.get("newer_count", 0) > 0:
            freshness["hint"] = (
                f"{freshness['newer_count']} note(s)/source(s) are newer than your "
                f"newest hit ({freshness['newest_hit_date']}; vault newest "
                f"{freshness['vault_newest']}) — for 'latest/current' questions, "
                f"probe past these hits (recent, bases_query latest_only=True, "
                f"or a narrower search) before treating this as current."
            )
        if freshness:
            output["freshness"] = freshness
    if capture_enabled and started is not None:
        capture_top, capture_digest = querylog.projection_from_gated(
            surfaced, trace=trace, redacted_ids=redacted_ids,
        )
        querylog.capture_post_egress(
            vault=core.vault,
            role=role,
            index=core.index,
            query=str(args["query"]),
            mode=tool,
            k=int(args.get("k", 10)),
            rrf_k=60,
            exact_leg_enabled=bool(getattr(trace, "exact_leg_enabled", False)),
            rerank=_capture_rerank_metadata(
                core, trace, requested=use_rerank, rerank_top=rerank_top,
            ),
            latency_ms=(time.perf_counter() - started) * 1000,
            top=capture_top,
            candidate_digest=capture_digest,
            max_tier=max_tier,
        )
    return output


def dispatch_note(
    _tool: str, args: dict[str, Any], *, core: Any, max_tier: str,
) -> dict[str, Any]:
    """Run the MCP get/read body.

    A null result carries the SAME ``egress`` report whether the id is absent or
    sits above the caller's ceiling (until 2026-08-30 it differed, 1/1 vs 0/0 --
    the S01 existence oracle). The gate still sees the withheld note and the
    host read record still counts it; only the caller-visible report is
    normalised. ``bases_query`` keeps its engine-wide counter (recorded, not
    changed: survey ``s02_update.adversarial_review_2026_08_28``).
    """
    note = core.get(str(args["id"]))
    surfaced, report = _filtered([note] if note else [], max_tier)
    if not surfaced:  # not a second gate call -- that would tally twice
        report = cls.ClassificationFilter(max_tier=max_tier).redaction_report([])
    return {"result": surfaced[0] if surfaced else None, "egress": report}


def _clean_version_ref(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2].strip()
    if "|" in text:
        text = text.split("|", 1)[0].strip()
    if text.startswith("raw/"):
        text = text[4:].strip()
    return text


def _linked_version_ids(primary: dict[str, Any], core: Any) -> list[str]:
    primary_id = str(primary.get("id") or "")
    raw_fm = primary.get("frontmatter")
    fm: dict[str, Any] = raw_fm if isinstance(raw_fm, dict) else {}
    linked: list[str] = []
    for raw in (
        primary.get("superseded_by"),
        fm.get("superseded_by"),
        primary.get("previous_version"),
        fm.get("previous_version"),
        fm.get("replaces"),
    ):
        cleaned = _clean_version_ref(raw)
        if cleaned and cleaned != primary_id and cleaned not in linked:
            linked.append(cleaned)
    conn = getattr(getattr(core, "index", None), "conn", None)
    if conn is not None and primary_id:
        try:
            rows = conn.execute(
                "SELECT id FROM notes WHERE superseded_by = ? OR previous_version = ?",
                (primary_id, primary_id),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        for row in rows:
            other_id = str(row[0] or "").strip()
            if other_id and other_id != primary_id and other_id not in linked:
                linked.append(other_id)
    return linked


def _is_latest_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no", "off"}
    return True if value is None else bool(value)


def resolve_subject_versions(
    note_id: str, *, core: Any, max_tier: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
    """Gate the requested note and linked versions; return up to two visible versions.

    Never discloses hidden alternatives: if the primary note is above ``max_tier``
    or fewer than two versions are visible, the returned ``egress`` report is
    normalized so withheld linked versions cannot act as an existence oracle
    while the real egress tally still records the host SEC-06 audit row.
    """
    primary = core.get(note_id)
    if primary is None:
        _filtered([], max_tier)
        empty = cls.ClassificationFilter(max_tier=max_tier).redaction_report([])
        return None, [], empty

    candidates: list[dict[str, Any]] = [primary]
    for other_id in _linked_version_ids(primary, core):
        other = core.get(other_id)
        if other is not None:
            candidates.append(other)

    surfaced, _raw_report = _filtered(candidates, max_tier)
    by_id = {str(item.get("id") or ""): item for item in surfaced}
    primary_visible = by_id.get(str(primary.get("id") or ""))
    if primary_visible is None:
        empty = cls.ClassificationFilter(max_tier=max_tier).redaction_report([])
        return None, [], empty

    visible_others = [item for item in surfaced if item.get("id") != primary_visible.get("id")]
    if not visible_others:
        norm = cls.ClassificationFilter(max_tier=max_tier).redaction_report([primary_visible])
        return primary_visible, [primary_visible], norm

    visible_others.sort(
        key=lambda n: (
            not _is_latest_bool(n.get("is_latest_version", True)),
            str(n.get("updated") or ""),
            str(n.get("id") or ""),
        ),
    )
    pair = [primary_visible, visible_others[0]]
    pair.sort(
        key=lambda n: (
            not _is_latest_bool(n.get("is_latest_version", True)),
            str(n.get("id") or ""),
        ),
    )
    norm_pair = cls.ClassificationFilter(max_tier=max_tier).redaction_report(pair)
    return primary_visible, pair, norm_pair


def dispatch_recent(
    _tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Run the MCP recent body."""
    surfaced, report = _filtered(
        core.recent(
            limit=int(args.get("n", 10)),
            include_retired=bool(args.get("include_retired", False)),
        ),
        max_tier,
    )
    return {"results": surfaced, "egress": report}


def dispatch_dossier(
    _tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Run the MCP decision-state dossier body."""
    role = getattr(core, "role", "host")
    capture_enabled = querylog.capture_requested(role)
    started = time.perf_counter() if capture_enabled else None
    k = int(args.get("k", 12))
    compact = bool(args.get("compact", False))
    raw_variants = args.get("variants") or []
    if isinstance(raw_variants, str):
        raw_variants = [raw_variants]
    variants = [str(v).strip() for v in raw_variants if str(v or "").strip()]
    compare_ids = args.get("compare")
    if compare_ids is not None:
        if (
            not isinstance(compare_ids, (list, tuple))
            or len(compare_ids) != 2
            or not all(isinstance(x, str) and x.strip() for x in compare_ids)
        ):
            raise ValueError("compare requires exactly two non-empty note IDs.")
    try:
        result = core.dossier(
            str(args["query"]),
            k=k,
            grade_support=False,
            variants=variants or None,
            compare_ids=compare_ids,
        )
    except TypeError:
        result = core.dossier(str(args["query"]), k=k)
    fanout = result.get("_fanout") if isinstance(result, dict) else None
    variants_summary = (
        project_variant_summary(fanout, include_mcp_compat=True)
        if isinstance(fanout, dict)
        else None
    )
    coverage_limit = variant_coverage_limit(variants_summary)
    raw_limit = os.environ.get("BRAIN_MCP_MAX_RESPONSE_BYTES", "").strip()
    limit_bytes = COMPACT_DOSSIER_LIMIT_BYTES
    if raw_limit:
        try:
            limit_bytes = min(max(512, int(raw_limit)), COMPACT_DOSSIER_LIMIT_BYTES)
        except ValueError:
            pass
    output = _finalize_dossier(
        core,
        str(args["query"]),
        result,
        max_tier=max_tier,
        gate_fn=_filtered,
        k=k,
        include_egress_hint=False,
        suppress_elevation_hint=(role == "vm"),
        surface="mcp",
        compact=compact,
        variants_summary=variants_summary,
        coverage_limit=coverage_limit,
        compact_limit_bytes=limit_bytes,
    )
    decisions = output["decisions"]
    unconfirmed = output.get("unconfirmed_decisions", [])
    sources = output["sources"]
    _add_care_warning(output, core)
    if compact and output.get("care_warning") and isinstance(output.get("decision_summary"), dict):
        warn_text = str(output["care_warning"])
        warnings_list = output["decision_summary"].setdefault("safety_warnings", [])
        if warn_text not in warnings_list:
            warnings_list.append(warn_text)
    if capture_enabled and started is not None:
        capture_top, capture_digest = querylog.projection_from_gated(
            decisions + unconfirmed + sources,
        )
        querylog.capture_post_egress(
            vault=core.vault,
            role=role,
            index=core.index,
            query=str(args["query"]),
            mode="dossier",
            k=int(args.get("k", 12)),
            rrf_k=60,
            exact_leg_enabled=os.environ.get(
                "BRAIN_EXACT_LEG_ENABLED", "1",
            ).strip().lower() not in {"0", "false", "no", "off"},
            rerank={"requested": False, "applied": False, "model": None, "top_n": 0},
            latency_ms=(time.perf_counter() - started) * 1000,
            top=capture_top,
            candidate_digest=capture_digest,
            max_tier=max_tier,
        )
    return output


def dispatch_vault_languages(
    _tool: str, _args: dict[str, Any], *, core: Any, max_tier: str,
) -> dict[str, Any]:
    """Run the language-census body under the caller's ceiling.

    Until 2026-08-30 it returned the whole-index census at any ``max_tier`` and
    never called the gate, so it wrote no read record (S01 V-2). It now gates
    the note LIST (ids and tiers, no bodies), so the tally and the SEC-06 row
    are real. A ceiling that withholds nothing gets the cached census; otherwise
    the admitted bodies are classified on the spot and never cached.
    """
    try:
        rows = core.index.conn.execute("SELECT id, classification FROM notes").fetchall()
    except sqlite3.OperationalError:  # never synced: no ``notes`` table yet
        rows = []
    admitted, report = _filtered(
        [{"id": r[0], "classification": r[1]} for r in rows], max_tier)
    if not report.get("withheld"):
        return {"languages": core.index.language_census(), "egress": report}
    from ..retrieval import language as lang_mod
    ids = {a["id"] for a in admitted}
    bodies = [(r[0], r[1] or "") for r in
              core.index.conn.execute("SELECT id, body FROM notes").fetchall()
              if r[0] in ids]
    block = lang_mod.census(bodies)
    block.update(stale=False, scoped_to_max_tier=max_tier)
    return {"languages": block, "egress": report}


def dispatch_bases_query(
    _tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Run the structured frontmatter query body."""
    filters = dict(args.get("where") or {})
    items = core.bases_query(
        filters,
        k=int(args.get("k", 50)),
        latest_only=bool(args.get("latest_only", False)),
        as_of=args.get("as_of") or None,
    )
    surfaced, report = _filtered(items, max_tier)
    return {"results": surfaced, "egress": report}


def dispatch_grep(
    _tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Run the MCP grep body — the same shape `brain grep --json` returns.

    ``max_tier`` is passed INTO the scan, not only applied after it. grep is the
    only read verb whose pattern the caller chooses, so filtering the matches
    afterwards leaves an oracle: a caller can binary-search an above-ceiling
    body from how many rows disappeared and how the survivors reordered, without
    ever receiving the body. Dropping those notes before matching makes an
    above-ceiling note indistinguishable from one that is not there — so the
    ``egress`` block on this surface reports ``withheld: 0`` by construction,
    and that zero is the refusal shape, not a claim that nothing was hidden.
    :func:`_filtered` still runs behind it: the pre-drop is the property, the
    gate is the chokepoint, and dropping either would be a regression.
    """
    items = core.grep(
        str(args["pattern"]),
        k=int(args.get("k", 20)),
        regex=bool(args.get("regex", False)),
        max_tier=max_tier, include_retired=bool(args.get("include_retired", False)),
    )
    surfaced, report = _filtered(items, max_tier)
    return {"pattern": str(args["pattern"]), "results": surfaced, "egress": report}


def dispatch_graph_expand(
    _tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Run the MCP graph-expand body — DISCOVERY-ONLY (RET-03).

    Mirrors ``cli_cmds/navigation._run_graph_expand``, with ONE deliberate
    difference: the ceiling goes INTO the expansion (``max_tier=``), so
    above-ceiling notes never enter the graph, never resolve as a seed and
    never traverse. The CLI still gates afterwards.

    That difference is not cosmetic. Gating only the ``results`` list left an
    existence oracle, and it was open: seeding a guessed MNPI id came back as
    ``resolved_seeds: ['<that id>']`` while a nonsense id came back under
    ``unresolved_seeds``, so an Internal-capped caller could confirm a note it
    may not read by guessing its id (found by adversarial review 2026-08-28,
    reproduced before the fix). The seed echo is the same shape either way now.
    ``_filtered`` still runs below, and on this surface it reports ``withheld:
    0`` by construction — the notes were gone before ranking, exactly like
    ``grep``.
    """
    seeds = args.get("seeds") or []
    if isinstance(seeds, str):
        seeds = [seeds]
    result = core.graph_expand(
        [str(s) for s in seeds],
        depth=int(args.get("depth", 2)),
        k=int(args.get("k", 10)),
        use_ppr=bool(args.get("use_ppr", True)),
        use_inferred=bool(args.get("use_inferred", False)),
        max_tier=max_tier,
    )
    surfaced, report = _filtered(result.get("results", []), max_tier)
    result["results"] = surfaced
    result["egress"] = report
    return result


def dispatch_diagnose(
    _tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Run the MCP diagnose body — the ADR-0008 target miss tracer.

    Mirrors ``cli_cmds/retrieval._run_diagnose`` including its withheld
    response: when the target is above the cap the payload carries the
    sentinel and the aggregate gate count, never the query or the trace.

    STATED LIMIT, because "withheld" reads stronger than it is: that aggregate
    count is query-dependent, so it is a NARROW existence channel that survives
    the refusal — a caller can watch ``egress.withheld`` move with a pattern it
    chose. It is left as-is deliberately. The counter is the engine-wide
    elevation contract (``egress.hint``, AGENTS.md "a starved result means
    elevate, not give up"), shared with the CLI and with ``search``; removing
    it here alone would break the CLI-shape parity DESK-02 exists to keep and
    would decide an engine-wide egress question inside one verb. Recorded for
    S06's whole-surface pass.

    NOT a property of ranked retrieval. ``grep`` and ``graph-expand`` are the
    two verbs WITHOUT this channel, because they drop above-ceiling notes
    pre-match. Every other content verb has it, single-id ``get``/``read`` and
    ``bases_query`` included; the survey record
    (``docs/operations/cowork-skill-verb-survey.json``,
    ``s02_update.adversarial_review_2026_08_28.recorded_not_changed[0]``) names
    them and carries the deferral.
    """
    query = str(args["query"])
    target = str(args["target"])
    trace_hits, trace = core.hybrid_search_with_trace(
        query,
        k=int(args.get("k", 10)),
        rerank=bool(args.get("rerank", False)),
        rerank_top=int(args.get("rerank_top", RERANK_TOP_DEFAULT)),
        rrf_k=int(args.get("rrf_k", 60)),
    )
    hits = [hit.to_dict() for hit in trace_hits]
    surfaced, report = _filtered(hits, max_tier)
    core.annotate_create_safety(query, surfaced, max_tier)
    final_ranks = {hit["id"]: rank for rank, hit in enumerate(surfaced, start=1)}
    diagnosis = core.diagnose_target(
        query, target, max_tier=max_tier, trace=trace,
        final_rank=final_ranks.get(target),
    )
    payload = {**diagnosis, "egress": report}
    if diagnosis.get("verdict") != "withheld":
        payload = {"query": query, **payload}
    return payload


# Housekeeping verbs (closed-stacks S03, DESK-03: ``alerts``, ``exceptions``,
# ``inbox``) live in :mod:`brain.mcp_tools._housekeeping_verbs`, a sibling leaf
# module split out when adding them here crossed the file-size ratchet — see
# that module's docstring.
