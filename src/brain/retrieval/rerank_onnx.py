"""The fully-open ONNX reranker of record (gte-multilingual-reranker-base)."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Sequence

from .model_slot import model_slot, shared_model

if TYPE_CHECKING:
    from onnxruntime import InferenceSession
    from tokenizers import Tokenizer


# Measured 2026-10-19: 4 threads match the all-cores wall time at ~40% of the CPU.
_DEFAULT_THREADS = 4


def _ort_threads() -> int | None:
    """Intra-op thread count for the reranker ONNX session (S11 speed fix).

    Default: 4 threads (capped at the core count). More threads spin without
    cutting wall time; raise it for bulk work.
    Override via ``$BRAIN_RERANK_THREADS``."""
    raw = os.environ.get("BRAIN_RERANK_THREADS")
    if raw and raw.strip().isdigit():
        return int(raw)
    try:
        return min(_DEFAULT_THREADS, os.cpu_count() or _DEFAULT_THREADS)
    except Exception:  # fail-open: thread count is a tuning hint; None means library default  # noqa: BLE001 — returns None, so the library picks the thread count
        return None


def _ort_providers() -> list[str]:
    """Execution providers for the reranker (S11 speed fix). Default CPU
    (the path the eval gate ran on); opt into Apple CoreML (ANE/GPU) via
    ``$BRAIN_RERANK_PROVIDERS=CoreMLExecutionProvider``. Comma-separate for
    a fallback chain."""
    raw = os.environ.get("BRAIN_RERANK_PROVIDERS")
    if raw and raw.strip():
        return [p.strip() for p in raw.split(",") if p.strip()]
    return ["CPUExecutionProvider"]


class RerankerUnavailable(RuntimeError):
    """Raised when the requested reranker backend is not importable/usable."""

# --- Fully-open reranker of record (replaces the CC-BY-NC jina-reranker-v2) ---
# gte-multilingual-reranker-base is Apache-2.0, an XLM-R ENCODER cross-encoder
# (~306M). It is the best QUALITY among the latency-affordable fully-open
# multilingual rerankers: an encoder is far faster per pair than the decoder
# rerankers (Qwen3-Reranker, mxbai-rerank-v2) that fail the HP latency gate, and
# it is licence-clean (jina-reranker-v2 — the prior model of record — is CC-BY-NC,
# barred for commercial use in your organization). Loaded DIRECTLY via ONNX Runtime + tokenizers
# (bge-reranker-v2-m3 / gte are NOT in fastembed's catalogue). Latency ~1.65 s /
# top-15 query on an M4 ⇒ ~4 s projected on a corporate HP, so reranking stays
# OPT-IN (the default at the call site remains NoopReranker).
OPEN_DEFAULT_RERANKER_REPO = "onnx-community/gte-multilingual-reranker-base"
OPEN_DEFAULT_RERANKER_ONNX = "onnx/model.onnx"
OPEN_DEFAULT_RERANKER_MODEL_ID = "Alibaba-NLP/gte-multilingual-reranker-base"
# Pinned HF revision (commit SHA) — supply-chain hardening, same shape as
# embed_onnx.py's E5_SMALL_ONNX_REVISION/BGE_M3_ONNX_REVISION: a bare
# snapshot_download(repo) resolves whatever `main` points at TODAY, so the
# model bytes are not reproducible. Verified 2026-09-03 against both the
# local HF cache's refs/main and the hub's live /revision/main API — both
# agree on this commit.
OPEN_DEFAULT_RERANKER_REVISION = "ee64367e35a2db0da46bb6497e13a18f8bd585cb"


def _reranker_weights_cached(hf_repo: str, onnx_file: str, revision: str | None = None) -> bool:
    """Are this reranker's weights already in the local HF cache?

    Offline-only probe: `local_files_only=True` never opens a socket, so this
    is safe to call on every search. Any failure (not cached, no hub package,
    unreadable cache) answers False — the caller degrades to identity.
    """
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(
            hf_repo,
            allow_patterns=[onnx_file, onnx_file + "_data", "tokenizer*", "*.json"],
            local_files_only=True,
            revision=revision,
        )
        return True
    except Exception:  # fail-open: offline cache probe; False means not cached  # noqa: BLE001 — returns False, meaning the weights are not cached
        return False


def warm_reranker_weights() -> dict[str, object]:
    """Download the reranker weights — the ONE place allowed to use the network
    for them. Called by `brain warmup` beside the embedder warm, so a user who
    warms up still gets reranking; a user who does not gets the unreranked
    order instead of a surprise download mid-query."""
    repo = OPEN_DEFAULT_RERANKER_REPO
    onnx_file = OPEN_DEFAULT_RERANKER_ONNX
    revision = OPEN_DEFAULT_RERANKER_REVISION
    if _reranker_weights_cached(repo, onnx_file, revision):
        return {"repo": repo, "downloaded": False, "cached": True}
    from huggingface_hub import snapshot_download

    snapshot_download(
        repo,
        allow_patterns=[onnx_file, onnx_file + "_data", "tokenizer*", "*.json"],
        revision=revision,
    )
    return {"repo": repo, "downloaded": True, "cached": True}


class OnnxReranker:
    """Any HuggingFace ONNX cross-encoder reranker loaded DIRECTLY via ONNX
    Runtime — no fastembed-catalog dependency, no PyTorch at runtime.

    Default-of-record: ``gte-multilingual-reranker-base`` (Apache-2.0). Can also
    load a local exported reranker via ``local_dir`` / ``$BRAIN_RERANKER_ONNX_DIR``
    (e.g. an exported bge-reranker-v2-m3). ENCODER cross-encoders only — do not
    point this at a decoder reranker (Qwen3-Reranker / mxbai-rerank-v2); those
    fail the latency gate on corporate-HP CPU.
    """

    def __init__(
        self,
        *,
        hf_repo: str | None = None,
        onnx_file: str | None = None,
        local_dir: str | None = None,
        model_id: str | None = None,
        revision: str | None = None,
    ) -> None:
        self.model_id = model_id or OPEN_DEFAULT_RERANKER_MODEL_ID
        self._hf_repo = hf_repo or OPEN_DEFAULT_RERANKER_REPO
        self._onnx_file = onnx_file or OPEN_DEFAULT_RERANKER_ONNX
        self._local_dir = local_dir or os.environ.get("BRAIN_RERANKER_ONNX_DIR")
        # Pin the download revision for the known repo only — same convention as
        # embed_onnx.py's OnnxEmbedder: a custom hf_repo keeps its own revision
        # semantics (no pin implied), so this stays None unless the repo matches.
        self._revision = (
            revision
            if revision is not None
            else (OPEN_DEFAULT_RERANKER_REVISION if self._hf_repo == OPEN_DEFAULT_RERANKER_REPO else None)
        )
        # _ensure() publishes all three together, or none.
        self._sess: InferenceSession | None = None
        self._tok: Tokenizer | None = None
        self._in_names: list[str] | None = None

    @staticmethod
    def available(*, hf_repo: str | None = None, onnx_file: str | None = None) -> bool:
        """Usable RIGHT NOW, WITHOUT the network.

        This used to answer "are onnxruntime and tokenizers importable?", which
        made `get_reranker("auto")` hand back a reranker whose `_ensure()` then
        went and DOWNLOADED the cross-encoder mid-search. Once BR-03 made
        reranking default-on, that turned every first `brain search` on a cold
        machine into a model download — on a path that has no business touching
        the network, including `BRAIN_EMBEDDER=hash` (which asks for no model at
        all) and the Cowork VM (which has no HF egress). Measured 2026-08-07:
        the distribution-matrix "offline retrieval smoke (no network)" job
        downloaded 6 files on both macOS and Windows.

        So availability now also requires the weights to be in the local cache.
        Absent, this returns False, `get_reranker("auto")` returns NoopReranker,
        and RET-02's skippable contract degrades retrieval to the unreranked
        order cleanly — no exception, no per-query warning, no network. The one
        sanctioned way to fetch the weights is `brain warmup`.
        """
        try:
            import onnxruntime  # noqa: F401
            import tokenizers  # noqa: F401
        except Exception:  # fail-open: optional dependency probe; False means unavailable  # noqa: BLE001 — returns False, meaning the reranker is unavailable
            return False
        if os.environ.get("BRAIN_RERANKER_ONNX_DIR"):
            return True
        repo = hf_repo or OPEN_DEFAULT_RERANKER_REPO
        return _reranker_weights_cached(
            repo,
            onnx_file or OPEN_DEFAULT_RERANKER_ONNX,
            OPEN_DEFAULT_RERANKER_REVISION if repo == OPEN_DEFAULT_RERANKER_REPO else None,
        )

    def _ensure(self):
        if self._sess is None:
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer
            except Exception as exc:  # pragma: no cover
                raise RerankerUnavailable(
                    "onnxruntime/tokenizers not importable for OnnxReranker"
                ) from exc
            try:
                if self._local_dir:
                    base = self._local_dir
                    onnx_path = os.path.join(base, "model_quantized.onnx")
                    if not os.path.exists(onnx_path):
                        onnx_path = os.path.join(base, "model.onnx")
                else:
                    from huggingface_hub import snapshot_download

                    # local_files_only: belt AND braces. `available()` already
                    # refuses to hand out this reranker uncached, but a caller
                    # can construct OnnxReranker directly (tests, an explicit
                    # BRAIN_RERANKER_PREFER=onnx), and a search must never open
                    # a socket. Uncached => raises => RET-02 degrades to the
                    # unreranked order. `brain warmup` is the download path.
                    base = snapshot_download(
                        self._hf_repo,
                        allow_patterns=[
                            self._onnx_file,
                            self._onnx_file + "_data",
                            "tokenizer*",
                            "*.json",
                        ],
                        local_files_only=True,
                        revision=self._revision,
                    )
                    onnx_path = os.path.join(base, self._onnx_file)
                sess, tok = shared_model(
                    ("rerank", onnx_path, base, _ort_threads(), tuple(_ort_providers())),
                    lambda: self._load_session(ort, Tokenizer, onnx_path, base),
                )
                self._in_names = [i.name for i in sess.get_inputs()]
                self._sess, self._tok = sess, tok
            except RerankerUnavailable:
                raise
            except Exception as exc:  # pragma: no cover - model unavailable offline
                raise RerankerUnavailable(
                    f"ONNX reranker {self.model_id!r} unavailable: {exc}"
                ) from exc
        return self._sess

    @staticmethod
    def _load_session(ort, Tokenizer, onnx_path, base):
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        t = _ort_threads()
        if t:
            so.intra_op_num_threads = t
        with model_slot():  # this load alone peaks at 3.0 GB
            sess = ort.InferenceSession(
                onnx_path, sess_options=so, providers=_ort_providers()
            )
        tok = Tokenizer.from_file(os.path.join(base, "tokenizer.json"))
        # Clamp (query, passage) pairs to the cross-encoder's context
        # window before run(): an over-long pair makes the position-
        # embedding broadcast fail (same crash class as the embedder's
        # "512 by 620"). Passages are already char-capped upstream
        # (_apply_rerank -> [:2000]), so at the default 1024 this
        # truncation effectively never fires for gte/jina and does NOT
        # change the S11-frozen rerank numbers — it is pure crash
        # insurance.
        tok.enable_truncation(max_length=1024)
        # Truncation alone leaves each passage's encoded length free to
        # differ (the normal case for real, variously-sized note
        # bodies), and encode_batch then returns a RAGGED list of ids
        # per passage -- np.array(..., dtype=np.int64) below cannot
        # build a rectangular array from that and raises ValueError,
        # which the skippable contract downstream silently swallows as
        # "model unavailable". Padding to the batch's longest sequence
        # makes every row equal length; attention_mask still zeroes the
        # pad positions out of self-attention, so the exact pad_id/
        # pad_token (irrelevant to a multilingual vocab) doesn't matter.
        tok.enable_padding()
        return sess, tok

    def rerank(self, query: str, passages: Sequence[str]) -> list[float]:
        if not passages:
            return []
        self._ensure()
        # Score in small batches, not all passages at once. Working memory
        # grows with batch x seq^2 (self-attention over 1024-token pairs):
        # one 15-20 pair batch peaked a search at ~4 GB, a long-lived MCP
        # server retained 12 GB after 15 searches, and ten parallel searches
        # froze a 24 GB Mac (2026-10-18). Scores are unchanged: each pad
        # position is masked out of attention. Override via
        # $BRAIN_RERANK_BATCH.
        size = _rerank_batch()
        # Length-sorted batches: each one pads only to its own longest pair.
        order = sorted(range(len(passages)), key=lambda i: len(passages[i]))
        scores = [0.0] * len(passages)
        for start in range(0, len(order), size):
            batch = order[start:start + size]
            batch_scores = self._score(query, [passages[i] for i in batch])
            for i, score in zip(batch, batch_scores, strict=True):
                scores[i] = score
        return scores

    def _score(self, query: str, passages: Sequence[str]) -> list[float]:
        import numpy as np

        tok, sess, names = self._tok, self._sess, self._in_names
        assert tok is not None and sess is not None and names is not None
        enc = tok.encode_batch([(query, p) for p in passages])
        ii = np.array([e.ids for e in enc], dtype=np.int64)
        am = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {}
        for nm in names:
            low = nm.lower()
            if "input_id" in low:
                feed[nm] = ii
            elif "attention" in low:
                feed[nm] = am
            elif "token_type" in low:
                feed[nm] = np.zeros_like(ii)
        with model_slot():
            logits: Any = sess.run(None, feed)[0]
        return [float(x[0]) if hasattr(x, "__len__") else float(x) for x in logits]


def _rerank_batch() -> int:
    """Pairs per reranker run (default 4). See `OnnxReranker.rerank`."""
    raw = os.environ.get("BRAIN_RERANK_BATCH", "")
    return int(raw) if raw.strip().isdigit() and int(raw) > 0 else 4
