"""The steps every read reply shares, for the CLI and the MCP broker (REF-02).

THE ORDER IS THE SECURITY PROPERTY: rank, gate, create safety, freshness, the
byte limit of a compact dossier, then the query record. Everything after the gate sees gated rows and ``max_tier``
only, so a withheld row cannot move a date, a count or a notice.

``max_tier`` is the caller's RESOLVED ceiling (the MCP dispatcher clamps it
first); nothing here reads raw call arguments. The gate comes in as ``gate``
because the elevation hint differs per surface; ``querylog`` and the care check
come in too, because both packages sit above this one. This module imports
neither surface.
"""
from __future__ import annotations

import os
import sqlite3
import time
from typing import Any, Callable, NamedTuple

from .. import classification as cls
from . import reader_scope, search_deadline
from .decision_support import _embedder_problem, finalize_dossier
from .decision_summary import json_bytes
from .fold_level import folding_for

Rows = list[dict[str, Any]]
Gate = Callable[[Rows, str], tuple[Rows, dict[str, Any]]]
CareCheck = Callable[..., str | None]  # alerts.care.stopped_warning

EMBEDDER_NOTICE = (
    "embedder pending — dense/semantic ranking is skipped (FTS-only "
    "results) until the real model is applied to this index; run "
    "`brain warmup` then `brain sync`."
)

#: The plain pass cannot be stopped once it runs, so it starts only with this much time left.
COUNT_PASS_MIN_SECONDS = 10.0
COUNT_INCOMPLETE = "the count of hidden notes is not complete"
SHARED_PLACES = "hidden notes can take places in this list"
_UNCOUNTED = ("The count of hidden notes did not finish, so a decision can exist above your level. ")

# One signal, worded for each surface: a hint must name verbs its reader has.
_FRESHNESS_HINTS = {
    "cli": (
        "{newer_count} note(s)/source(s) carry dates newer than your "
        "newest hit ({newest_hit_date}; vault newest "
        "{vault_newest}). For 'latest/current' questions, probe past "
        "these hits (brain recent, bases-query --latest-only, or a narrower "
        "search) before treating this result as the current state."
    ),
    "mcp": (
        "{newer_count} note(s)/source(s) are newer than your "
        "newest hit ({newest_hit_date}; vault newest "
        "{vault_newest}) — for 'latest/current' questions, "
        "probe past these hits (recent, bases_query latest_only=True, "
        "or a narrower search) before treating this as current."
    ),
}


class Ranked(NamedTuple):
    """Ranked rows BEFORE the gate, plus how they were ranked."""

    hits: Rows
    trace: Any | None
    fanout: dict[str, Any] | None
    deadline: dict[str, Any] | None
    warning: str | None = None  # for ``gate_search``: what the list or its count lacks


def _within_limit(core: Any, max_tier: str, search: Callable[[], Any]) -> tuple[Any, Any] | None:
    """``(what search gave, the limit)`` inside the limit of the reader, or None if it cannot run.

    A running server keeps the old file open after a rebuild: open the new one, once."""
    for attempt in (1, 2):
        try:
            with reader_scope.limited(core, max_tier):
                scope = reader_scope.current()
                found = search()
            return found, scope
        except reader_scope.IndexRebuiltError:
            if attempt == 2 or not reader_scope.reopen(core.index):
                return None
        except (reader_scope.ReaderScopeError, sqlite3.Error):
            return None
    return None


def two_passes(
    core: Any, max_tier: str | None, search: Callable[[], Any], count: Callable[[], tuple[Any, bool]],
) -> tuple[Any, Any, str | None]:
    """``(what search gave, what count gave, warning)`` for a reader of ``max_tier``.

    ``search`` runs inside the limit, so hidden notes take no place in its answer.
    ``count`` runs after it without the limit, only to say what is hidden, and
    returns ``(value, complete)``; it can never cost the answer. A full reader, or a
    limit that cannot run, gets ``search`` without a limit and no count."""
    limited = None if max_tier in (None, cls.TIERS[-1]) else _within_limit(core, str(max_tier), search)
    if limited is None:
        with folding_for(max_tier):
            return search(), None, None if max_tier in (None, cls.TIERS[-1]) else SHARED_PLACES
    reader_scope.forget(core.index)  # the count and the exact-name check read the names again
    left = search_deadline.remaining()
    if left is not None and left < COUNT_PASS_MIN_SECONDS:
        return limited[0], None, COUNT_INCOMPLETE
    try:
        with folding_for(max_tier):
            counted, complete = count()
    except Exception:  # noqa: BLE001 — a failed count must never cost the results; the reply says so
        counted, complete = None, False
    if not reader_scope.still_holds(limited[1]):  # a note can have a higher level now
        if reader_scope.rebuilt(core.index):  # the open file is the old one
            reader_scope.reopen(core.index)
        with folding_for(max_tier):
            return search(), None, SHARED_PLACES
    return limited[0], counted, None if complete else COUNT_INCOMPLETE


