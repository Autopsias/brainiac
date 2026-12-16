"""What the embedder adapter and the direct-ONNX embedders both need.

A leaf: ``embed`` and ``embed_onnx`` import from here, and ``embed``
re-exports every name.
"""
from __future__ import annotations

import math
import os


# Measured 2026-10-19: 4 threads match the all-cores wall time at ~40% of the CPU.
_DEFAULT_THREADS = 4


def _ort_threads() -> int | None:
    """Intra-op thread count for the ONNX session (S11 speed fix).

    Default: 4 threads (capped at the core count). More threads spin without
    cutting wall time; raise it for bulk work.
    Override via ``$BRAIN_EMBED_THREADS``."""
    raw = os.environ.get("BRAIN_EMBED_THREADS")
    if raw and raw.strip().isdigit():
        return int(raw)
    try:
        return min(_DEFAULT_THREADS, os.cpu_count() or _DEFAULT_THREADS)
    except Exception:  # fail-open: thread count is a tuning hint; None means library default  # noqa: BLE001 — returns None, so the library picks the thread count
        return None


def _ort_providers() -> list[str]:
    """ONNX Runtime execution providers for the embedder (S11 speed fix).

    Default CPU-only (the safe, reproducible path — and the one the eval
    gate ran on). On Apple Silicon, ``$BRAIN_EMBED_PROVIDERS=CoreMLExecutionProvider``
    opts into the Apple Neural Engine / GPU, which can be much faster for
    bulk encode — but CoreML compiles the model on first run and may fall
    back per-op, so it is OPT-IN, not the default. Comma-separate for a
    fallback chain (``CoreMLExecutionProvider,CPUExecutionProvider``)."""
    raw = os.environ.get("BRAIN_EMBED_PROVIDERS")
    if raw and raw.strip():
        return [p.strip() for p in raw.split(",") if p.strip()]
    return ["CPUExecutionProvider"]


def _embed_length_sorted(
    prepared: list[str], embed_fn, *, default_batch: int = 64,
) -> list[list[float]]:
    """Run a fastembed-style ``embed_fn(list_of_texts) -> generator of raw
    vectors`` over ``prepared`` in LENGTH-SORTED batches, returning the raw
    vectors in the ORIGINAL input order.

    Why (S11 speed finding): fastembed pads every item in one ``embed()`` call to
    the longest item in that call. On the real vault (mean chunk ~245 tokens,
    long tail to ~845) a single bulk call pads everything to ~845 -> ~3-5x wasted
    compute. Sorting by length and encoding in fixed-size batches means each
    forward pass pads only to its local max -> the waste collapses. Measured
    ~1.5x on the real vault (more on heavier-tailed corpora); the sort itself is
    negligible vs encoding. Applies to EVERY embedder, including the incumbent
    e5-small — a model-independent win. Batch size via ``$BRAIN_EMBED_BATCH``
    (the model spec supplies the default; on CPU, bigger is not always better)."""
    n = len(prepared)
    if n <= 1:
        return _embed_exact(prepared, embed_fn)
    order = sorted(range(n), key=lambda i: len(prepared[i]))
    batch = int(os.environ.get("BRAIN_EMBED_BATCH", str(default_batch)))
    if batch < 1:
        raise ValueError(f"BRAIN_EMBED_BATCH must be a positive integer, got {batch}")
    by_index: dict[int, list[float]] = {}
    for i in range(0, n, batch):
        idxs = order[i : i + batch]
        by_index.update(zip(idxs, _embed_exact([prepared[j] for j in idxs], embed_fn)))
    return [by_index[j] for j in range(n)]


def _embed_exact(texts: list[str], embed_fn) -> list[list[float]]:
    """One vector per input, or raise: a short batch must never reach the index."""
    vecs = [list(v) for v in embed_fn(texts)]
    if len(vecs) != len(texts):
        raise RuntimeError(f"embedder returned {len(vecs)} vectors for {len(texts)} inputs")
    return vecs


def _l2_normalise(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        out = [0.0] * len(vec)
        out[0] = 1.0
        return out
    return [v / norm for v in vec]


class EmbedderUnavailable(RuntimeError):
    """Raised when the requested embedder backend is not importable/usable."""
