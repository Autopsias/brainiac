"""Reranker ADAPTER INTERFACE + a real cross-encoder + an identity fallback (RET-02).

A reranker is a precision booster: after the fused hybrid_search
(``brain.index.BrainIndex.hybrid_search``) produces a coarse top-N, a
cross-encoder re-scores each (query, passage) pair jointly and re-orders only
the top candidates (default window 20, ceiling 50). It is strictly skippable — every retrieval path runs
correctly with reranking switched OFF (``--no-rerank`` / ``BRAIN_RERANK_DISABLED=1``),
and degrades to the identity reranker (order preserved) whenever the model
runtime is unavailable OR a call exceeds its timeout budget (see
``rerank_timeout_seconds`` below).

BR-03 (owner ruling 2026-08-04): the CLI ships rerank ON by default at
``search``/``hybrid-search``. A second owner ruling the same day set the
default candidate window to **20** (ceiling still 50) — see
``RERANK_TOP_DEFAULT`` below, plus ``eval/FOLLOWUPS.md`` #4 (the ranking
measurement) and #6 (the latency measurement that moved the window).

Design of record: **Alibaba-NLP/gte-multilingual-reranker-base** (Apache-2.0,
multilingual, ~int8/ONNX). Like the Arctic embedder it is run locally over ONNX
(no PyTorch) via fastembed's ``TextCrossEncoder``; the model is loaded lazily on
first ``rerank`` so merely constructing the reranker is cheap and offline.

Two implementations satisfy the ``Reranker`` protocol:

  * ``OnnxReranker`` — the real cross-encoder via direct ONNX Runtime (see
                       ``brain.retrieval.rerank_onnx``). Raises ``RerankerUnavailable`` if
                       the runtime/model is absent.
  * ``NoopReranker`` — identity: returns candidates in their incoming order with
                       monotonically-decreasing synthetic scores. Always
                       available, network-free; the guaranteed fallback and the
                       "rerank skipped" path.

Because rerank is bounded to a small window (``RERANK_TOP_DEFAULT``, 20), its
latency is comparable to today's single rerank step regardless of corpus size.
The bound is what makes that true: cost is strongly super-linear in the window
on real note bodies (eval/FOLLOWUPS.md #6), not merely proportional.
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import os
import sys
import time
from typing import Any, Protocol, Sequence, runtime_checkable

from . import search_deadline


# Bound the rerank window: only the coarse top-N is re-scored, never the whole
# candidate set. Clamped to [RERANK_TOP_MIN, RERANK_TOP_MAX] at call sites.
#
# RERANK_TOP_MAX is the latency-vs-recall lever. The original [10,20] band
# assumed the bi-encoder already had the right doc near the top — TRUE for
# same-language queries, FALSE for CROSS-LINGUAL ones, where a relevant
# EN-content note can sit at fused rank 40+ (buried under same-language
# transcript chunks) and never enter a top-20 rerank window. A wide-candidate
# cross-encoder pass (top 100–200) is the standard agentic "retrieve broad →
# rerank" recovery for exactly that case, so the ceiling was once env-overridable (that
# variable was removed 2026-11-14). The cross-encoder re-scores the full note body, giving
# brain a whole-note signal at rerank time — the incumbent's structural
# advantage, recovered post-hoc.
#
# BR-03 (owner ruling 2026-08-04) raised the ceiling 20 -> 50 AND moved the
# default window to 50 with it. The CEILING stands. The DEFAULT was moved back
# to 20 the same day, by a second owner ruling, once the latency the first one
# rested on turned out to be wrong:
#
#   BR-03 chose 50 over 20 on "essentially the same clean latency, p50 5.6s vs
#   5.5s". That 5.6s/8.8s pair is, to the tenth of a second, the WINDOW-20 row
#   -- a window-20 sample labelled as window 50. The committed arms actually
#   measure window 50 at p50 68.0s / p95 188.4s, with 55 of 65 golden queries
#   (85%) exceeding the 30s caller timeout and therefore returning the BARE
#   pre-rerank ordering after a 30-second wait. Reproduced clean on two idle
#   machines (window 20: 8.2s / 11.9s; window 50: 74.6s / 28.1s), so contention
#   is not the explanation -- cost is strongly SUPER-linear in the window, and
#   the "the 50-candidate ONNX batch amortizes almost as well" premise is false
#   on this corpus. Full evidence: eval/FOLLOWUPS.md #6.
#
# Owner ruling 2026-08-04 (second): default window 20. It is the latency
# actually accepted (~5.5s p50 / 8.2s p95, zero timeouts), it reranks EVERY
# query instead of timing out on most of them, and quality you receive beats
# quality that expires. Window 50's better paper numbers (mrr@10 0.499 vs
# 0.411, hit@1 0.439 vs 0.349, recall@20 0.542 vs 0.423 -- see
# eval/FOLLOWUPS.md #4, still the correct RANKING analysis) are only reachable
# if a search is allowed to take a minute or more.
#
# The ceiling stays 50; the old BRAIN_RERANK_TOP / BRAIN_RERANK_MAX overrides
# were removed 2026-11-14.
RERANK_TOP_DEFAULT = 20


def rerank_enabled(requested: bool | None = None) -> bool:
    """Resolve the production rerank default and its global kill switch.

    ``None`` means the caller did not make a per-request choice: reranking is
    enabled unless ``$BRAIN_RERANK_DISABLED`` says otherwise.  An explicit
    boolean always wins.  Keeping this outside the CLI prevents another
    production surface (notably MCP) from silently falling back to bare
    retrieval while the CLI follows BR-03's quality-first default.
    """
    if requested is not None:
        return requested
    raw = os.environ.get("BRAIN_RERANK_DISABLED", "").strip().lower()
    return raw not in {"1", "true", "yes", "on"}
RERANK_TOP_MIN = 10
RERANK_TOP_MAX = 50

# The model of record. The original design named gte-multilingual-reranker-base,
# but that model is NOT in fastembed's TextCrossEncoder catalog (verified
# 2026-06-28 — TextCrossEncoder.list_supported_models()), so it cannot run in the
# chosen ONNX/no-PyTorch runtime. The of-record multilingual cross-encoder is now
# jina-reranker-v2-base-multilingual (in the fastembed catalog, ~1.1 GB int8/ONNX,
# CC-BY-NC for the weights — gate at deploy if commercial use is required). It
# scores cross-lingual (PT-query ↔ EN-passage) pairs correctly with a wide margin
# where the e5-small bi-encoder cannot.
GTE_RERANKER_MODEL_ID = "jinaai/jina-reranker-v2-base-multilingual"


def _resolve_reranker_model() -> str:
    """The reranker model id."""
    return GTE_RERANKER_MODEL_ID


@runtime_checkable
class Reranker(Protocol):
    model_id: str

    def rerank(self, query: str, passages: Sequence[str]) -> list[float]:
        """Return one relevance score per passage (higher = more relevant),
        aligned by index with ``passages``."""


class NoopReranker:
    """Identity reranker: preserves the incoming order.

    Emits descending synthetic scores so a stable sort by score is a no-op on the
    incoming order. This is the value returned whenever reranking is skipped or
    the real model runtime is unavailable — callers never special-case it.
    """

    model_id = "noop"

    def rerank(self, query: str, passages: Sequence[str]) -> list[float]:
        n = len(passages)
        # Descending, position-preserving scores: n, n-1, ... 1.
        return [float(n - i) for i in range(n)]


# The ONNX-Runtime-direct reranker adapter (gte-multilingual-reranker-base,
# the fully-open OPEN_DEFAULT_RERANKER of record) lives in ``brain.retrieval.rerank_onnx``
# — its own module since it carries the tokenizer/session plumbing that is
# unrelated to the fastembed-catalog adapters above. It also owns
# ``RerankerUnavailable``/``_ort_threads``/``_ort_providers``, so it never imports
# this module back. Re-exported so every existing
# ``from brain.retrieval.rerank import OnnxReranker`` (etc.) call site keeps working
# unchanged.
from .rerank_onnx import (  # noqa: E402
    OPEN_DEFAULT_RERANKER_MODEL_ID as OPEN_DEFAULT_RERANKER_MODEL_ID,
    OPEN_DEFAULT_RERANKER_ONNX as OPEN_DEFAULT_RERANKER_ONNX,
    OPEN_DEFAULT_RERANKER_REPO as OPEN_DEFAULT_RERANKER_REPO,
    OnnxReranker as OnnxReranker,
    RerankerUnavailable as RerankerUnavailable,
    _DEFAULT_THREADS as _DEFAULT_THREADS,
    _ort_providers as _ort_providers,
    _ort_threads as _ort_threads,
    _reranker_weights_cached as _reranker_weights_cached,
    warm_reranker_weights as warm_reranker_weights,
)


def get_reranker(prefer: str = "noop") -> Reranker:
    """Adapter selection.

    ``noop`` forces the identity fallback (the DEFAULT — reranking is OPT-IN at
    the call site, because even the open reranker is ~4 s/query on a corporate
    HP). ``onnx`` selects ``OnnxReranker`` — the fully-open model of record
    (gte-multilingual-reranker-base, Apache-2.0). ``auto`` uses the
    OnnxReranker when its weights are available, else noop.
    """
    env = os.environ.get("BRAIN_RERANKER_PREFER", "").strip().lower()
    if env in {"noop", "onnx"}:
        prefer = env  # eval/AB-test override: force a specific reranker
    if prefer == "noop":
        return NoopReranker()
    from .model_worker import wrap

    if prefer == "onnx":
        return wrap(_StampedOnnxReranker())
    # auto
    if OnnxReranker.available():
        return wrap(_StampedOnnxReranker())
    return NoopReranker()


def clamp_rerank_top(n: int) -> int:
    """Clamp the rerank window to [RERANK_TOP_MIN, RERANK_TOP_MAX]."""
    return max(RERANK_TOP_MIN, min(RERANK_TOP_MAX, n))


def rerank_timeout_seconds(passages: int = RERANK_TOP_DEFAULT) -> float:
    """Per-call wall-clock BUDGET FOR THE CALLER, not the compute (BR-03
    circuit breaker). An ONNX forward pass cannot be interrupted mid-call, so
    a caller that times out here has NOT stopped the reranker -- the worker
    thread keeps running to completion in the background and its result is
    simply discarded; only the CALLER's wait is bounded. See
    ``BrainIndex._rerank_impl`` for where this is enforced (a persistent
    single-worker executor + ``Future.result(timeout=...)`` -- no process
    pool, the existing skippable contract already covers the discard).

    Default: 30s, and unchanged by the 2026-08-04 window ruling -- the window
    moving 50 -> 20 is exactly what makes 30s a safety valve again. At the
    shipped default window (rerank_top=20) the 66-query golden set measures
    p50 5.5s / p95 8.2s, worst case 10.5s, with ZERO of 65 queries past even
    20s (eval/FOLLOWUPS.md #6). So 30s is ~5.4x the median and ~2.9x the
    SLOWEST query measured: it catches genuine degradation -- CPU contention,
    a stalled model, a pathological note -- rather than sitting on the routine
    path. (It emphatically was NOT a safety valve at window 50, where 85% of
    the same queries blew it and silently fell back to the bare ordering.
    That is the defect the window ruling fixed, not this constant.) A
    wider pass needs more, so above 20 passages the default grows in
    proportion (75s at 50, the one pass of a fused fan-out). An explicit
    ``$BRAIN_RERANK_TIMEOUT_S`` is used exactly. An open search deadline still
    caps either value (``_effective_rerank_timeout``)."""
    raw = os.environ.get("BRAIN_RERANK_TIMEOUT_S")
    if raw:
        try:
            v = float(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    return 30.0 * max(1.0, passages / RERANK_TOP_DEFAULT)


_FileStamp = tuple[int, int, int, int, int]
_SessionStamp = tuple[_FileStamp | None, _FileStamp | None, _FileStamp | None]


class _ModelChangedDuringLoad(RuntimeError):
    """Raised inside ``shared_model`` so a torn or stale load is never cached."""


def _stat_stamp(path: str) -> _FileStamp | None:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except OSError:
        return None


def _is_settled(stamp: _FileStamp | None) -> bool:
    """True when an unchanged stamp proves unchanged bytes, so content may be cached."""
    # Windows st_ctime is the creation time: a same-size rewrite can keep the stamp.
    # A file touched in the last 2 s can change again within one timestamp tick.
    if stamp is None or sys.platform == "win32":
        return False
    return time.time_ns() - max(stamp[3], stamp[4]) >= 2_000_000_000


def _files_stamp(onnx_path: str, base: str) -> _SessionStamp:
    return (
        _stat_stamp(onnx_path),
        _stat_stamp(onnx_path + "_data"),
        _stat_stamp(os.path.join(base, "tokenizer.json")),
    )


def _hf_cache_env() -> tuple[str, str]:
    return (
        os.environ.get("HF_HOME", ""),
        os.environ.get("HUGGINGFACE_HUB_CACHE", ""),
    )


def _invalidate_stale_rerank_sessions() -> bool:
    """Evict cached ONNX reranker sessions lacking a stamp or whose backing files changed."""
    from . import model_slot

    invalidated = False
    with model_slot._loaded_lock:
        for key in list(model_slot._loaded):
            if not (isinstance(key, tuple) and key and key[0] == "rerank"):
                continue
            stamped = len(key) == 6
            stale = not stamped or key[5] != _files_stamp(str(key[1]), str(key[2]))
            if stale:
                model_slot._loaded.pop(key, None)
                if stamped:
                    model_slot._key_locks.pop(key, None)
                invalidated = True
    return invalidated


class _StampedOnnxReranker(OnnxReranker):
    """OnnxReranker embedding the backing file stamp directly in its ``model_slot`` key."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._loaded_key: tuple[Any, ...] | None = None
        self._loaded_hf_env: tuple[str, str] | None = None

    def _clear_local_session(self) -> None:
        self._sess = self._tok = self._in_names = self._loaded_key = self._loaded_hf_env = None

    def _resolve_paths(self) -> tuple[str, str]:
        if self._local_dir:
            base = self._local_dir
            onnx_path = os.path.join(base, "model_quantized.onnx")
            if not os.path.exists(onnx_path):
                onnx_path = os.path.join(base, "model.onnx")
            return onnx_path, base
        from huggingface_hub import snapshot_download

        base = snapshot_download(
            self._hf_repo,
            allow_patterns=[self._onnx_file, self._onnx_file + "_data", "tokenizer*", "*.json"],
            local_files_only=True,
            revision=self._revision,
        )
        return os.path.join(base, self._onnx_file), base

    def _local_matches_live(self) -> bool:
        from . import model_slot

        key = self._loaded_key
        if self._sess is None or not (isinstance(key, tuple) and len(key) == 6):
            return False
        if not self._local_dir and self._loaded_hf_env != _hf_cache_env():
            return False
        onnx_path, base = str(key[1]), str(key[2])
        if self._local_dir and (onnx_path, base) != self._resolve_paths():
            return False
        if key[3] != _ort_threads() or key[4] != tuple(_ort_providers()):
            return False
        if key[5] != _files_stamp(onnx_path, base):
            return False
        with model_slot._loaded_lock:
            entry = model_slot._loaded.get(key)
        return isinstance(entry, tuple) and len(entry) == 2 and entry[0] is self._sess and entry[1] is self._tok

    def _ensure(self):
        from . import model_slot

        _invalidate_stale_rerank_sessions()
        if self._sess is not None and not self._local_matches_live():
            self._clear_local_session()
        if self._sess is not None:
            return self._sess
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except Exception as exc:  # pragma: no cover
            raise RerankerUnavailable("onnxruntime/tokenizers not importable for OnnxReranker") from exc
        try:
            for _ in range(2):
                hf_env = _hf_cache_env()
                onnx_path, base = self._resolve_paths()
                stamp = _files_stamp(onnx_path, base)
                key = ("rerank", onnx_path, base, _ort_threads(), tuple(_ort_providers()), stamp)

                def _checked_load(op: str = onnx_path, b: str = base, st: _SessionStamp = stamp):
                    loaded = self._load_session(ort, Tokenizer, op, b)
                    if _files_stamp(op, b) != st:
                        raise _ModelChangedDuringLoad()
                    return loaded

                try:
                    sess, tok = model_slot.shared_model(key, _checked_load)
                except _ModelChangedDuringLoad:
                    continue
                if _files_stamp(onnx_path, base) != stamp:
                    with model_slot._loaded_lock:
                        model_slot._loaded.pop(key, None)
                        model_slot._key_locks.pop(key, None)
                    continue
                self._in_names = [i.name for i in sess.get_inputs()]
                self._sess, self._tok, self._loaded_key, self._loaded_hf_env = sess, tok, key, hf_env
                return self._sess
        except RerankerUnavailable:
            raise
        except Exception as exc:  # pragma: no cover - model unavailable offline
            raise RerankerUnavailable(f"ONNX reranker {self.model_id!r} unavailable: {exc}") from exc
        raise RerankerUnavailable("ONNX reranker model files changed during load")


def _fmt_stamp(tag: str, stamp: _FileStamp | None) -> str:
    if stamp is None:
        return f"{tag}:missing"
    return f"{tag}:{stamp[0]}:{stamp[1]}:{stamp[2]}:{stamp[3]}:{stamp[4]}"


def _local_onnx_stamp(onnx_dir: str) -> str:
    if not onnx_dir:
        return ""
    tok_tag = _fmt_stamp("tok", _stat_stamp(os.path.join(onnx_dir, "tokenizer.json")))
    for name in ("model_quantized.onnx", "model.onnx"):
        onnx_path = os.path.join(onnx_dir, name)
        stamp = _stat_stamp(onnx_path)
        if stamp is not None:
            data_tag = _fmt_stamp("data", _stat_stamp(onnx_path + "_data"))
            return f"{_fmt_stamp(name, stamp)}|{data_tag}|{tok_tag}"
    return f"missing|{tok_tag}"


def _default_ort_threads() -> int | None:
    try:
        return min(_DEFAULT_THREADS, os.cpu_count() or _DEFAULT_THREADS)
    except Exception:  # noqa: BLE001 — matches rerank_onnx._ort_threads fail-open default
        return None


def _reranker_cache_key() -> str:
    """Build the cache key for ``index._reranker_cache``.

    Keeps bare ``model_id`` when settings match the defaults so stub tests
    that seed ``index._reranker_cache = ("stub", ...)`` remain valid, and
    includes any active override (preference, local dir/file stamp, threads,
    providers, worker mode) so a reused index reflects changes.
    """
    model_id = _resolve_reranker_model()
    prefer = os.environ.get("BRAIN_RERANKER_PREFER", "").strip().lower()
    if prefer not in {"noop", "onnx"}:
        prefer = ""
    onnx_dir = os.environ.get("BRAIN_RERANKER_ONNX_DIR", "").strip()
    threads = _ort_threads()
    threads_override = "" if threads == _default_ort_threads() else str(threads)
    providers = tuple(_ort_providers())
    providers_override = (
        "" if providers == ("CPUExecutionProvider",) else ",".join(providers)
    )
    from . import model_worker

    worker = "1" if model_worker._enabled else ""
    if not (prefer or onnx_dir or threads_override or providers_override or worker):
        return model_id
    stamp = _local_onnx_stamp(onnx_dir)
    return (
        f"{model_id}|prefer={prefer}|dir={onnx_dir}|stamp={stamp}"
        f"|threads={threads_override}|providers={providers_override}|worker={worker}"
    )


def resolve_cached_reranker(index: Any, supplied: Any | None = None) -> Any:
    """Resolve and cache the reranker instance on ``index`` when supported."""
    if supplied is not None:
        return supplied
    stale_weights = _invalidate_stale_rerank_sessions()
    cache_key = _reranker_cache_key()
    cache = getattr(index, "_reranker_cache", None)
    if (
        not stale_weights
        and isinstance(cache, tuple)
        and len(cache) == 2
        and cache[0] == cache_key
    ):
        cached = cache[1]
        from . import model_worker

        inner = model_worker.unwrap(cached)
        if not (isinstance(inner, _StampedOnnxReranker) and inner._sess is not None and not inner._local_matches_live()):
            return cached
    reranker = get_reranker("auto")
    if hasattr(index, "_reranker_cache"):
        index._reranker_cache = (cache_key, reranker)
    return reranker


def _warn_rerank_failure(index: Any, reranker: Any, detail: str) -> None:
    if getattr(index, "_rerank_failure_logged", False):
        return
    if hasattr(index, "_rerank_failure_logged"):
        index._rerank_failure_logged = True
    print(
        f"brain: WARNING — reranker {getattr(reranker, 'model_id', '?')!r} {detail}; "
        "falling back to unreranked order for this query. Later failures in this "
        "session are not logged again; count them from `rerank_applied` in the trace.",
        file=sys.stderr,
    )


def _get_rerank_executor(index: Any) -> concurrent.futures.ThreadPoolExecutor:
    executor = getattr(index, "_rerank_executor", None)
    if executor is None:
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="brain-rerank",
        )
        if hasattr(index, "_rerank_executor"):
            index._rerank_executor = executor
    return executor


