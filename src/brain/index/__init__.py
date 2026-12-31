"""Stable brain.index import facade."""
from __future__ import annotations

from ._settings import (
    EXACT_FULL_CAP as EXACT_FULL_CAP,
    EXACT_PARTIAL_CAP as EXACT_PARTIAL_CAP,
    EXACT_WEIGHT_COLLIDING_FULL as EXACT_WEIGHT_COLLIDING_FULL,
    EXACT_WEIGHT_PARTIAL_TITLE as EXACT_WEIGHT_PARTIAL_TITLE,
    EXACT_WEIGHT_UNIQUE_FULL as EXACT_WEIGHT_UNIQUE_FULL,
    FAMILY_MIN_BODY,
    GREP_REGEX_TIMEOUT_S as GREP_REGEX_TIMEOUT_S,
    INDEX_FORMAT_VERSION,
    MAX_GREP_PATTERN_LEN as MAX_GREP_PATTERN_LEN,
    RRF_K_EXACT, RRF_K_FUSE, SCHEMA_VERSION, GrepPatternError,
    _GREP_HAS_TIMEOUT, _TEMPORAL_INTENT_RE, _boilerplate_patterns,
    _env_float, _family_collapse_enabled, _family_min_body, _fusion_k_from_env,
    _grep_bounded_search_impl, _grep_engine, _matches_boilerplate_pattern,
    _recency_factor, _today, rerank_gate_enabled,
)
from ._models import Hit, _ExactLeg, _FamilyCollapse, _NotePlan, _ResumeState, _SearchTrace
from ..runtime.dbretry import with_write_retry
from ..retrieval.embed import get_embedder
import concurrent.futures
import datetime as _dt
import sqlite3
from collections.abc import Collection
from pathlib import Path
from typing import Any, Callable, Literal

from .. import config
from ..notes import Note
from ..retrieval.embed import Embedder
from ..retrieval.rerank import RERANK_TOP_DEFAULT
from ..retrieval.vectors import VectorBackend, get_backend
from ._connection import ConnectionService
from ._schema import SchemaService
from ._planning import PlanningService
from ._lifecycle import LifecycleService
from ._records import RecordService
from ._zones import ZoneService
from ._identity import IdentityService
from ._search import SearchService
from ._graph import GraphService
from ._tools import ToolService
from ._language_census import LanguageCensusService
from .protocols import (
    ConnectionProtocol,
    SchemaProtocol,
    PlanningProtocol,
    LifecycleProtocol,
    RecordProtocol,
    ZoneProtocol,
    IdentityProtocol,
    SearchProtocol,
    GraphProtocol,
    ToolProtocol,
    LanguageCensusProtocol,
)


def _grep_bounded_search(compiled, text: str):
    """Preserve the public grep timeout seam."""
    return _grep_bounded_search_impl(compiled, text, has_timeout=_GREP_HAS_TIMEOUT)