def _one_pass(
    core: Any, query: str, queries: list[str], *, want_trace: bool,
    rerank_fused: bool | None, **ranking: Any,
) -> tuple[Rows, Any | None, dict[str, Any] | None]:
    trace = fanout = None
    if len(queries) > 1:
        found, fanout = core.search_multi(
            queries, rerank_fused=rerank_fused, return_trace=True, **ranking,
        )
    elif want_trace:
        found, trace = core.hybrid_search_with_trace(query, **ranking)
    else:
        found = core.hybrid_search(query, **ranking)
    return [hit.to_dict() for hit in found], trace, fanout


def _permitted(core: Any, rows: Rows, max_tier: str | None) -> list[bool]:
    """For each row: may the reader see it? With the levels that the gate will use."""
    if max_tier is None:
        return [True] * len(rows)
    allowed = cls.ClassificationFilter(max_tier=max_tier)
    raised = core._core_retrieval_svc._raise_row_tiers(rows)
    return [allowed.allows(row.get("classification")) for row in raised]


def _hidden_rows(
    core: Any, query: str, queries: list[str], max_tier: str | None, **ranking: Any,
) -> tuple[Rows, bool]:
    """The hidden rows of today's search, without the second ranking model."""
    rows, _trace, fanout = _one_pass(
        core, query, queries, want_trace=False, rerank_fused=False, **{**ranking, "rerank": False})
    hidden = [row for row, seen in zip(rows, _permitted(core, rows, max_tier)) if not seen]
    return hidden[:ranking.get("k", 10)], not (fanout or {}).get("dropped", {}).get("deadline")


def rank_passes(
    core: Any, query: str, queries: list[str], *, want_trace: bool, max_tier: str | None,
    rerank_fused: bool | None = None, deadline: Any = None, **ranking: Any,
) -> Ranked:
    """``rank`` without a deadline of its own, for a replay.

    A limited reader gets the rows of the limited search and, after them, the hidden
    rows of the plain one: the caller's gate removes and counts these."""
    def search() -> Ranked:
        found = _one_pass(
            core, query, queries, want_trace=want_trace, rerank_fused=rerank_fused, **ranking)
        return Ranked(*found, search_deadline.hit_report(deadline))  # before the count can hit it

    k = ranking.get("k", 10)
    ranked, hidden, warning = two_passes(
        core, max_tier, search, lambda: _hidden_rows(core, query, queries, max_tier, **ranking))
    if hidden is not None:  # a level can rise after the check: then say so, and count at most k
        lost = _permitted(core, ranked.hits, max_tier).count(False)
        if lost:
            hidden, warning = hidden[:max(0, k - lost)], SHARED_PLACES
    return ranked._replace(hits=ranked.hits + (hidden or []), warning=warning)


def rank(
    core: Any, query: str, queries: list[str], *, want_trace: bool, max_tier: str | None,
    rerank_fused: bool | None = None, **ranking: Any,
) -> Ranked:
    """Run one search, or the fan-out when there are 2+ ``queries``, under one deadline.

    RET-05: a caller's original query is variant 0; identity and create-safety
    guarantees stay anchored to it."""
    with search_deadline.started() as deadline:
        return rank_passes(
            core, query, queries, want_trace=want_trace, max_tier=max_tier,
            rerank_fused=rerank_fused, deadline=deadline, **ranking)


def embedder_notice(core: Any) -> str | None:
    """S02/CS-01: a cold placeholder index is FTS-only, not a thin vault."""
    return EMBEDDER_NOTICE if _embedder_problem(core) else None


def freshness_block(
    core: Any, gated: Rows, max_tier: str, surface: str,
) -> dict[str, Any] | None:
    """RET-09: the "the vault continues past your hits" signal.

    Compares the gated rows' valid-time dates with the vault at the same
    ceiling; None when no row carries a date. The hint renders only when newer
    material exists: a coherent but stale answer with newer sources in raw/ was
    the failure of the 2026-07 G&P benchmark."""
    dates = [row["date"] for row in gated if row.get("date")]
    if not dates:
        return None
    try:
        fresh = core.source_freshness(max(dates), max_tier)
    except Exception:  # noqa: BLE001 — a freshness probe must never break a read
        return None
    if fresh and fresh.get("newer_count", 0) > 0:
        fresh["hint"] = _FRESHNESS_HINTS[surface].format(**fresh)
    return fresh or None


def _gated(
    hits: Rows, max_tier: str, gate: Gate, warning: str | None,
) -> tuple[Rows, dict[str, Any]]:
    """The one gate call of a search, with the warning of ``two_passes`` in its report."""
    rows, report = gate(hits, max_tier)
    if warning:
        report["warnings"] = [*report.get("warnings", []), warning]
    return rows, report


