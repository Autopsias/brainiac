"""Index connection lifecycle methods."""
from __future__ import annotations

import os
import sqlite3

from ..retrieval.embed import Embedder
from .protocols import HostBound


class ConnectionService(HostBound):
    """Index connection lifecycle methods."""

    @property
    def embedder(self) -> Embedder:
        """The query/index embedder, resolved on FIRST USE, not construction.

        Only the paths that actually embed (search/hybrid-search, rebuild/sync,
        near-dup scoring) ever touch this — so under DV-03's fail-closed policy
        an EmbedderUnavailable raises exactly where the semantic contract is
        exercised, and lexical/draft verbs keep working on a machine with no
        real embedder (the documented DV-03 scope)."""
        if self._host._embedder is None:
            self._host._embedder = self._host._resolve_embedder(os.environ.get("BRAIN_EMBEDDER", "auto"))
        return self._host._embedder

    @property
    def conn(self) -> sqlite3.Connection:
        from ..index_stages.connection import open_connection

        return open_connection(self._host)

    def close(self) -> None:
        self._host._concealment_column = None
        self._host._frontmatter_column = None
        self._host._vault_root_meta = None
        self._host._vault_root_meta_loaded = False
        if self._host._conn is not None:
            self._host._conn.close()
            self._host._conn = None
        if self._host._rerank_executor is not None:
            # wait=False: a still-running rerank call is abandoned, not
            # awaited — see the comment on _rerank_executor's creation.
            self._host._rerank_executor.shutdown(wait=False, cancel_futures=True)
            self._host._rerank_executor = None

