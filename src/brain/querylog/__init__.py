"""Host-contained real-query capture, replay, and retention (ADR-0008 §4).

The ledger deliberately lives beside the *live* host index, never beneath a
vault or its ``.brain`` runtime tree.  It contains raw queries, so role checks
alone are not a sufficient control: every write resolves symlinks and refuses
an unsafe location before a byte of query text is written.

This module has three small public seams:

``capture_post_egress``
    Best-effort append of an already-gated response.  It is safe to call on
    every post-egress frontend path: failures are recorded locally and never
    fail the search itself.
``replay``
    Host-side report over an existing JSONL month file.  It never calls the
    capture seam, so evaluation cannot contaminate production traffic.
``status`` / ``prune_expired_months``
    Host health and maintenance folds.  VM callers return before resolving or
    touching any host ledger path.
"""
from __future__ import annotations

from typing import Any as Any, Iterable as Iterable

from .. import classification as cls  # noqa: F401
from .. import config as config, egress as egress
from . import _status as _querylog_status
from ._common import (
    VERSION as VERSION,
    ReplayDataError as ReplayDataError,
    _is_vm_role as _is_vm_role,
)
from ._store import (  # noqa: F401  (facade re-export)
    QUERY_LOG_DIRNAME as QUERY_LOG_DIRNAME,
    STATUS_DIRNAME as STATUS_DIRNAME,
    STATUS_FILENAME as STATUS_FILENAME,
    DEFAULT_RETENTION_MONTHS as DEFAULT_RETENTION_MONTHS,
    DEFAULT_STALE_DAYS as DEFAULT_STALE_DAYS,
    _FALSE_VALUES as _FALSE_VALUES,
    _MONTH_NAME_LEN as _MONTH_NAME_LEN,
    _VOLATILE_STATUS as _VOLATILE_STATUS,
    _APPEND_THREAD_LOCK as _APPEND_THREAD_LOCK,
    _utc_now as _utc_now,
    _iso_z as _iso_z,
    _inside as _inside,
    _is_owner_only_dir as _is_owner_only_dir,
    _is_owner_only_file as _is_owner_only_file,
    _secure_dir as _secure_dir,
    _secure_fd as _secure_fd,
    _enabled_by_env as _enabled_by_env,
    capture_requested as capture_requested,
    _resolve_location as _resolve_location,
    _state_dir as _state_dir,
    _state_path as _state_path,
    _state_key as _state_key,
    _load_state as _load_state,
    _current_state as _current_state,
    _write_all as _write_all,
    APPEND_LOCK_WAIT_S as APPEND_LOCK_WAIT_S,
    _try_append_lock as _try_append_lock,
    _release_append_lock as _release_append_lock,
    _write_state as _write_state,
    _note_failure as _note_failure,
    _note_success as _note_success,
    _month_file as _month_file,
    _month_files as _month_files,
    _parse_month as _parse_month,
    _retention_months as _retention_months,
    _stale_days as _stale_days,
    _month_cutoff as _month_cutoff,
    prune_expired_months as prune_expired_months,
)

_validate_record = _querylog_status._validate_record
capture_post_egress = _querylog_status.capture_post_egress
status = _querylog_status.status

# The digest helpers live in querylog_digest.py and the private replay engine
# in querylog_replay.py since the 2026-08-16 size ratchet; re-exported so
# every `brain.querylog.<name>` caller is unchanged.
from .digest import (  # noqa: E402,F401  (facade re-export)
    _normalise_fingerprint as _normalise_fingerprint,
    _rerank_mode as _rerank_mode,
    _safe_digest as _safe_digest,
    _safe_float as _safe_float,
    _safe_top as _safe_top,
    empty_digest as empty_digest,
    live_index_fingerprint as live_index_fingerprint,
    projection_from_gated as projection_from_gated,
)
from ._replay import (  # noqa: E402,F401  (facade re-export)
    _gated_dossier as _gated_dossier,
    _gated_hybrid as _gated_hybrid,
    _jaccard as _jaccard,
    _mean as _mean,
    _rank_movement as _rank_movement,
    _read_records as _read_records,
    _segment as _segment,
    replay as replay,
)
