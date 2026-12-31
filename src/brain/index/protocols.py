"""Typed interfaces of the services BrainIndex is composed from (PEP 544).

Each ``<Name>Protocol`` is the method surface one service gives the
``BrainIndex`` facade; ``IndexHost`` is what every service reaches back
through. Annotation-only imports keep this module out of import cycles.
"""
from __future__ import annotations

import weakref
from collections.abc import Collection
from typing import Any, Callable, Literal, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    import concurrent.futures
    import datetime as _dt
    import sqlite3
    from pathlib import Path
    from typing import Iterable

    from ..notes import Note
    from ..retrieval.embed import Embedder
    from ..retrieval.vectors import VectorBackend
    from ._models import (
        Hit,
        _ExactLeg,
        _FamilyCollapse,
        _NotePlan,
        _ResumeState,
        _SearchTrace,
    )


class HostBound:
    """Base of every service: it holds its BrainIndex WEAKLY.

    A strong back-reference would make facade and services a reference cycle,
    so an index nobody closed would keep its SQLite connection and rerank
    thread until the cyclic GC ran. The mixins it replaces were freed at once.
    """

    __slots__ = ("_host_ref",)

    def __init__(self, host: IndexHost) -> None:
        self._host_ref = weakref.ref(host)

    @property
    def _host(self) -> IndexHost:
        host = self._host_ref()
        if host is None:
            raise ReferenceError("this service outlived its BrainIndex")
        return host


class ConnectionProtocol(Protocol):
    """Methods ConnectionService (_connection.py) gives BrainIndex."""

    @property
    def embedder(self) -> Embedder: ...

    @property
    def conn(self) -> sqlite3.Connection: ...

    def close(self) -> None: ...


class SchemaProtocol(Protocol):
    """Methods SchemaService (_schema.py) gives BrainIndex."""

    def _create_schema(self) -> None: ...

    def _concealment_sql(self) -> str: ...

    def _frontmatter_sql(self) -> str: ...

    def _index_vault_root(self) -> str | None: ...

    def _vault_path(self, abs_path: str | None) -> str: ...

    def _notes_columns(self) -> set[str]: ...

    def _refuse_accidental_hash_stamp(self) -> None: ...

    def _set_meta(self, k: str, v: str) -> None: ...

    def get_meta(self, k: str) -> str | None: ...

    def _schema_ready(self) -> bool: ...

    def model_matches(self) -> bool: ...


class PlanningProtocol(Protocol):
    """Methods PlanningService (_planning.py) gives BrainIndex."""

    def _next_rowid(self, table: str) -> int: ...

    def _plan_note(self, note: Note, note_rowid: int) -> _NotePlan: ...

    def _write_planned(self, plan: '_NotePlan', vecs: list[list[float]], chunk_rowid: int) -> int: ...

    def _insert_note(self, note: Note, note_rowid: int, chunk_rowid: int) -> int: ...

    def _delete_note(self, note_rowid: int) -> None: ...


class LifecycleProtocol(Protocol):
    """Methods LifecycleService (_lifecycle.py) gives BrainIndex."""

    def _staging_paths(self) -> tuple[Path, Path]: ...

    @staticmethod
    def _vault_fingerprint(plans: 'list[_NotePlan]') -> str: ...

    @staticmethod
    def _vault_fingerprint_projection(pairs: 'Iterable[tuple[str, str]]') -> str: ...

    def rebuild(
        self,
        vault: Path,
        *,
        json_mode: bool = ...,
        signed_hashes: dict[str, str] | None = ...,
        dispositions: dict[str, dict] | None = ...,
    ) -> dict[str, Any]: ...

    def _finalize_rebuild(self, tmp_path: Path, manifest_path: Path, orig_db_path: Path) -> None: ...

    def _rebuild_impl(
        self,
        vault: Path,
        *,
        resume: '_ResumeState | None' = ...,
        json_mode: bool = ...,
        guard: dict[str, Any] | None = ...,
    ) -> dict[str, Any]: ...

    def sync(
        self,
        vault: Path,
        *,
        json_mode: bool = ...,
        signed_hashes: dict[str, str] | None = ...,
        dispositions: dict[str, dict] | None = ...,
    ) -> dict[str, Any]: ...


