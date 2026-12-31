"""Unfiltered retrieval methods for BrainCore."""
from __future__ import annotations

from typing import cast

from ._shared import (
    Any,
    Hit,
    config,
)
from ..index_stages.retirement import retired_ids
from ..retrieval import fold_level
from ..retrieval.decision_support import (
    DECISION_SUPPORT_ENV as DECISION_SUPPORT_ENV,
    decision_support_enabled as decision_support_enabled,
    partition_decisions as _partition_decisions,
)
from ..retrieval.rerank import RERANK_TOP_DEFAULT
from ..retrieval.review_relevance import (
    RELATION_RANK as RELATION_RANK,
    REVIEW_RELEVANCE_ENV as REVIEW_RELEVANCE_ENV,
    NoteCache,
    build_dossier_tensions as _build_dossier_tensions,
    classify_tension as classify_tension,
    review_relevance_enabled as review_relevance_enabled,
)
from .._support.core_protocols import CoreBound


class CoreRetrievalService(CoreBound):
    """Unfiltered retrieval methods for BrainCore."""

    def search(self, query: str, k: int = 10) -> list[Hit]:
        return self._host.index.search(query, k)
    def source_freshness(self, newest_hit_date: str, max_tier: str) -> dict[str, Any]:
        """RET-09 freshness signal: count + newest date of notes whose
        valid-time date is strictly newer than ``newest_hit_date``, at the
        caller's egress cap. See ``BrainIndex.freshness``."""
        return self._host.index.freshness(
            newest_hit_date, max_tier, exclude_ids=self._floored_ids(max_tier),
        )
    def _floored_ids(self, max_tier: str) -> list[str]:
        """Every note above ``max_tier`` while a durable tier conflict exists, also
        one that the index still calls visible. Empty, and no index read, without one."""
        from .. import classification as cls_mod

        if max_tier == cls_mod.TIERS[-1] or not any(self._host_conflict_policy()):
            return []
        rows = [
            {"id": r[0], "path": r[1], "zone": r[2], "classification": r[3]}
            for r in self._host.index.conn.execute(
                "SELECT id, path, zone, classification FROM notes"
            )
        ]
        return [r["id"] for r in self._raise_row_tiers(rows)
                if cls_mod.rank(r["classification"]) > cls_mod.RANK.get(max_tier, 0)]
    def hybrid_search(
        self, query: str, k: int = 10, *, rerank: bool = False, rerank_top: int = RERANK_TOP_DEFAULT,
        rrf_k: int = 60, rerank_gate: bool | None = None,
        include_retired: bool = False,
    ) -> list[Hit]:
        """Fused RRF(k) BM25 + dense retrieval (RET-01), optional skippable
        reranker (RET-02), RK-02 adaptive rerank gate. UNFILTERED by tier —
        the CLI applies the egress gate. Retired versions are hidden unless
        ``include_retired``."""
        return self._host.index.hybrid_search(
            query, k=k, rerank=rerank, rerank_top=rerank_top, rrf_k=rrf_k,
            rerank_gate=rerank_gate, include_retired=include_retired,
        )
    def hybrid_search_with_trace(
        self, query: str, k: int = 10, *, rerank: bool = False,
        rerank_top: int = RERANK_TOP_DEFAULT, rrf_k: int = 60, rerank_gate: bool | None = None,
        include_retired: bool = False,
    ):
        """Production hybrid search plus opt-in, pre-egress S03 attribution.

        Callers must still route hits through the CLI's egress gate before
        serialising either a full explanation or the compact capture digest.
        """
        return self._host.index.hybrid_search_with_trace(
            query, k=k, rerank=rerank, rerank_top=rerank_top, rrf_k=rrf_k,
            rerank_gate=rerank_gate, include_retired=include_retired,
        )
    def diagnose_target(
        self, query: str, target_id: str, *, max_tier: str, trace: Any,
        final_rank: int | None,
    ) -> dict[str, Any]:
        """Run the S03 target probe after an unchanged production search."""
        return self._host.index.diagnose_target(
            query, target_id, max_tier=max_tier, trace=trace, final_rank=final_rank,
            exclude_ids=set(self._floored_ids(max_tier)),
        )
    def annotate_create_safety(
        self, query: str, surfaced: list[dict[str, Any]], max_tier: str
    ) -> set[str]:
        """Finalize ADR-0008 create safety after the CLI egress decision.

        The engine can identify a full alias/title owner, but only the egress
        boundary knows whether every owner is visible at the caller's cap.
        """
        return self._host.index.annotate_create_safety(
            query, surfaced, max_tier,
            exclude_ids=set(self._floored_ids(max_tier)) if surfaced else ())
    def hybrid_search_graph(
        self, query: str, k: int = 10, *, rerank: bool = False, rerank_top: int = RERANK_TOP_DEFAULT,
        rrf_k: int = 60, depth: int = 2, graph_weight: float = 0.5,
        seed_flat_top: int = 3, flat_pool: int = 30, return_trace: bool = False,
    ):
        """Gated graph-augmented multi-hop retrieval (RET-06).

        Single-hop queries pass through to ``hybrid_search`` UNCHANGED (the gate
        does not fire); multi-hop-shaped queries (>= 2 named non-hub entities)
        get a wikilink-graph expansion fused into the flat ranking. DISCOVERY-
        ONLY (RET-03): the graph never overrides an authoritative flat hit. See
        ``brain.retrieval.multihop``. UNFILTERED — the CLI applies the egress gate."""
        return self._host.index.hybrid_search_graph(
            query, k=k, rerank=rerank, rerank_top=rerank_top, rrf_k=rrf_k,
            depth=depth, graph_weight=graph_weight, seed_flat_top=seed_flat_top,
            flat_pool=flat_pool, return_trace=return_trace,
        )
    def _host_conflict_policy(self) -> tuple[dict[str, str], dict[str, str], str | None]:
        if getattr(self._host, "role", config.ROLE_HOST) != config.ROLE_HOST:
            return {}, {}, None
        from ..runtime.tier_conflicts import effective_conflict_policy

        return effective_conflict_policy(self._host.vault)

    def _raise_row_tiers(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        from .. import classification as cls_mod
        from ..runtime.tier_conflicts import floor_for_note

        c_id, c_path, raw_floor = self._host_conflict_policy()
        if not c_id and not c_path and not raw_floor:
            return rows
        vault_prefix = str(self._host.vault).rstrip("/") + "/"
        for row in rows:
            if not isinstance(row, dict):
                continue
            nid = str(row.get("id") or "")
            rel = str(row.get("vault_path") or row.get("path") or "").replace("\\", "/")
            if rel.startswith(vault_prefix):
                rel = rel[len(vault_prefix):]
            rel = rel.lstrip("/")
            zone = str(row.get("zone") or "")
            floor = floor_for_note(nid, rel, zone, c_id, c_path, raw_floor)
            if floor and cls_mod.rank(floor) > cls_mod.rank(row.get("classification")):
                row["classification"] = floor
        return rows

    def grep(
        self, pattern: str, *, k: int = 20, regex: bool = False,
        max_tier: str | None = None, include_retired: bool = False,
    ) -> list[dict[str, Any]]:
        """Lexical-first scan over note bodies — no embedding (RET-04).

        Versions a supersede chain retired are hidden unless ``include_retired``.

        ``max_tier`` drops above-ceiling notes BEFORE matching, so hit counts
        and ranking cannot be used as an oracle over content the caller may not
        read — see :meth:`brain.index._tools._ToolMixin.grep`."""
        rows = self._raise_row_tiers(
            self._host.index.grep(pattern, k=k, regex=regex, max_tier=max_tier,
                                  include_retired=include_retired,
                                  exclude_ids=() if max_tier is None else set(self._floored_ids(max_tier)))
        )
        if max_tier is not None:
            from .. import classification as cls_mod

            flt = cls_mod.ClassificationFilter(max_tier=max_tier)
            rows = flt.filter(rows)
        return rows
    def bases_query(
        self, filters: dict[str, str] | None = None, *, k: int = 50,
        latest_only: bool = False, as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        """Structured frontmatter view over indexed columns — no embedding (RET-04).
        TMP-02: ``latest_only``/``as_of`` are temporal views (Latest Only / As Of)."""
        return self._raise_row_tiers(
            self._host.index.bases_query(filters, k=k, latest_only=latest_only, as_of=as_of)
        )
    def _normalize_compare_ids(
        self, compare_ids: list[str] | tuple[str, str] | None,
    ) -> tuple[str, str] | None:
        if compare_ids is None:
            return None
        if not isinstance(compare_ids, (list, tuple)) or len(compare_ids) != 2:
            raise ValueError("compare requires exactly two note IDs")
        left_id = str(compare_ids[0] or "").strip()
        right_id = str(compare_ids[1] or "").strip()
        if not left_id or not right_id:
            raise ValueError("compare requires two non-empty note IDs")
        return left_id, right_id

    def _dossier_pool(
        self, query: str, *, k: int, variants: list[str] | None,
        rerank_fused: bool | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[str]]:
        extra = [str(v).strip() for v in (variants or []) if str(v or "").strip()]
        pool_k = max(k * 2, 60)
        if extra:
            # return_trace=True selects the tuple arm of the declared union.
            fan_hits, fanout = cast("tuple[list[Hit], dict[str, Any]]", self._host.search_multi(
                [query, *extra], k=pool_k, include_retired=True, return_trace=True,
                rerank_fused=rerank_fused,
            ))
            pool = self._raise_row_tiers([h.to_dict() for h in fan_hits])
            probe_queries = list(fanout.get("variants") or [query])
            return pool, fanout, probe_queries
        pool = self._raise_row_tiers([
            h.to_dict() for h in self._host.hybrid_search(
                query, k=pool_k, include_retired=True,
            )
        ])
        return pool, None, [query]

    def _merge_decision_layer(
        self, decisions: list[dict[str, Any]], probe_queries: list[str], k: int,
    ) -> None:
        """RET-10b: MERGE a targeted BM25 probe over the decision layer (in
        place) — the decision layer must never come back empty just because a
        phrasing shift pushed decision notes below the semantic pool (measured
        live: a rewording emptied the layer while the notes plainly existed)."""
        seen_ids = {d["id"] for d in decisions}
        for pq in probe_queries:
            for h in self._host.index.decision_layer_hits(pq, k=max(5, k // 2)):
                hd = h.to_dict()
                if hd["id"] not in seen_ids:
                    decisions.append(hd)
                    seen_ids.add(hd["id"])

    def _dossier_layers(
        self, query: str, *, k: int, variants: list[str] | None,
        rerank_fused: bool | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, dict[str, Any] | None]:
        """``(decisions, sources, retired_excluded, fanout)`` of one sweep, UNFILTERED.

        ``retired_excluded`` counts what the stated reader (``fold_level``) may see:
        it reaches the reply as a number, and no gate looks at it."""
        from .. import classification as cls_mod

        pool, fanout, probe_queries = self._dossier_pool(
            query, k=k, variants=variants, rerank_fused=rerank_fused,
        )
        # The SAME rule the ranker applies, never a re-reading of the hit's own
        # flag: a deliverable marker carries no version state, so a local
        # ``!= "false"`` test admitted every retired one (2026-08-25).
        _retired = retired_ids(self._host.index.conn, [h["id"] for h in pool])
        live = [h for h in pool if h["id"] not in _retired]
        reader = cls_mod.ClassificationFilter(max_tier=fold_level.current() or cls_mod.TIERS[-1])
        retired_excluded = sum(
            h["id"] in _retired and reader.allows(h.get("classification")) for h in pool)
        decisions = [h for h in live if h.get("type") == "decision"]
        self._merge_decision_layer(decisions, probe_queries, k)
        if not decision_support_enabled():
            decisions = decisions[:max(5, k // 2)]
        sources = [h for h in live if h.get("type") != "decision"][:k]
        return decisions, sources, retired_excluded, fanout

    def _attach_tensions(
        self, query: str, decisions: list[dict[str, Any]],
        sources: list[dict[str, Any]],
    ) -> None:
        """Identity-confidence and review-relevance on tension candidates:
        every newer source stays discoverable in ``tensions`` (no silent
        suppression); when review relevance is enabled, each tension carries
        its relation class and material changes rank before confirmations."""
        note_cache = NoteCache()
        relevance_on = review_relevance_enabled()
        for d in decisions:
            d["tensions"] = _build_dossier_tensions(
                self._host.vault,
                query,
                d,
                sources,
                note_cache,
                relevance_on=relevance_on,
            )

    def _dossier_meta(
        self, fanout: dict[str, Any] | None, pair: tuple[str, str] | None,
    ) -> dict[str, Any]:
        """The optional ``_fanout`` / ``_compare_candidates`` result keys."""
        extra_meta: dict[str, Any] = {}
        if fanout is not None:
            extra_meta["_fanout"] = fanout
        if pair is not None:
            extra_meta["_compare_candidates"] = {
                "requested": [pair[0], pair[1]],
                "left": self.get(pair[0]),
                "right": self.get(pair[1]),
            }
        return extra_meta

    def dossier(
        self,
        query: str,
        k: int = 12,
        *,
        grade_support: bool = True,
        variants: list[str] | None = None,
        compare_ids: list[str] | tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """RET-10: the ONE-CALL retrieval sweep — what a careful agent
        orchestrates by hand (decision layer + corroborating sources +
        contradiction check + version noise handling), composed engine-side
        so even a minimal-path harness gets the full sweep deterministically.

        Motivation (2026-07-11 benchmark series close): on the same
        substrate, the remaining quality gap between harnesses was
        ORCHESTRATION BREADTH — one agent cross-checked newer sources
        against the decision layer and caught superseded thinking; the
        other walked the minimal path and could not see contradictions off
        it. This verb makes the sweep the minimal path.

        Returns (UNFILTERED — callers apply the egress gate):
        - ``decisions``: hits with ``type: decision`` (the authority
          layer), each carrying a ``tensions`` list — NEWER-dated,
          non-decision hits from the same sweep (a proposal/deck that
          post-dates the recorded decision: report the tension, never
          promote the proposal).
        - ``sources``: the remaining live hits (material under
          consideration).
        - ``retired_excluded``: hits dropped because a supersession chain
          retired them — either explicitly, or because they are deliverable
          markers whose payload was retired. Version noise the sweep already
          handled.
        - Optional ``_fanout`` (when ``variants`` supplied) and
          ``_compare_candidates`` (when explicit ``compare_ids`` supplied;
          default retired exclusions on ``decisions`` and ``sources`` stay
          unchanged).
        """
        pair = self._normalize_compare_ids(compare_ids)
        decisions, sources, retired_excluded, fanout = self._dossier_layers(
            query, k=k, variants=variants,
        )
        decision_limit = max(5, k // 2)
        extra_meta = self._dossier_meta(fanout, pair)
        if not decision_support_enabled():
            self._attach_tensions(query, decisions, sources)
            return {
                "query": query,
                "decisions": decisions,
                "sources": sources,
                "retired_excluded": retired_excluded,
                **extra_meta,
            }

        if not grade_support:
            self._attach_tensions(query, decisions, sources)
            return {
                "query": query,
                "decisions": decisions,
                "sources": sources,
                "retired_excluded": retired_excluded,
                "decision_limit": decision_limit,
                **extra_meta,
            }

        # MEMORY-14: preserve the full merged decision candidate pool, grade
        # support with reranker + score gap + question-addressing checks, and
        # move low-confidence candidates into `unconfirmed_decisions` (never
        # dropped). Attach tensions to both layers so egress gating redacts
        # restricted tensions everywhere.
        supported, unconfirmed, rerank_status = _partition_decisions(
            self._host.index,
            query,
            decisions,
            limit=decision_limit,
        )
        self._attach_tensions(query, supported + unconfirmed, sources)
        return {
            "query": query,
            "decisions": supported,
            "unconfirmed_decisions": unconfirmed,
            "sources": sources,
            "retired_excluded": retired_excluded,
            "rerank_status": rerank_status,
            **extra_meta,
        }
    def graph_expand(
        self, seeds: list[str], *, depth: int = 2, k: int = 10, use_ppr: bool = True,
        use_inferred: bool = False, max_tier: str | None = None,
    ) -> dict[str, Any]:
        """On-demand wikilink-BFS + PPR — DISCOVERY-ONLY (RET-03).

        ``use_inferred`` (GRF-01, ADR-0003 Ruling 6, "Optional"): fold the
        published graphify build's INFERRED edges in as extra traversal
        input. HOST-ONLY read of the graphify artifact — on the VM leg this
        is silently ignored (degrades to the plain wikilink graph) rather
        than reaching for a host-only runtime artifact through the shared
        mount, mirroring the session-memory host-only-by-contract posture
        (ADR-0003 Ruling 4)."""
        extra_edges = None
        if use_inferred and self._host.role == config.ROLE_HOST:
            from ..graph import graphify as gmod

            extra_edges = gmod.read_published_inferred_edges(
                config.graph_json_path(self._host.vault))
        res = self._host.index.graph_expand(
            seeds, depth=depth, k=k, use_ppr=use_ppr, extra_edges=extra_edges,
            max_tier=max_tier,
            exclude_ids=None if max_tier is None else self._floored_ids(max_tier))
        self._raise_row_tiers(res["results"])  # with no ceiling, the caller's gate decides
        return res
    def get(self, note_id: str) -> dict[str, Any] | None:
        got = self._host.index.get(note_id)
        if got is not None:
            self._raise_row_tiers([got])
        return got
    def recent(
        self, limit: int = 10, *, include_retired: bool = False
    ) -> list[dict[str, Any]]:
        return self._raise_row_tiers(
            self._host.index.recent(limit, include_retired=include_retired)
        )