def _effective_rerank_timeout(
    index: Any, reranker: Any, warn_on_failure: bool, passages: int
) -> float | None:
    timeout = rerank_timeout_seconds(passages)
    left = search_deadline.remaining()
    if left is not None and left <= 0:
        search_deadline.mark_hit()
        if warn_on_failure:
            _warn_rerank_failure(index, reranker, "skipped: the search deadline passed")
        return None
    return min(timeout, left) if left is not None else timeout


def run_reranker_bounded(
    index: Any,
    reranker: Any,
    query: str,
    passages: list[str],
    *,
    warn_on_failure: bool = True,
) -> tuple[list[float] | None, str]:
    """Run ``reranker.rerank`` on the shared per-index worker under the timeout budget.

    Returns ``(scores, status)`` where ``status`` is one of
    ``"applied"``, ``"unavailable"``, ``"timeout"``, or ``"error"``.
    """
    if isinstance(reranker, NoopReranker):
        return None, "unavailable"
    if not passages:
        return [], "applied"
    timeout = _effective_rerank_timeout(index, reranker, warn_on_failure, len(passages))
    if timeout is None:
        return None, "timeout"
    executor = _get_rerank_executor(index)
    try:
        ctx = contextvars.copy_context()

        def _invoke() -> Sequence[float]:
            return ctx.run(reranker.rerank, query, passages)

        future = executor.submit(_invoke)
        scores = [float(s) for s in future.result(timeout=timeout)]
        return (scores, "applied") if len(scores) == len(passages) else (None, "error")
    except concurrent.futures.TimeoutError:
        if search_deadline.expired():
            search_deadline.mark_hit()
        if warn_on_failure:
            _warn_rerank_failure(
                index,
                reranker,
                f"exceeded {timeout:.0f}s (the slow call keeps running in the "
                "background; its result is discarded)",
            )
        return None, "timeout"
    except Exception as exc:  # noqa: BLE001 — bounded fallback
        if warn_on_failure:
            _warn_rerank_failure(index, reranker, f"raised {type(exc).__name__}: {exc}")
        return None, "error"