class RecordProtocol(Protocol):
    """Methods RecordService (_records.py) gives BrainIndex."""

    def _note_row(self, rowid: int) -> dict[str, Any] | None: ...

    @staticmethod
    def _snippet(body: str, n: int = ...) -> str: ...


class ZoneProtocol(Protocol):
    """Methods ZoneService (_zones.py) gives BrainIndex."""

    def _zone_config_warning(self, var: str, problems: list[str]) -> None: ...

    def _zone_factor(self, key: object, value: object, problems: list[str]) -> float | None: ...

    def _zone_weight(self, zone: str) -> float: ...

    def _zone_prior_active(self) -> bool: ...

    def _zone_scope(self) -> str: ...

    def _resolve_zone(self, zone_col: str, path: str) -> str: ...

    def _today_for_search(self) -> _dt.date: ...


class IdentityProtocol(Protocol):
    """Methods IdentityService (_identity.py) gives BrainIndex."""

    @staticmethod
    def _fusion_k(rrf_k: int) -> int: ...

    @staticmethod
    def _exact_leg_enabled(rrf_k: int) -> bool: ...

    @staticmethod
    def _valid_time_sort_value(date_text: object) -> int: ...

    def _exact_tiebreak(self, record: dict[str, Any]) -> tuple[int, float, int, str]: ...

    @staticmethod
    def _title_phrase_tokens_eligible(qtokens: list[str], title: str) -> bool: ...

    @staticmethod
    def _literal_keyword_pattern(query: str): ...

    @staticmethod
    def _literal_keyword_match_pattern(verifier: Any, title: str, body: str) -> bool: ...

    def _literal_keyword_match_cached(
        self,
        verifier: Any,
        rowid: int,
        title: str,
        body: str,
    ) -> bool: ...

    def _literal_keyword_match(self, query: str, title: str, body: str) -> bool: ...

    def _exact_leg(self, query: str, rrf_k: int) -> _ExactLeg: ...

    @staticmethod
    def _exact_weight(tier: str, owner_count: int) -> float: ...

    def _evidence_from_exact(self, exact: _ExactLeg, rid: int) -> str | None: ...

    @staticmethod
    def _create_safety_from_evidence(evidence: str, owner_count: int) -> str: ...

    def identity_egress_redacted_ids(
        self, query: str, max_tier: str, *, exclude_ids: Collection[str] = (),
    ) -> set[str]: ...

    def annotate_create_safety(
        self,
        query: str,
        surfaced: list[dict[str, Any]],
        max_tier: str,
        *,
        exclude_ids: Collection[str] = (),
    ) -> set[str]: ...

    def _normalize_collision_slots(self, hits: list[Hit], collision_order: list[int]) -> list[Hit]: ...


class FamilyProtocol(Protocol):
    """Duplicate-family collapse, which BrainIndex runs as an index stage."""

    def _collapse_duplicate_families(
        self,
        lex: list[int],
        dense: list[int],
        exact: '_ExactLeg',
    ) -> _FamilyCollapse: ...


