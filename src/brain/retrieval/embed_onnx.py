"""Direct-ONNX embedders of record and their model-spec resolution (DIST-01)."""
from __future__ import annotations

import math as math
import os
import re as re
import sys as sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Sequence

import brain

from .embed_common import (
    EmbedderUnavailable as EmbedderUnavailable,
    _embed_length_sorted as _embed_length_sorted,
    _l2_normalise as _l2_normalise,
    _ort_providers as _ort_providers,
    _ort_threads as _ort_threads,
)
from .model_slot import model_slot, shared_model
from .rerank import _files_stamp, _is_settled

if TYPE_CHECKING:
    from onnxruntime import InferenceSession
    from tokenizers import Tokenizer

# --- Direct-ONNX models (DIST-01: eliminates fastembed) ---------------------
# Each model owns its pooling, prefixes, dimension and exact file. Keeping the
# contract here prevents a future model swap from inheriting another model's
# silent assumptions. Loaded DIRECTLY via onnxruntime + tokenizers — NO
# fastembed, NO PyTorch.
E5_SMALL_ONNX_REPO = "Xenova/multilingual-e5-small"
E5_SMALL_ONNX_FILE = "onnx/model.onnx"
E5_SMALL_MODEL_ID = "intfloat/multilingual-e5-small"
E5_SMALL_DIM = 384
# Pinned HF revision (commit SHA) for the default model download — supply-chain
# hardening: a bare `snapshot_download(repo)` resolves whatever `main` points at
# TODAY, so the model bytes are not reproducible. Pin the exact commit so every
# machine fetches the same artifact; override with $BRAIN_EMBED_REVISION (e.g.
# to an internally-mirrored pin), or bypass downloads entirely with a staged
# $BRAIN_MODEL_CACHE. Only applied to the known repo above; a custom hf_repo
# keeps its own revision semantics.
E5_SMALL_ONNX_REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"

# int8-quantized variant (S09/PF-01 — latency optimization). Produced OFFLINE
# by ``eval/int8_quantize_e5.py`` (onnxruntime.quantization.quantize_dynamic,
# weight-only dynamic int8, QInt8, per-channel MatMul) from the SAME
# Xenova/multilingual-e5-small fp32 export — never downloaded pre-quantized,
# so provenance is fully reproducible in-repo. Same tokenizer, same 384-d
# mean-pooled + L2-normalised output contract; ONLY the ONNX weights/ops
# differ. Kept behind an explicit opt-in (constructor arg or
# ``$BRAIN_EMBED_QUANT=int8``) — the IMPLICIT default stays fp32 (KILL-SWITCH:
# omit the flag, or set it to ``fp32``, to get the unchanged production path).
E5_SMALL_INT8_ONNX_FILE = "onnx/model_int8.onnx"
E5_SMALL_INT8_MODEL_ID = E5_SMALL_MODEL_ID + "-int8"

BGE_M3_ONNX_REPO = "Xenova/bge-m3"
BGE_M3_INT8_ONNX_FILE = "onnx/model_int8.onnx"
BGE_M3_INT8_MODEL_ID = "BAAI/bge-m3-int8"
BGE_M3_DIM = 1024
# Exact snapshot used by the 2026-08-04/05 measured arm. Pinning is load-bearing:
# ``model_int8.onnx`` and ``model_quantized.onnx`` in this repo are distinct
# files with measurably different retrieval quality.
BGE_M3_ONNX_REVISION = "4de13258303883538bd53b696b452bf8099f0858"

# sha256 of the two files the loader reads, taken from the LFS pointers of the
# pinned revision (huggingface.co/api/models/Xenova/bge-m3/tree/<revision>).
# The revision pin above guards the DOWNLOAD only; a local model folder such as
# <vault>/.brain/model is VM-writable, so the loader also checks its BYTES
# (SAFE-01, 2026-11-13).
# The e5 rollback models carry no pins (no real hashes are recorded in the repo;
# take them from the LFS pointers of E5_SMALL_ONNX_REVISION), so a local folder
# for them is REFUSED unless the host sets $BRAIN_EMBED_ALLOW_UNPINNED=1.
PINNED_SHA256 = {
    BGE_M3_INT8_MODEL_ID: {
        BGE_M3_INT8_ONNX_FILE:
            "a206e10e995aa2a833924bcd725ba5dd6c3425cd34bac3cf2b5677cd2a1c51d6",
        "tokenizer.json":
            "6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790",
    },
}

_VALID_QUANTIZATIONS = ("fp32", "int8")