def gate_search(
    core: Any, query: str, hits: Rows, *, max_tier: str, gate: Gate, surface: str,
    warning: str | None = None,
) -> tuple[Rows, dict[str, Any], set[str], dict[str, Any] | None]:
    """Return ``(rows, egress report, redacted ids, freshness)`` for ranked hits.

    ADR-0008: the create/no-create conclusion is finalized after the gate, so a
    withheld collision can only yield the conservative ``unknown``."""
    rows, report = _gated(hits, max_tier, gate, warning)
    redacted_ids = core.annotate_create_safety(query, rows, max_tier)
    return rows, report, redacted_ids, freshness_block(core, rows, max_tier, surface)


def add_care_warning(
    payload: dict[str, Any], core: Any, role: str, care_check: CareCheck,
) -> None:
    """``care_warning`` only when background care is known to have stopped;
    absent otherwise. The check never raises, so the reply stays as it was."""
    warning = care_check(getattr(core, "vault", None), role=role)
    if warning:
        payload["care_warning"] = warning


def add_search_notices(
    payload: dict[str, Any], core: Any, role: str, care_check: CareCheck,
    *, freshness: dict[str, Any] | None, notice: str | None,
) -> None:
    """Close a search reply with the notices both surfaces carry, in one order."""
    add_care_warning(payload, core, role, care_check)
    if freshness:
        payload["freshness"] = freshness
    if notice:
        payload["embedder_notice"] = notice


def _rerank_record(core: Any, trace: Any | None, *, requested: bool, top_n: int) -> dict[str, Any]:
    """Small, safe record of the rerank mode used for a captured query."""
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
        "top_n": top_n if applied else 0,
    }


def capture_search(
    querylog: Any, core: Any, role: str, query: str, gated: Rows, *, started: float | None,
    mode: str, k: int, max_tier: str, rerank: bool, rerank_top: int,
    trace: Any | None = None, redacted_ids: set[str] | None = None, rrf_k: int = 60,
    exact_leg_enabled: bool | None = None,
) -> None:
    """Append the bounded host-only query record; a no-op when ``started`` is None."""
    if started is None:
        return
    top, digest = querylog.projection_from_gated(gated, trace=trace, redacted_ids=redacted_ids)
    if exact_leg_enabled is None:
        exact_leg_enabled = bool(getattr(trace, "exact_leg_enabled", False))
    querylog.capture_post_egress(
        vault=core.vault,
        role=role,
        index=core.index,
        query=query,
        mode=mode,
        k=k,
        rrf_k=rrf_k,
        exact_leg_enabled=exact_leg_enabled,
        rerank=_rerank_record(core, trace, requested=rerank, top_n=rerank_top),
        latency_ms=(time.perf_counter() - started) * 1000,
        top=top,
        candidate_digest=digest,
        max_tier=max_tier,
    )


def _hidden_layers(
    core: Any, query: str, k: int, variants: list[str] | None, max_tier: str,
) -> tuple[dict[str, Rows], bool]:
    """The hidden rows of today's sweep, without the second ranking model and the tensions."""
    decisions, sources, _retired, fanout = core._core_retrieval_svc._dossier_layers(
        query, k=k, variants=variants, rerank_fused=False)
    hidden = {
        layer: [row for row, seen in zip(rows, _permitted(core, rows, max_tier)) if not seen]
        for layer, rows in (("decisions", decisions), ("sources", sources))
    }
    return hidden, not (fanout or {}).get("dropped", {}).get("deadline")


def collect_dossier(
    core: Any, query: str, *, k: int, variants: list[str] | None, compare_ids: Any, max_tier: str,
) -> dict[str, Any]:
    """The UNGATED dossier sweep; ``answer_dossier`` gates it.

    A limited reader gets the rows of the limited sweep and, after them, the hidden
    rows of the plain one: the gate removes and counts these."""
    def sweep() -> dict[str, Any]:
        try:
            return core.dossier(
                query, k=k, grade_support=False, variants=variants or None, compare_ids=compare_ids,
            )
        except TypeError:
            if max_tier != cls.TIERS[-1]:
                raise
            return core.dossier(query, k=k)

    raw, hidden, warning = two_passes(
        core, max_tier, sweep, lambda: _hidden_layers(core, query, k, variants, max_tier))
    if hidden is not None:
        if all(all(_permitted(core, raw[layer], max_tier)) for layer in hidden):
            raw = {**raw, **{layer: raw[layer] + rows for layer, rows in hidden.items()}}
        else:  # a level rose after the check
            with folding_for(max_tier):
                raw, warning = sweep(), SHARED_PLACES
    note = {"_count_note": _UNCOUNTED} if warning == COUNT_INCOMPLETE else {}
    return {**raw, "_egress_warning": warning, **note} if warning else raw