class SearchProtocol(Protocol):
    """Methods SearchService (_search.py) gives BrainIndex."""

    def _lexical_ranked(self, query: str, n: int) -> list[int]: ...

    def decision_layer_hits(self, query: str, k: int = ...) -> list['Hit']: ...

    def _dense_ranked(
        self,
        query: str,
        n: int,
    ) -> tuple[list[int], dict[int, str], dict[int, int], dict[int, float]]: ...

    def search(self, query: str, k: int = ...) -> list[Hit]: ...

    def hybrid_search(
        self,
        query: str,
        k: int = ...,
        *,
        rrf_k: int = ...,
        candidate_factor: int = ...,
        rerank: bool = ...,
        reranker: Any | None = ...,
        rerank_top: int = ...,
        rerank_gate: bool | None = ...,
        include_retired: bool = ...,
    ) -> list[Hit]: ...

    def hybrid_search_with_trace(
        self,
        query: str,
        k: int = ...,
        *,
        rrf_k: int = ...,
        candidate_factor: int = ...,
        rerank: bool = ...,
        reranker: Any | None = ...,
        rerank_top: int = ...,
        rerank_gate: bool | None = ...,
        include_retired: bool = ...,
    ) -> tuple[list[Hit], _SearchTrace]: ...

    def _hybrid_search_impl(
        self,
        query: str,
        k: int = ...,
        *,
        rrf_k: int = ...,
        candidate_factor: int = ...,
        rerank: bool = ...,
        reranker: Any | None = ...,
        rerank_top: int = ...,
        rerank_gate: bool | None = ...,
        trace: _SearchTrace | None,
        include_retired: bool = ...,
    ) -> list[Hit]: ...

    def _diagnose_lexical_rank(self, query: str, rowid: int) -> int | None: ...

    def _diagnose_dense_rank(self, query: str, rowid: int) -> int | Literal["beyond"] | None: ...

    def _diagnose_exact_rank(
        self,
        query: str,
        rowid: int,
        enabled: bool,
    ) -> tuple[int | None, int, bool]: ...

    def diagnose_target(
        self,
        query: str,
        target_id: str,
        *,
        max_tier: str,
        trace: _SearchTrace,
        final_rank: int | None,
        exclude_ids: Collection[str] = (),
    ) -> dict[str, Any]: ...

    def freshness(
        self, newest_hit_date: str, max_tier: str, *, exclude_ids: list[str] | None = None,
    ) -> dict[str, Any]: ...


class GraphProtocol(Protocol):
    """Methods GraphService (_graph.py) gives BrainIndex."""

    def _link_graph_cached(self) -> Any: ...

    def _entity_lexicon_cached(self) -> Any: ...

    def hybrid_search_graph(
        self,
        query: str,
        k: int = ...,
        *,
        rerank: bool = ...,
        rerank_top: int = ...,
        rrf_k: int = ...,
        depth: int = ...,
        graph_weight: float = ...,
        seed_flat_top: int = ...,
        flat_pool: int = ...,
        return_trace: bool = ...,
    ) -> list[Hit] | tuple[list[Hit], dict]: ...

    def _graph_hit(self, note_id: str) -> Hit | None: ...

    def _apply_rerank(
        self,
        query: str,
        hits: list[Hit],
        reranker: Any | None,
        rerank_top: int,
    ) -> list[Hit]: ...

    def _apply_rerank_with_scores(
        self,
        query: str,
        hits: list[Hit],
        reranker: Any | None,
        rerank_top: int,
    ) -> tuple[list[Hit], dict[str, tuple[float, int]], bool]: ...

    def _rerank_impl(
        self,
        query: str,
        hits: list[Hit],
        reranker: Any | None,
        rerank_top: int,
        *,
        collect_scores: bool,
    ) -> list[Hit] | tuple[list[Hit], dict[str, tuple[float, int]], bool]: ...

    def _rowid_of(self, note_id: str) -> int: ...


