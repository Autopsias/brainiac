"""Index ranking settings: re-exported from ``brain.index_stages.settings``.

The definitions live in index_stages so the stages never import the
brain.index package back (no import cycle).
"""
from ..index_stages.settings import (
    EXACT_FULL_CAP as EXACT_FULL_CAP,
    EXACT_PARTIAL_CAP as EXACT_PARTIAL_CAP,
    EXACT_WEIGHT_COLLIDING_FULL as EXACT_WEIGHT_COLLIDING_FULL,
    EXACT_WEIGHT_PARTIAL_TITLE as EXACT_WEIGHT_PARTIAL_TITLE,
    EXACT_WEIGHT_UNIQUE_FULL as EXACT_WEIGHT_UNIQUE_FULL,
    FAMILY_MIN_BODY as FAMILY_MIN_BODY,
    GREP_REGEX_TIMEOUT_S as GREP_REGEX_TIMEOUT_S,
    GrepPatternError as GrepPatternError,
    INDEX_FORMAT_VERSION as INDEX_FORMAT_VERSION,
    MAX_GREP_PATTERN_LEN as MAX_GREP_PATTERN_LEN,
    RRF_K_EXACT as RRF_K_EXACT,
    RRF_K_FUSE as RRF_K_FUSE,
    SCHEMA_VERSION as SCHEMA_VERSION,
    _DEFAULT_BOILERPLATE_PATTERNS as _DEFAULT_BOILERPLATE_PATTERNS,
    _GREP_HAS_TIMEOUT as _GREP_HAS_TIMEOUT,
    _TEMPORAL_INTENT_RE as _TEMPORAL_INTENT_RE,
    _boilerplate_patterns as _boilerplate_patterns,
    _env_float as _env_float,
    _family_collapse_enabled as _family_collapse_enabled,
    _family_min_body as _family_min_body,
    _fusion_k_from_env as _fusion_k_from_env,
    _grep_bounded_search_impl as _grep_bounded_search_impl,
    _grep_engine as _grep_engine,
    _matches_boilerplate_pattern as _matches_boilerplate_pattern,
    _recency_factor as _recency_factor,
    _today as _today,
    rerank_gate_enabled as rerank_gate_enabled,
)