@dataclass(frozen=True)
class OnnxModelSpec:
    """The complete retrieval contract for one direct-ONNX model artifact."""

    model_id: str
    hf_repo: str
    revision: str
    onnx_file: str
    dim: int
    pooling: str
    query_prefix: str
    passage_prefix: str
    quantization: str
    batch_size: int


_ONNX_MODEL_SPECS = {
    BGE_M3_INT8_MODEL_ID: OnnxModelSpec(
        model_id=BGE_M3_INT8_MODEL_ID,
        hf_repo=BGE_M3_ONNX_REPO,
        revision=BGE_M3_ONNX_REVISION,
        onnx_file=BGE_M3_INT8_ONNX_FILE,
        dim=BGE_M3_DIM,
        pooling="cls",
        query_prefix="",
        passage_prefix="",
        quantization="int8",
        # Dynamic-int8 inference is materially batch-shape-sensitive for this
        # export: the same 32 rows embedded at 32 match the adoption probe to
        # 1e-7; at 64 their median cosine to those vectors is only 0.992 and PT
        # loses one top-10 + one top-1. Correctness, not throughput tuning.
        batch_size=32,
    ),
    E5_SMALL_MODEL_ID: OnnxModelSpec(
        model_id=E5_SMALL_MODEL_ID,
        hf_repo=E5_SMALL_ONNX_REPO,
        revision=E5_SMALL_ONNX_REVISION,
        onnx_file=E5_SMALL_ONNX_FILE,
        dim=E5_SMALL_DIM,
        pooling="mean",
        query_prefix="query: ",
        passage_prefix="passage: ",
        quantization="fp32",
        batch_size=64,
    ),
    E5_SMALL_INT8_MODEL_ID: OnnxModelSpec(
        model_id=E5_SMALL_INT8_MODEL_ID,
        hf_repo=E5_SMALL_ONNX_REPO,
        revision=E5_SMALL_ONNX_REVISION,
        onnx_file=E5_SMALL_INT8_ONNX_FILE,
        dim=E5_SMALL_DIM,
        pooling="mean",
        query_prefix="query: ",
        passage_prefix="passage: ",
        quantization="int8",
        batch_size=64,
    ),
}
_ONNX_MODEL_ALIASES = {
    "bge-m3-int8": BGE_M3_INT8_MODEL_ID,
    "e5-small": E5_SMALL_MODEL_ID,
    "e5-small-int8": E5_SMALL_INT8_MODEL_ID,
}
DEFAULT_ONNX_MODEL_ID = BGE_M3_INT8_MODEL_ID


def _resolve_onnx_model_spec(
    model_id: str | None = None,
    quantization: str | None = None,
) -> OnnxModelSpec:
    requested = (
        model_id
        or os.environ.get("BRAIN_EMBED_MODEL")
        or DEFAULT_ONNX_MODEL_ID
    ).strip()
    requested = _ONNX_MODEL_ALIASES.get(requested, requested)

    quant = quantization or os.environ.get("BRAIN_EMBED_QUANT")
    if quant is not None:
        quant = quant.strip().lower()
        if quant not in _VALID_QUANTIZATIONS:
            raise ValueError(
                f"OnnxEmbedder: quantization={quant!r} not in "
                f"{_VALID_QUANTIZATIONS!r}"
            )
        if requested in (E5_SMALL_MODEL_ID, E5_SMALL_INT8_MODEL_ID):
            requested = (
                E5_SMALL_INT8_MODEL_ID if quant == "int8" else E5_SMALL_MODEL_ID
            )
        elif requested == BGE_M3_INT8_MODEL_ID and quant != "int8":
            raise ValueError(
                "BAAI/bge-m3-int8 has no fp32 artifact in the shipped model "
                "spec; select BRAIN_EMBED_MODEL=intfloat/multilingual-e5-small "
                "for the rollback"
            )

    try:
        return _ONNX_MODEL_SPECS[requested]
    except KeyError as exc:
        known = ", ".join(sorted(_ONNX_MODEL_SPECS))
        raise ValueError(
            f"OnnxEmbedder: unknown direct-ONNX model {requested!r}; known: {known}"
        ) from exc


def is_direct_onnx_model(model_id: str | None) -> bool:
    """Whether ``model_id`` names a model with a complete shipped ONNX spec."""
    if not model_id:
        return False
    return _ONNX_MODEL_ALIASES.get(model_id, model_id) in _ONNX_MODEL_SPECS