class ToolProtocol(Protocol):
    """Methods ToolService (_tools.py) gives BrainIndex."""

    def _grep_rows(self, include_retired: bool = ..., fts_q: str | None = ...) -> list[Any]: ...

    def _grep_snippet(self, line: str, rxs: list[Any], n: int = ...) -> str: ...

    def _grep_row_hit(
        self,
        r: Any,
        rxs: list[Any],
        multi: bool,
        over_budget: Callable[[], None],
        whole: bool = ...,
    ) -> dict[str, Any] | None: ...

    def grep(
        self,
        pattern: str,
        *,
        k: int = ...,
        ignore_case: bool = ...,
        regex: bool = ...,
        max_tier: str | None = ...,
        include_retired: bool = ...,
        exclude_ids: Collection[str] = ...,
    ) -> list[dict[str, Any]]: ...

    def bases_query(
        self,
        filters: dict[str, str] | None = ...,
        *,
        k: int = ...,
        order_by: str = ...,
        latest_only: bool = ...,
        as_of: str | None = ...,
    ) -> list[dict[str, Any]]: ...

    def graph_expand(
        self,
        seeds: list[str],
        *,
        depth: int = ...,
        k: int = ...,
        use_ppr: bool = ...,
        extra_edges: list[tuple[str, str]] | None = ...,
        max_tier: str | None = ...,
        exclude_ids: list[str] | None = ...,
    ) -> dict[str, Any]: ...

    def get(self, note_id: str) -> dict[str, Any] | None: ...

    def recent(self, limit: int = ..., *, include_retired: bool = ...) -> list[dict[str, Any]]: ...

    def near_dup(self, *, min_score: float = ..., k: int = ...) -> list[dict[str, Any]]: ...

    def stale_wikilink_targets(self) -> list[dict[str, Any]]: ...

    def revisit_sample(self, *, today: Any = ..., k: int = ...) -> list[dict[str, Any]]: ...

    def unclassified_notes(self, *, k: int = ...) -> list[dict[str, Any]]: ...

    def stats(self) -> dict[str, Any]: ...


class LanguageCensusProtocol(Protocol):
    """Methods LanguageCensusService (_language_census.py) gives BrainIndex."""

    def language_census(self, *, refresh: bool = ..., detail: bool = ...) -> dict[str, Any]: ...

    def _refresh_language_census(self) -> dict[str, Any]: ...


class IndexHost(
    ConnectionProtocol,
    SchemaProtocol,
    PlanningProtocol,
    LifecycleProtocol,
    RecordProtocol,
    ZoneProtocol,
    IdentityProtocol,
    FamilyProtocol,
    SearchProtocol,
    GraphProtocol,
    ToolProtocol,
    LanguageCensusProtocol,
    Protocol,
):
    """What a service may reach on its host: every BrainIndex member.

    Services call each other only through the facade, so an instance-level
    ``monkeypatch.setattr(idx, name, fake)`` reaches every internal caller.
    """

    _concealment_column: bool | None
    _conn: sqlite3.Connection | None
    _embedder: Embedder | None
    _entity_lex: Any | None
    _frontmatter_column: bool | None
    _identity_owner_cache: dict[str, tuple[frozenset[int], frozenset[int], frozenset[int]]]
    _link_graph: Any | None
    _literal_text_cache: dict[int, tuple[str, str]]
    _rerank_executor: concurrent.futures.ThreadPoolExecutor | None
    _rerank_failure_logged: bool
    _reranker_cache: tuple[str, Any] | None
    _search_today_cache: tuple[float, _dt.date] | None
    _title_phrase_match_cache: dict[str, dict[int, dict[str, Any]]]
    _title_phrase_records_cache: tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]] | None
    _vault_root_meta: str | None
    _vault_root_meta_loaded: bool
    backend: VectorBackend
    db_path: Path
    read_only: bool
    _seen_ids: set[str] | None
    _source_zone_cache: dict[tuple[str, int], str | None]
    _zone_config_warned: set[str]
    _zone_weights: dict[str, float]
    CONCEALMENT_COL: str
    FRONTMATTER_COL: str
    _DEFAULT_ZONE_WEIGHTS: dict[str, float]
    _ZONE_SCOPES: tuple[str, ...]
    _ZONE_WEIGHT_MAX: float
    _ZONE_WEIGHT_MIN: float

    def _resolve_embedder(self, prefer: str) -> Embedder: ...

    def _write_retry(self) -> Callable[..., Any]: ...

    def _grep_has_timeout(self) -> bool: ...

    def _grep_engine(self) -> Any: ...

    def _grep_bounded_search(self, compiled: Any, text: str) -> Any: ...