def answer_dossier(
    core: Any, role: str, query: str, raw: dict[str, Any],
    *, querylog: Any, care_check: CareCheck, started: float | None,
    gate: Gate, k: int, max_tier: str, surface: str, **options: Any,
) -> dict[str, Any]:
    """Gate, signal, trim once, then record: the whole reply for a collected dossier.

    The signals come from the COMPLETE gated rows, so a byte limit cannot change
    what they say. The record holds the rows of the trimmed reply, before MCP paging."""

    def rows_of(payload: dict[str, Any]) -> Rows:
        return payload["decisions"] + payload.get("unconfirmed_decisions", []) + payload["sources"]

    def add_signals(payload: dict[str, Any]) -> int:
        freshness = freshness_block(core, rows_of(payload), max_tier, surface)
        if freshness:
            payload["freshness"] = freshness
        add_care_warning(payload, core, role, care_check)
        if not freshness or "hint" not in freshness:
            return 0
        widest = max(json_bytes(text.format(**freshness)) for text in _FRESHNESS_HINTS.values())
        return widest - json_bytes(freshness["hint"])

    payload = finalize_dossier(
        core, query, raw, max_tier=max_tier, gate_fn=gate, k=k, surface=surface,
        add_signals=add_signals, **options,
    )
    # A dossier composes hybrid candidates with a targeted decision probe, so
    # it has no one production trace to expose: the exact leg is read from its
    # switch and the digest is the final gated list.
    capture_search(
        querylog, core, role, query, rows_of(payload), started=started, mode="dossier",
        k=k, max_tier=max_tier, rerank=False, rerank_top=0,
        exact_leg_enabled=os.environ.get("BRAIN_EXACT_LEG_ENABLED", "1").strip().lower()
        not in {"0", "false", "no", "off"},
    )
    return payload


def read_note(
    core: Any, note_id: str, *, max_tier: str, gate: Gate,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """One gated note and its report.

    Absent and withheld give the SAME report (until 2026-08-30 it differed, 1/1
    vs 0/0 -- the S01 existence oracle). The gate still sees the withheld note
    and the host read record still counts it."""
    note = core.get(note_id)
    rows, report = gate([note] if note else [], max_tier)
    if rows:
        return rows[0], report
    # not a second gate call -- that would tally twice
    return None, cls.ClassificationFilter(max_tier=max_tier).redaction_report([])


def expand_graph(
    core: Any, seeds: list[str], *, max_tier: str, gate: Gate, **walk: Any,
) -> dict[str, Any]:
    """Discovery rows. The ceiling goes INTO the walk, so an above-ceiling note
    never resolves as a seed or traverses; the gate still runs behind it."""
    result = core.graph_expand(seeds, max_tier=max_tier, **walk)
    result["results"], result["egress"] = gate(result.get("results", []), max_tier)
    return result


def diagnose(
    core: Any, query: str, target: str, *, max_tier: str, gate: Gate, **ranking: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Trace one target through the production search: ``(diagnosis, reply)``.

    The search runs unchanged first; the target is inspected only afterwards, inside
    the same limit, so its ranks are those of the list that this reader got.
    A withheld target's reply holds the sentinel and the aggregate gate count,
    never the query."""
    def search() -> tuple[Rows, dict[str, Any], Any]:
        rows, trace, _fanout = _one_pass(
            core, query, [query], want_trace=True, rerank_fused=None, **ranking)
        seen = [row["id"] for row, may in zip(rows, _permitted(core, rows, max_tier)) if may]
        final_rank = seen.index(target) + 1 if target in seen else None
        return rows, core.diagnose_target(
            query, target, max_tier=max_tier, trace=trace, final_rank=final_rank), trace

    floored = core._core_retrieval_svc._floored_ids
    for _attempt in (1, 2):  # a level can rise while the hidden notes are counted
        (rows, diagnosis, trace), hidden, warning = two_passes(
            core, max_tier, search, lambda: _hidden_rows(core, query, [query], max_tier, **ranking))
        lost = 0 if hidden is None else _permitted(core, rows, max_tier).count(False)
        if not lost and (hidden is None or target not in floored(max_tier)):
            break
    if lost:  # again: say so, and count at most k
        hidden, warning = hidden[:max(0, ranking.get("k", 10) - lost)], SHARED_PLACES
    _rows, report = _gated(rows + (hidden or []), max_tier, gate, warning)
    # Last, whatever ran before: a target raised in between is answered as any hidden note.
    if diagnosis.get("verdict") != "withheld" and target in floored(max_tier):
        diagnosis = core.diagnose_target(query, target, max_tier=max_tier, trace=trace, final_rank=None)
    reply = {**diagnosis, "egress": report}
    if diagnosis.get("verdict") != "withheld":
        reply = {"query": query, **reply}
    return diagnosis, reply
