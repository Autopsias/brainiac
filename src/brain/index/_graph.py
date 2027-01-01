"""Index graph retrieval methods."""
from __future__ import annotations

from typing import Any, cast

from ._shared import Hit
from .protocols import HostBound


class GraphService(HostBound):
    """Index graph retrieval methods."""

    def _link_graph_cached(self) -> Any:
        from ..graph import build_graph
        if self._host._link_graph is None:
            self._host._link_graph = build_graph(self._host.conn)
        return self._host._link_graph

    def _apply_rerank(
        self, query: str, hits: list[Hit], reranker: Any | None, rerank_top: int
    ) -> list[Hit]:
        """Compatibility wrapper for the normal, trace-free rerank path."""
        # _rerank_impl returns a bare list exactly when collect_scores is False.
        return cast("list[Hit]", self._host._rerank_impl(
            query, hits, reranker, rerank_top, collect_scores=False))

    def _apply_rerank_with_scores(
        self, query: str, hits: list[Hit], reranker: Any | None, rerank_top: int
    ) -> tuple[list[Hit], dict[str, tuple[float, int]], bool]:
        result = self._host._rerank_impl(query, hits, reranker, rerank_top, collect_scores=True)
        reordered, scores, applied = cast("tuple[list[Hit], dict[str, tuple[float, int]], bool]", result)
        return reordered, scores or {}, applied

    def _rerank_impl(
        self, query: str, hits: list[Hit], reranker: Any | None, rerank_top: int,
        *, collect_scores: bool,
    ) -> list[Hit] | tuple[list[Hit], dict[str, tuple[float, int]], bool]:
        """Apply the bounded, skippable reranker implementation."""
        from ..index_stages.reranking import rerank_hits

        return rerank_hits(
            self._host,
            query,
            hits,
            reranker,
            rerank_top,
            collect_scores=collect_scores,
        )

    def _rowid_of(self, note_id: str) -> int:
        r = self._host.conn.execute("SELECT rowid FROM notes WHERE id=?", (note_id,)).fetchone()
        return int(r[0]) if r else -1