class BrainIndex:
    """Derived-index facade composed from typed services (see ``protocols.py``).

    Each method delegates to one collaborator or index stage. Collaborators
    reach each other only back through this facade, so patching a method on an
    instance (or the class) changes it for every internal caller.
    """

    _DEFAULT_ZONE_WEIGHTS: dict[str, float] = {}
    _ZONE_WEIGHT_MIN: float = 1e-6
    _ZONE_WEIGHT_MAX: float = 1e6
    _ZONE_SCOPES: tuple[str, ...] = ("all", "semantic_only")
    CONCEALMENT_COL: str = "concealment"
    FRONTMATTER_COL: str = "frontmatter"
    # Set lazily by services and stages; annotation only, so a
    # getattr(self, name, None) still finds them absent until first use.
    _seen_ids: set[str] | None
    _source_zone_cache: dict[tuple[str, int], str | None]
    _zone_config_warned: set[str]
    _zone_weights: dict[str, float]

    def __init__(
        self,
        db_path: Path | None = None,
        backend: VectorBackend | None = None,
        embedder: Embedder | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self._wire_services()
        self.db_path = Path(db_path) if db_path else config.index_path()
        self.backend: VectorBackend = backend or get_backend("auto")
        # $BRAIN_EMBEDDER overrides embedder selection (auto|hash|arctic|catalog);
        # default auto. CI + air-gapped validation force "hash" (offline, no model
        # download), per get_embedder's contract — same one-line swap tests use.
        # None ⇒ resolved LAZILY on first use (the `embedder` property below):
        # constructing the index must never die on a missing embedder, or
        # DV-03's fail-closed ($BRAIN_REQUIRE_REAL_EMBEDDER, defaulted on the
        # VM leg) bites verbs that never embed — capture/draft-capture, grep,
        # bases-query — instead of only the semantic path as documented.
        self._embedder: Embedder | None = embedder
        # Cache the reranker on the index instance so the ONNX session is loaded
        # ONCE, not on every _apply_rerank call. Without this, qwen3-embed's
        # TextCrossEncoder reloads the 573MB ONNX model per query (S11 finding),
        # making rerank-bound eval pathologically slow. The cache is keyed on the
        # resolved model id so a model change is honoured.
        self._reranker_cache: tuple[str, Any] | None = None
        # Logged once (not per query) when a RESOLVED reranker's .rerank() call
        # itself raises -- distinct from "no model available" (that path never
        # reaches rerank(), since get_reranker() already returned a NoopReranker
        # and applied is already False before any try/except). A real crash
        # here was previously indistinguishable from "reranking made no
        # difference": the skippable contract (RET-02) must still degrade to
        # identity, but doing so silently hid a real bug (BL-02) as a null
        # delta. See the except block in _rerank_impl.
        self._rerank_failure_logged = False
        # BR-03 circuit breaker: a single persistent worker thread that every
        # rerank call is submitted to, so a call can be TIMED OUT from the
        # caller's side (see _rerank_impl). Lazily created on first rerank —
        # constructing the index must never spin up a thread pool no one asked
        # for. Not a process pool (nothing here needs one): a slow ONNX call
        # cannot be killed, only abandoned, and a single background thread is
        # enough to abandon it in.
        self._rerank_executor: "concurrent.futures.ThreadPoolExecutor | None" = None
        # Multi-hop retrieval (RET-06) caches: the wikilink graph and the entity
        # lexicon are both derived from the immutable ``notes`` table, so build
        # them once per index lifetime (not per query). None until first use.
        self._link_graph: Any | None = None
        self._entity_lex: Any | None = None
        # ADR-0008's title-phrase tier verifies candidate titles itself instead
        # of trusting FTS token-OR semantics. Cache both the small immutable
        # projection and a token -> title-record prefilter per index generation:
        # the prefilter only narrows candidates; the contiguous phrase check is
        # still the authority. Rebuild/sync invalidate it before any mutation.
        self._title_phrase_records_cache: tuple[
            list[dict[str, Any]], dict[str, list[dict[str, Any]]]
        ] | None = None
        # Identity and title-phrase *membership* are immutable for one index
        # generation.  Cache them separately from exact-leg ordering: the
        # latter deliberately remains live to zone/env configuration and the
        # source-zone mtime checks in ``_exact_tiebreak``.  This keeps repeated
        # searches cheap without making a configuration change appear stale.
        self._identity_owner_cache: dict[
            str, tuple[frozenset[int], frozenset[int], frozenset[int]]
        ] = {}
        self._title_phrase_match_cache: dict[str, dict[int, dict[str, Any]]] = {}
        # Keyword-exact evidence needs literal checks against title and body.
        # Notes are immutable for an index generation, so cache their normalized
        # search text by rowid and clear it before rebuild/sync mutations.
        self._literal_text_cache: dict[int, tuple[str, str]] = {}
        # ``date.today()`` is a syscall on the supported macOS runtime.  The
        # recency prior needs day-level, not sub-minute, precision, so retain a
        # bounded cache for ordinary wall-clock searches.  ``BRAIN_NOW`` stays
        # uncached to preserve deterministic tests and explicit operator
        # overrides immediately.
        self._search_today_cache: tuple[float, _dt.date] | None = None
        # read_only is the VM-leg posture (S06): the connection is opened
        # ``mode=ro`` so the engine CANNOT open WAL or mutate the index. Any
        # write raises ``sqlite3.OperationalError`` (attempt to write a readonly
        # database) and no ``-wal``/``-shm`` sidecar is ever created.
        self.read_only = read_only
        # M-3b: does this index carry the `concealment` column? Resolved
        # lazily by `_concealment_sql` (which migrates a pre-column index
        # in place) and reset with the connection, since `rebuild` points
        # `db_path` at a staging file mid-flight.
        self._concealment_column: bool | None = None
        # PV-01: same question for the `frontmatter` column. Unlike
        # `concealment` this one rides a SCHEMA_VERSION bump, so a stale index
        # is rebuilt rather than migrated in place — the flag only keeps a
        # READ-ONLY published snapshot that predates the bump from raising
        # `no such column` before the host republishes.
        self._frontmatter_column: bool | None = None
        # SF-02: the vault root THIS INDEX was built from (meta key
        # "vault_root"), cached like the two flags above and reset with the
        # connection for the same reason — `rebuild` repoints `db_path`
        # mid-flight. Loaded lazily so a read never pays a meta lookup it
        # doesn't need.
        self._vault_root_meta: str | None = None
        self._vault_root_meta_loaded: bool = False
        self._conn: sqlite3.Connection | None = None

    def _wire_services(self) -> None:
        """Compose the collaborators; each reaches back only through ``self``."""
        self._connection: ConnectionProtocol = ConnectionService(self)
        self._schema: SchemaProtocol = SchemaService(self)
        self._planning: PlanningProtocol = PlanningService(self)
        self._lifecycle: LifecycleProtocol = LifecycleService(self)
        self._records: RecordProtocol = RecordService(self)
        self._zones: ZoneProtocol = ZoneService(self)
        self._identity: IdentityProtocol = IdentityService(self)
        self._search: SearchProtocol = SearchService(self)
        self._graph: GraphProtocol = GraphService(self)
        self._tools: ToolProtocol = ToolService(self)
        self._language_census: LanguageCensusProtocol = LanguageCensusService(self)

    def _resolve_embedder(self, prefer: str) -> Embedder:
        """Resolve the patchable public embedder seam."""
        return get_embedder(prefer)

    def _write_retry(self) -> Callable[..., Any]:
        """Resolve the patchable public retry seam."""
        return with_write_retry

    def _grep_has_timeout(self) -> bool:
        """Read the patchable public grep capability seam."""
        return _GREP_HAS_TIMEOUT

    def _grep_engine(self) -> Any:
        """Read the public regex-engine seam."""
        return _grep_engine

    def _grep_bounded_search(self, compiled: Any, text: str) -> Any:
        """Use the public bounded grep seam."""
        return _grep_bounded_search(compiled, text)

    # --- ConnectionService (_connection.py) ---

    @property
    def embedder(self) -> Embedder:
        return self._connection.embedder

    @property
    def conn(self) -> sqlite3.Connection:
        return self._connection.conn

    def close(self) -> None:
        return self._connection.close()

    # --- SchemaService (_schema.py) ---

    def _create_schema(self) -> None:
        return self._schema._create_schema()

    def _concealment_sql(self) -> str:
        return self._schema._concealment_sql()

    def _frontmatter_sql(self) -> str:
        return self._schema._frontmatter_sql()

    def _index_vault_root(self) -> str | None:
        return self._schema._index_vault_root()

    def _vault_path(self, abs_path: str | None) -> str:
        return self._schema._vault_path(abs_path)

    def _notes_columns(self) -> set[str]:
        return self._schema._notes_columns()

    def _refuse_accidental_hash_stamp(self) -> None:
        return self._schema._refuse_accidental_hash_stamp()

    def _set_meta(self, k: str, v: str) -> None:
        return self._schema._set_meta(k, v)

    def get_meta(self, k: str) -> str | None:
        return self._schema.get_meta(k)

    def _schema_ready(self) -> bool:
        return self._schema._schema_ready()

    def model_matches(self) -> bool:
        return self._schema.model_matches()

    # --- PlanningService (_planning.py) ---

    def _next_rowid(self, table: str) -> int:
        return self._planning._next_rowid(table)

    def _plan_note(self, note: Note, note_rowid: int) -> _NotePlan:
        return self._planning._plan_note(note, note_rowid)

    def _write_planned(self, plan: '_NotePlan', vecs: list[list[float]], chunk_rowid: int) -> int:
        return self._planning._write_planned(plan, vecs, chunk_rowid)

    def _insert_note(self, note: Note, note_rowid: int, chunk_rowid: int) -> int:
        return self._planning._insert_note(note, note_rowid, chunk_rowid)

    def _delete_note(self, note_rowid: int) -> None:
        return self._planning._delete_note(note_rowid)

    # --- LifecycleService (_lifecycle.py) ---

    def _staging_paths(self) -> tuple[Path, Path]:
        return self._lifecycle._staging_paths()
    _vault_fingerprint = staticmethod(LifecycleService._vault_fingerprint)
    _vault_fingerprint_projection = staticmethod(LifecycleService._vault_fingerprint_projection)

    def rebuild(
        self,
        vault: Path,
        *,
        json_mode: bool = False,
        signed_hashes: dict[str, str] | None = None,
        dispositions: dict[str, dict] | None = None,
    ) -> dict[str, Any]:
        return self._lifecycle.rebuild(
            vault, json_mode=json_mode,
            signed_hashes=signed_hashes, dispositions=dispositions,
        )

    def _finalize_rebuild(self, tmp_path: Path, manifest_path: Path, orig_db_path: Path) -> None:
        return self._lifecycle._finalize_rebuild(tmp_path, manifest_path, orig_db_path)

    def _rebuild_impl(
        self,
        vault: Path,
        *,
        resume: '_ResumeState | None' = None,
        json_mode: bool = False,
        guard: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._lifecycle._rebuild_impl(
            vault, resume=resume, json_mode=json_mode, guard=guard)

    def sync(
        self,
        vault: Path,
        *,
        json_mode: bool = False,
        signed_hashes: dict[str, str] | None = None,
        dispositions: dict[str, dict] | None = None,
    ) -> dict[str, Any]:
        return self._lifecycle.sync(
            vault,
            json_mode=json_mode,
            signed_hashes=signed_hashes,
            dispositions=dispositions,
        )

    # --- RecordService (_records.py) ---

    def _note_row(self, rowid: int) -> dict[str, Any] | None:
        return self._records._note_row(rowid)
    _snippet = staticmethod(RecordService._snippet)

    # --- ZoneService (_zones.py) ---

    def _zone_config_warning(self, var: str, problems: list[str]) -> None:
        return self._zones._zone_config_warning(var, problems)

    def _zone_factor(self, key: object, value: object, problems: list[str]) -> float | None:
        return self._zones._zone_factor(key, value, problems)

    def _zone_weight(self, zone: str) -> float:
        return self._zones._zone_weight(zone)

    def _zone_prior_active(self) -> bool:
        return self._zones._zone_prior_active()

    def _zone_scope(self) -> str:
        return self._zones._zone_scope()

    def _resolve_zone(self, zone_col: str, path: str) -> str:
        return self._zones._resolve_zone(zone_col, path)

    def _today_for_search(self) -> _dt.date:
        return self._zones._today_for_search()

    # --- IdentityService (_identity.py) ---
    _fusion_k = staticmethod(IdentityService._fusion_k)
    _exact_leg_enabled = staticmethod(IdentityService._exact_leg_enabled)
    _valid_time_sort_value = staticmethod(IdentityService._valid_time_sort_value)

    def _exact_tiebreak(self, record: dict[str, Any]) -> tuple[int, float, int, str]:
        return self._identity._exact_tiebreak(record)
    _title_phrase_tokens_eligible = staticmethod(IdentityService._title_phrase_tokens_eligible)
    _literal_keyword_pattern = staticmethod(IdentityService._literal_keyword_pattern)
    _literal_keyword_match_pattern = staticmethod(IdentityService._literal_keyword_match_pattern)

    def _literal_keyword_match_cached(
        self,
        verifier: Any,
        rowid: int,
        title: str,
        body: str,
    ) -> bool:
        return self._identity._literal_keyword_match_cached(verifier, rowid, title, body)

    def _literal_keyword_match(self, query: str, title: str, body: str) -> bool:
        return self._identity._literal_keyword_match(query, title, body)

    def _exact_leg(self, query: str, rrf_k: int) -> _ExactLeg:
        return self._identity._exact_leg(query, rrf_k)
    _exact_weight = staticmethod(IdentityService._exact_weight)

    def _evidence_from_exact(self, exact: _ExactLeg, rid: int) -> str | None:
        return self._identity._evidence_from_exact(exact, rid)
    _create_safety_from_evidence = staticmethod(IdentityService._create_safety_from_evidence)

    def identity_egress_redacted_ids(
        self, query: str, max_tier: str, *, exclude_ids: Collection[str] = (),
    ) -> set[str]:
        return self._identity.identity_egress_redacted_ids(
            query, max_tier, exclude_ids=exclude_ids)

    def annotate_create_safety(
        self,
        query: str,
        surfaced: list[dict[str, Any]],
        max_tier: str,
        *,
        exclude_ids: Collection[str] = (),
    ) -> set[str]:
        return self._identity.annotate_create_safety(
            query, surfaced, max_tier, exclude_ids=exclude_ids)

    def _normalize_collision_slots(self, hits: list[Hit], collision_order: list[int]) -> list[Hit]:
        return self._identity._normalize_collision_slots(hits, collision_order)

    # --- Duplicate families (index_stages/duplicate_families.py) ---

    def _collapse_duplicate_families(
        self,
        lex: list[int],
        dense: list[int],
        exact: '_ExactLeg',
    ) -> _FamilyCollapse:
        """Collapse HYG-01 duplicate families before scoring the legs."""
        from ..index_stages.duplicate_families import collapse_duplicate_families

        return collapse_duplicate_families(
            self,
            lex,
            dense,
            exact,
            enabled=_family_collapse_enabled(),
            min_body=_family_min_body(),
            collapse_factory=_FamilyCollapse,
        )

    # --- SearchService (_search.py) ---

    def _lexical_ranked(self, query: str, n: int) -> list[int]:
        return self._search._lexical_ranked(query, n)

    def decision_layer_hits(self, query: str, k: int = 8) -> list['Hit']:
        return self._search.decision_layer_hits(query, k)

    def _dense_ranked(
        self,
        query: str,
        n: int,
    ) -> tuple[list[int], dict[int, str], dict[int, int], dict[int, float]]:
        return self._search._dense_ranked(query, n)

    def search(self, query: str, k: int = 10) -> list[Hit]:
        return self._search.search(query, k)

    def hybrid_search(
        self,
        query: str,
        k: int = 10,
        *,
        rrf_k: int = 60,
        candidate_factor: int = 8,
        rerank: bool = False,
        reranker: Any | None = None,
        rerank_top: int = RERANK_TOP_DEFAULT,
        rerank_gate: bool | None = None,
        include_retired: bool = False,
    ) -> list[Hit]:
        return self._search.hybrid_search(
            query,
            k,
            rrf_k=rrf_k,
            candidate_factor=candidate_factor,
            rerank=rerank,
            reranker=reranker,
            rerank_top=rerank_top,
            rerank_gate=rerank_gate,
            include_retired=include_retired,
        )

    def hybrid_search_with_trace(
        self,
        query: str,
        k: int = 10,
        *,
        rrf_k: int = 60,
        candidate_factor: int = 8,
        rerank: bool = False,
        reranker: Any | None = None,
        rerank_top: int = RERANK_TOP_DEFAULT,
        rerank_gate: bool | None = None,
        include_retired: bool = False,
    ) -> tuple[list[Hit], _SearchTrace]:
        return self._search.hybrid_search_with_trace(
            query,
            k,
            rrf_k=rrf_k,
            candidate_factor=candidate_factor,
            rerank=rerank,
            reranker=reranker,
            rerank_top=rerank_top,
            rerank_gate=rerank_gate,
            include_retired=include_retired,
        )

    def _hybrid_search_impl(
        self,
        query: str,
        k: int = 10,
        *,
        rrf_k: int = 60,
        candidate_factor: int = 8,
        rerank: bool = False,
        reranker: Any | None = None,
        rerank_top: int = RERANK_TOP_DEFAULT,
        rerank_gate: bool | None = None,
        trace: _SearchTrace | None,
        include_retired: bool = False,
    ) -> list[Hit]:
        return self._search._hybrid_search_impl(
            query,
            k,
            rrf_k=rrf_k,
            candidate_factor=candidate_factor,
            rerank=rerank,
            reranker=reranker,
            rerank_top=rerank_top,
            rerank_gate=rerank_gate,
            trace=trace,
            include_retired=include_retired,
        )

    def _diagnose_lexical_rank(self, query: str, rowid: int) -> int | None:
        return self._search._diagnose_lexical_rank(query, rowid)

    def _diagnose_dense_rank(self, query: str, rowid: int) -> int | Literal["beyond"] | None:
        return self._search._diagnose_dense_rank(query, rowid)

    def _diagnose_exact_rank(
        self,
        query: str,
        rowid: int,
        enabled: bool,
    ) -> tuple[int | None, int, bool]:
        return self._search._diagnose_exact_rank(query, rowid, enabled)

    def diagnose_target(
        self,
        query: str,
        target_id: str,
        *,
        max_tier: str,
        trace: _SearchTrace,
        final_rank: int | None,
        exclude_ids: Collection[str] = (),
    ) -> dict[str, Any]:
        return self._search.diagnose_target(
            query,
            target_id,
            max_tier=max_tier,
            trace=trace,
            final_rank=final_rank,
            exclude_ids=exclude_ids,
        )

    def freshness(self, newest_hit_date: str, max_tier: str, *, exclude_ids: list[str] | None=None) -> dict[str, Any]:
        return self._search.freshness(newest_hit_date, max_tier, exclude_ids=exclude_ids)

    # --- GraphService (_graph.py) ---

    def _link_graph_cached(self) -> Any:
        return self._graph._link_graph_cached()

    def _entity_lexicon_cached(self) -> Any:
        return self._graph._entity_lexicon_cached()

    def hybrid_search_graph(
        self,
        query: str,
        k: int = 10,
        *,
        rerank: bool = False,
        rerank_top: int = RERANK_TOP_DEFAULT,
        rrf_k: int = 60,
        depth: int = 2,
        graph_weight: float = 0.5,
        seed_flat_top: int = 3,
        flat_pool: int = 30,
        return_trace: bool = False,
    ) -> list[Hit] | tuple[list[Hit], dict]:
        return self._graph.hybrid_search_graph(
            query,
            k,
            rerank=rerank,
            rerank_top=rerank_top,
            rrf_k=rrf_k,
            depth=depth,
            graph_weight=graph_weight,
            seed_flat_top=seed_flat_top,
            flat_pool=flat_pool,
            return_trace=return_trace,
        )

    def _graph_hit(self, note_id: str) -> Hit | None:
        return self._graph._graph_hit(note_id)

    def _apply_rerank(
        self,
        query: str,
        hits: list[Hit],
        reranker: Any | None,
        rerank_top: int,
    ) -> list[Hit]:
        return self._graph._apply_rerank(query, hits, reranker, rerank_top)

    def _apply_rerank_with_scores(
        self,
        query: str,
        hits: list[Hit],
        reranker: Any | None,
        rerank_top: int,
    ) -> tuple[list[Hit], dict[str, tuple[float, int]], bool]:
        return self._graph._apply_rerank_with_scores(query, hits, reranker, rerank_top)

    def _rerank_impl(
        self,
        query: str,
        hits: list[Hit],
        reranker: Any | None,
        rerank_top: int,
        *,
        collect_scores: bool,
    ) -> list[Hit] | tuple[list[Hit], dict[str, tuple[float, int]], bool]:
        return self._graph._rerank_impl(
            query,
            hits,
            reranker,
            rerank_top,
            collect_scores=collect_scores,
        )

    def _rowid_of(self, note_id: str) -> int:
        return self._graph._rowid_of(note_id)

    # --- ToolService (_tools.py) ---

    def _grep_rows(self, include_retired: bool = False, fts_q: str | None = None) -> list[Any]:
        return self._tools._grep_rows(include_retired, fts_q)

    def _grep_snippet(self, line: str, rxs: list[Any], n: int = 160) -> str:
        return self._tools._grep_snippet(line, rxs, n)

    def _grep_row_hit(
        self,
        r: Any,
        rxs: list[Any],
        multi: bool,
        over_budget: Callable[[], None],
        whole: bool = False,
    ) -> dict[str, Any] | None:
        return self._tools._grep_row_hit(r, rxs, multi, over_budget, whole)

    def grep(
        self,
        pattern: str,
        *,
        k: int = 20,
        ignore_case: bool = True,
        regex: bool = False,
        max_tier: str | None = None,
        include_retired: bool = False,
        exclude_ids: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        return self._tools.grep(
            pattern,
            k=k,
            ignore_case=ignore_case,
            regex=regex,
            max_tier=max_tier,
            include_retired=include_retired,
            exclude_ids=exclude_ids,
        )

    def bases_query(
        self,
        filters: dict[str, str] | None = None,
        *,
        k: int = 50,
        order_by: str = 'updated',
        latest_only: bool = False,
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._tools.bases_query(
            filters,
            k=k,
            order_by=order_by,
            latest_only=latest_only,
            as_of=as_of,
        )

    def graph_expand(
        self,
        seeds: list[str],
        *,
        depth: int = 2,
        k: int = 10,
        use_ppr: bool = True,
        extra_edges: list[tuple[str, str]] | None = None,
        max_tier: str | None = None,
        exclude_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._tools.graph_expand(
            seeds,
            depth=depth,
            k=k,
            use_ppr=use_ppr,
            extra_edges=extra_edges,
            max_tier=max_tier,
            exclude_ids=exclude_ids,
        )

    def get(self, note_id: str) -> dict[str, Any] | None:
        return self._tools.get(note_id)

    def recent(self, limit: int = 10, *, include_retired: bool = False) -> list[dict[str, Any]]:
        return self._tools.recent(limit, include_retired=include_retired)

    def near_dup(self, *, min_score: float = 0.95, k: int = 5) -> list[dict[str, Any]]:
        return self._tools.near_dup(min_score=min_score, k=k)

    def stale_wikilink_targets(self) -> list[dict[str, Any]]:
        return self._tools.stale_wikilink_targets()

    def revisit_sample(self, *, today: Any = None, k: int = 10) -> list[dict[str, Any]]:
        return self._tools.revisit_sample(today=today, k=k)

    def unclassified_notes(self, *, k: int = 100) -> list[dict[str, Any]]:
        return self._tools.unclassified_notes(k=k)

    def stats(self) -> dict[str, Any]:
        return self._tools.stats()

    # --- LanguageCensusService (_language_census.py) ---

    def language_census(self, *, refresh: bool = False, detail: bool = False) -> dict[str, Any]:
        return self._language_census.language_census(refresh=refresh, detail=detail)

    def _refresh_language_census(self) -> dict[str, Any]:
        return self._language_census._refresh_language_census()

__all__ = [
    "BrainIndex", "GrepPatternError", "Hit", "RRF_K_EXACT", "RRF_K_FUSE",
    "SCHEMA_VERSION", "INDEX_FORMAT_VERSION", "FAMILY_MIN_BODY",
    "_ExactLeg", "_FamilyCollapse", "_NotePlan", "_ResumeState", "_SearchTrace",
    "_GREP_HAS_TIMEOUT", "_TEMPORAL_INTENT_RE", "_boilerplate_patterns",
    "_env_float", "_family_collapse_enabled", "_family_min_body", "_fusion_k_from_env",
    "_grep_bounded_search", "_grep_engine", "_matches_boilerplate_pattern",
    "_recency_factor", "_today", "rerank_gate_enabled", "with_write_retry", "get_embedder",
]
