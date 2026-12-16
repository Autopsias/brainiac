"""Apply the bounded search reranker."""

from __future__ import annotations

from typing import Any

from ..retrieval import rerank as rerank_mod


def _requested_window(rerank_top: int) -> int:
    return rerank_mod.clamp_rerank_top(rerank_top)


def _resolve_reranker(index: Any, supplied: Any | None) -> Any:
    return rerank_mod.resolve_cached_reranker(index, supplied)


def _head_passages(index: Any, head: list[Any]) -> list[str]:
    passages = [
        (index._note_row(index._rowid_of(hit.id)) or {}).get("body", hit.snippet)
        or hit.snippet
        for hit in head
    ]
    return [passage[:2000] for passage in passages]


def _run_reranker(
    index: Any, reranker: Any, query: str, passages: list[str]
) -> tuple[list[float], bool]:
    scores, status = rerank_mod.run_reranker_bounded(
        index, reranker, query, passages, warn_on_failure=True,
    )
    if status == "applied" and scores is not None:
        return scores, True
    return rerank_mod.NoopReranker().rerank(query, passages), False


def rerank_hits(
    index: Any,
    query: str,
    hits: list[Any],
    reranker: Any | None,
    rerank_top: int,
    *,
    collect_scores: bool,
) -> list[Any] | tuple[list[Any], dict[str, tuple[float, int]], bool]:
    """Rerank one bounded head while preserving its untouched tail."""
    resolved = _resolve_reranker(index, reranker)
    top_n = _requested_window(rerank_top)
    head, tail = hits[:top_n], hits[top_n:]
    relevance, applied = _run_reranker(
        index, resolved, query, _head_passages(index, head)
    )
    ranked_pairs = sorted(zip(relevance, head), key=lambda pair: pair[0], reverse=True)
    reordered = [hit for _score, hit in ranked_pairs] + tail
    if not collect_scores:
        return reordered
    score_by_id = (
        {
            hit.id: (float(score), rank)
            for rank, (score, hit) in enumerate(ranked_pairs, start=1)
        }
        if applied
        else {}
    )
    return reordered, score_by_id, applied