def _validate_hidden_shape(
    arr: Any, attention_mask: Any, *, dim: int, require_exact_dim: bool
) -> None:
    if arr.ndim != 3:
        raise ValueError(
            f"ONNX hidden state must be 3D [batch, seq, dim], got shape {tuple(arr.shape)}"
        )
    if arr.shape[0] != attention_mask.shape[0] or arr.shape[1] != attention_mask.shape[1]:
        raise ValueError(
            f"ONNX hidden state shape {tuple(arr.shape)} does not match "
            f"attention_mask shape {tuple(attention_mask.shape)}"
        )
    if arr.shape[1] == 0 or arr.shape[2] == 0:
        raise ValueError(f"ONNX hidden state has empty dimension: {tuple(arr.shape)}")
    if require_exact_dim and arr.shape[2] != dim:
        raise ValueError(
            f"ONNX hidden dimension {arr.shape[2]} != required model dim {dim}"
        )


def _normalise_pooled_row(row: Any, *, dim: int, require_exact_dim: bool) -> list[float]:
    d = row[:dim] if row.shape[0] >= dim else row
    vals = [float(x) for x in d]
    if not vals or not all(math.isfinite(x) for x in vals):
        raise ValueError("ONNX pooled vector contains non-finite values")
    if require_exact_dim:
        if len(vals) != dim:
            raise ValueError(f"ONNX pooled vector dim {len(vals)} != expected {dim}")
        raw_norm = math.sqrt(sum(x * x for x in vals))
        if not math.isfinite(raw_norm) or raw_norm <= 1e-12:
            raise ValueError("ONNX pooled vector has zero or non-finite norm")
    return _l2_normalise(vals)


def pool_and_normalise_hidden(
    hidden: Any,
    attention_mask: Any,
    *,
    pooling: str,
    dim: int,
    require_exact_dim: bool = False,
) -> list[list[float]]:
    """Apply production pooling (CLS or mean) and L2-normalise ``[batch, seq, dim]``."""
    import numpy as np

    arr = np.asarray(hidden)
    _validate_hidden_shape(arr, attention_mask, dim=dim, require_exact_dim=require_exact_dim)
    if pooling == "cls":
        pooled = arr[:, 0, :]
    elif pooling == "mean":
        mask = attention_mask.astype(arr.dtype)[:, :, None]
        summed = (arr * mask).sum(axis=1)
        counts = np.maximum(mask.sum(axis=1), 1.0)
        pooled = summed / counts
    else:
        raise ValueError(f"unsupported ONNX pooling mode {pooling!r}")
    return [
        _normalise_pooled_row(v, dim=dim, require_exact_dim=require_exact_dim)
        for v in pooled
    ]


# Files already hashed and matched in this process -> their stamps at that time.
_VERIFIED_PINS: dict[tuple, tuple] = {}


class OnnxEmbedder:
    """A model-specified encoder loaded DIRECTLY via ONNX Runtime.

    The shipped default is bge-m3-int8 (CLS pooling, no task prefixes, 1024-d).
    Setting ``BRAIN_EMBED_MODEL=intfloat/multilingual-e5-small`` selects the
    rollback model (mean pooling, query/passage prefixes, 384-d). The caller
    always supplies raw text; this adapter applies the resolved model contract.

    Lazy: the ONNX session + tokenizer are created on first ``embed`` so
    constructing the embedder (to read ``model_id``/``dim`` for the index
    model-change guard) is cheap and offline. Raises ``EmbedderUnavailable``
    if onnxruntime/tokenizers is not importable or the model is unavailable.

    Offline-first: set ``$BRAIN_MODEL_CACHE`` (or pass ``local_dir``) to point
    at a bundled/snapshot model dir so NO HuggingFace download is attempted.

    ``quantization`` remains as a compatibility selector for e5-small's fp32 /
    int8 pair. The production rollback is the model env hook above; model ids
    and dimensions remain distinct so the index mismatch guard forces a clean
    rebuild across every swap.
    """

    def __init__(
        self,
        *,
        hf_repo: str | None = None,
        onnx_file: str | None = None,
        local_dir: str | None = None,
        model_id: str | None = None,
        dim: int | None = None,
        cache_dir: str | None = None,
        quantization: str | None = None,
    ) -> None:
        spec = _resolve_onnx_model_spec(model_id, quantization)
        self._model_spec = spec
        self.quantization = spec.quantization
        self.model_id = spec.model_id
        self.dim = int(dim if dim is not None else spec.dim)
        self._pooling = spec.pooling
        self._query_prefix = spec.query_prefix
        self._passage_prefix = spec.passage_prefix
        self._batch_size = spec.batch_size
        self._hf_repo = hf_repo or spec.hf_repo
        # Pin the download to a reproducible revision for the known repo
        # (overridable via $BRAIN_EMBED_REVISION); a custom repo pins nothing
        # unless the caller sets the env var.
        self._revision = (
            os.environ.get("BRAIN_EMBED_REVISION")
            or (spec.revision if self._hf_repo == spec.hf_repo else None)
        )
        self._onnx_file = onnx_file or spec.onnx_file
        self._local_dir = (
            local_dir
            or cache_dir
            or os.environ.get("BRAIN_MODEL_CACHE")
            or os.environ.get("BRAIN_EMBED_ONNX_DIR")
            # Zero-config fallback for the staged VM runtime: locate the bundled
            # model beside the engine, so offline embedding works even when a
            # Cowork session's bootstrap forgot to export BRAIN_MODEL_CACHE.
            # No-op on a pip install (no sibling model dir) → normal HF path.
            or self._staged_model_dir()
        )
        # _ensure() publishes all three together, or none.
        self._sess: InferenceSession | None = None
        self._tok: Tokenizer | None = None
        self._in_names: list[str] | None = None

    @staticmethod
    def available() -> bool:
        try:
            import onnxruntime  # noqa: F401
            import tokenizers  # noqa: F401

            return True
        except Exception:  # fail-open: optional dependency probe; False means unavailable  # noqa: BLE001 — returns False, meaning the ONNX embedder is unavailable
            return False

    def _ensure(self):
        if self._sess is None:
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer
            except Exception as exc:  # pragma: no cover
                raise EmbedderUnavailable(
                    f"onnxruntime/tokenizers not importable for OnnxEmbedder: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            try:
                onnx_path, base = self._resolve_model_files()
                sess, tok = shared_model(
                    ("embed", onnx_path, base, _ort_threads(), tuple(_ort_providers())),
                    lambda: self._load_session(ort, Tokenizer, onnx_path, base),
                )
                self._in_names = [i.name for i in sess.get_inputs()]
                self._sess, self._tok = sess, tok
            except EmbedderUnavailable:
                raise
            except Exception as exc:  # pragma: no cover - model unavailable offline
                raise EmbedderUnavailable(
                    f"ONNX embedder {self.model_id!r} unavailable: {exc}"
                ) from exc
        return self._sess

    @staticmethod
    def _load_session(ort, Tokenizer, onnx_path, base):
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        t = _ort_threads()
        if t:
            so.intra_op_num_threads = t
        with model_slot():  # loading peaks well above the weights' size
            sess = ort.InferenceSession(
                onnx_path, sess_options=so, providers=_ort_providers()
            )
        tok = Tokenizer.from_file(os.path.join(base, "tokenizer.json"))
        # Truncate to the engine's calibrated chunk window BEFORE padding.
        # The e5 rollback has max_position_embeddings=512; feeding a
        # longer sequence makes the position-embedding Add node fail to
        # broadcast ("512 by 620") and crashes the whole rebuild. The
        # char-based chunk ceiling (chunk.MAX_CHARS) does NOT guarantee
        # <=512 tokens (dense PT/ES or code text tokenises >2x), so the
        # embedder MUST clamp — the same default fastembed/sentence-
        # transformers apply.
        tok.enable_truncation(max_length=512)
        # Pad to the longest in a batch so encode_batch returns a
        # rectangular [batch, seq] int matrix (not ragged lists).
        tok.enable_padding(pad_id=0, pad_token="<pad>")
        return sess, tok

    def _staged_model_dir(self) -> str | None:
        """Zero-config model location for the staged VM runtime — NO env var.

        Returns the first candidate dir that holds ``self._onnx_file`` +
        ``tokenizer.json`` (the case-1 no-HF snapshot layout), else None.
        Candidates: ``$BRAIN_RUNTIME_DIR/model`` if set, then a ``model/``
        dir beside the staged engine (``.brain/engine/brain/embed.py`` →
        ``.brain/model``). On a pip install there is no sibling ``model/``, so
        this returns None and the normal huggingface_hub path is unchanged —
        this is why blocking hf_hub on the host has no effect, but a Cowork VM
        (no hf_hub) still embeds offline regardless of its bootstrap.
        """
        cands: list[str] = []
        rt = os.environ.get("BRAIN_RUNTIME_DIR")
        if rt:
            cands.append(os.path.join(rt, "model"))
        here = os.path.dirname(os.path.abspath(brain.__file__))    # .brain/engine/brain
        cands.append(os.path.join(os.path.dirname(os.path.dirname(here)), "model"))  # .brain/model
        from pathlib import Path
        from .._support.vendor_verify import resolve_readable_target

        for d in cands:
            p = Path(d)
            resolved = str(resolve_readable_target(p.parent, p.name))
            if os.path.isfile(os.path.join(resolved, self._onnx_file)) and os.path.isfile(
                os.path.join(resolved, "tokenizer.json")
            ):
                return resolved
        return None

    def _resolve_model_files(self) -> tuple[str, str]:
        """Resolve (onnx_path, base_dir) across three offline/online layouts:

        1. ``local_dir`` is a SNAPSHOT dir containing ``onnx/model.onnx`` +
           ``tokenizer.json`` directly (the bundled / vendored layout, and the
           resolved-snapshot layout). Preferred — no HF dep at runtime.
        2. ``local_dir`` is an HF-style cache ROOT (contains the resolved
           ``models--<org>--<model>/``): resolve the pinned snapshot
           snapshot via ``huggingface_hub.snapshot_download(cache_dir=...)``.
        3. No ``local_dir``: download from HF (online) via ``snapshot_download``.
        """
        pat = [
            self._onnx_file,
            self._onnx_file + "_data",
            "tokenizer*",
            "*.json",
        ]
        if self._local_dir:
            from pathlib import Path
            from .._support.vendor_verify import resolve_readable_target

            local_dir = self._local_dir
            local_path = Path(local_dir)
            if not local_path.is_file():
                resolved = resolve_readable_target(local_path.parent, local_path.name)
                if resolved != local_path:
                    local_dir = str(resolved)
            direct = os.path.join(local_dir, self._onnx_file)
            if os.path.exists(direct) and os.path.exists(
                os.path.join(local_dir, "tokenizer.json")
            ):
                return self._check_pins_once(direct, local_dir)
            # Direct .onnx file path as local_dir.
            if os.path.isfile(self._local_dir) and self._local_dir.endswith(".onnx"):
                return self._check_pins_once(self._local_dir, os.path.dirname(self._local_dir))
            # HF cache root: contains models--<org>--<name>/.
            repo_dir = "models--" + self._hf_repo.replace("/", "--")
            if os.path.isdir(os.path.join(self._local_dir, repo_dir)):
                from huggingface_hub import snapshot_download

                base = self._snapshot(
                    snapshot_download, cache_dir=self._local_dir, allow_patterns=pat,
                )
                return self._check_pins_once(os.path.join(base, self._onnx_file), base)
            raise EmbedderUnavailable(
                f"local_dir {self._local_dir!r} is neither a snapshot dir nor an "
                f"HF cache root for {self._hf_repo!r}"
            )
        try:
            from huggingface_hub import snapshot_download
        except ImportError as exc:
            # No local model was found (no env var, no staged model beside the
            # engine) AND huggingface_hub isn't installed to download one. Name
            # the real cause instead of a bare "No module named 'huggingface_hub'"
            # — the latter sent a whole diagnosis down a vendoring rabbit hole.
            raise EmbedderUnavailable(
                f"no local model found for {self.model_id!r} and huggingface_hub is "
                f"not installed to download one. In an offline/staged runtime "
                f"(e.g. a Cowork VM) set $BRAIN_MODEL_CACHE to a dir containing "
                f"{self._onnx_file!r} + tokenizer.json (the staged .brain/model/), "
                f"or run `brain warmup` on a host with network access."
            ) from exc

        base = self._snapshot(snapshot_download, allow_patterns=pat)
        onnx_path = os.path.join(base, self._onnx_file)
        if PINNED_SHA256.get(self._model_spec.model_id):  # an unpinned model loads as before
            return self._check_pins_once(onnx_path, base)
        return onnx_path, base

    def _snapshot(self, snapshot_download: Any, **kwargs: Any) -> str:
        """Snapshot folder, from the cache without a network call when possible."""
        # Only for the spec's exact commit, which cannot go out of date.
        if self._revision and self._revision == self._model_spec.revision:
            try:
                base = snapshot_download(
                    self._hf_repo, revision=self._revision, local_files_only=True, **kwargs
                )
            except OSError:  # not cached
                pass
            else:
                # HF returns a partly downloaded folder too; let the online call repair it.
                if all(
                    os.path.exists(os.path.join(base, f))
                    for f in (self._onnx_file, "tokenizer.json")
                ):
                    return base
        return snapshot_download(self._hf_repo, revision=self._revision, **kwargs)

    def _check_pins_once(self, onnx_path: str, base: str) -> tuple[str, str]:
        """``_check_pins``, skipped while the verified files keep the same stamps."""
        pins = PINNED_SHA256.get(self._model_spec.model_id)
        if not pins:  # nothing to verify; the unpinned opt-in is read on every call
            return self._check_pins(onnx_path, base)
        key = (self._hf_repo, self._revision, self._onnx_file, onnx_path, base,
               tuple(sorted(pins.items())))
        stamps = _files_stamp(onnx_path, base)
        if _VERIFIED_PINS.get(key) == stamps:
            return onnx_path, base
        result = self._check_pins(onnx_path, base)
        model, data, tokenizer = stamps
        if (
            _is_settled(model)
            and _is_settled(tokenizer)
            and (data is None or _is_settled(data))
            and _files_stamp(onnx_path, base) == stamps
        ):
            _VERIFIED_PINS[key] = stamps
        return result

    def _check_pins(self, onnx_path: str, base: str) -> tuple[str, str]:
        """Refuse a local model whose bytes are not the pinned revision's.

        Applies only when the embedder is on the spec's own repo, revision and
        file: an operator's ``$BRAIN_EMBED_REVISION`` mirror pin is a host
        choice the VM cannot make, and it keeps its own semantics. On the spec's
        own artifact a model with NO pins is refused too, unless the host sets
        ``$BRAIN_EMBED_ALLOW_UNPINNED=1`` (read at call time).
        """
        spec = self._model_spec
        if (self._hf_repo, self._revision, self._onnx_file) != (
            spec.hf_repo, spec.revision, spec.onnx_file
        ):
            return onnx_path, base
        pins = PINNED_SHA256.get(spec.model_id)
        if not pins:
            if os.environ.get("BRAIN_EMBED_ALLOW_UNPINNED") == "1":
                return onnx_path, base
            raise EmbedderUnavailable(
                f"no sha256 pin for {spec.model_id} in PINNED_SHA256, so the local "
                f"model folder {base!r} cannot be verified and is refused. Pin "
                f"{spec.onnx_file} and tokenizer.json from the LFS pointers of "
                f"{spec.revision[:12]}, or set BRAIN_EMBED_ALLOW_UNPINNED=1 on "
                f"the host to load it unchecked."
            )
        import hashlib

        for rel, path in ((spec.onnx_file, onnx_path),
                          ("tokenizer.json", os.path.join(base, "tokenizer.json"))):
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            if h.hexdigest() != pins[rel]:
                raise EmbedderUnavailable(
                    f"local model file {path!r} does not match the pinned sha256 "
                    f"of {spec.model_id} @ {spec.revision[:12]}; refusing to load "
                    f"it. Re-stage the model from a trusted host (`brain warmup`)."
                )
        return onnx_path, base

    def _encode_raw(self, texts: list[str]) -> list[list[float]]:
        """Apply the resolved model's pooling and L2-normalise."""
        import numpy as np

        self._ensure()
        tok, sess, names = self._tok, self._sess, self._in_names
        assert tok is not None and sess is not None and names is not None
        enc = tok.encode_batch(texts)
        ii = np.array([e.ids for e in enc], dtype=np.int64)
        am = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed: dict[str, object] = {}
        for nm in names:
            low = nm.lower()
            if "input_id" in low:
                feed[nm] = ii
            elif "attention" in low:
                feed[nm] = am
            elif "token_type" in low:
                feed[nm] = np.zeros_like(ii)
        with model_slot():
            hidden: Any = sess.run(None, feed)[0]  # [batch, seq, dim] float32
        return pool_and_normalise_hidden(
            hidden,
            am,
            pooling=self._pooling,
            dim=self.dim,
            require_exact_dim=False,
        )

    def _encode(self, texts: list[str], is_query: bool) -> list[list[float]]:
        prefix = self._query_prefix if is_query else self._passage_prefix
        prepared = [prefix + t for t in texts]
        return [
            v for v in _embed_length_sorted(
                prepared, self._encode_raw, default_batch=self._batch_size
            )
        ]

    def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        return self._encode([text], is_query)[0]

    def embed_batch(
        self, texts: Sequence[str], *, is_query: bool = False
    ) -> list[list[float]]:
        return self._encode(list(texts), is_query)
