"""dist/ rebuild and the shipped model-cache staging legs of `brain update`."""
from __future__ import annotations

import math
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from .._support.vendor_verify import (
    StagingTransaction,
    TreeManifest,
    assert_safe_target_dir,
    make_host_verify_dir,
    recover_staging_tx,
    snapshot_tree_nofollow,
    verify_tree_matches_manifest,
)
from ..retrieval.embed_onnx import (
    EmbedderUnavailable,
    OnnxEmbedder,
    OnnxModelSpec,
    _resolve_onnx_model_spec,
    pool_and_normalise_hidden,
)
from .plugins import _default_runner

if TYPE_CHECKING:
    from .channels import Runner

# --------------------------------------------------------------------------
# dist/ rebuild — `pip install -e` (engine venv refresh, above) refreshes the
# installed package/venv but NEVER regenerates the gitignored dist/COMPAT +
# dist/cowork-skills/*.skill artifacts that restage_workspaces' cowork-vm leg
# copies (tools/package_clients.py is the only thing that builds those).
# Skipping this is the exact bug observed live twice (0.10.2->0.10.3 and
# 0.10.3->0.10.4): restage_workspaces silently staged one-build-stale .skill
# bundles and `brain doctor` flagged "Staged skill bundles stale" / "dist/COMPAT
# stale" until a human ran the packager by hand and re-ran `brain update`.
# --------------------------------------------------------------------------

def rebuild_dist(engine_src: Path, run: Runner = _default_runner) -> dict:
    packager = engine_src / "tools" / "package_clients.py"
    try:
        out = run([sys.executable, str(packager)], cwd=str(engine_src))
    except Exception as exc:  # noqa: BLE001 — returns ok=False with the error as the rebuild step result
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    ok = out.returncode == 0
    return {"ok": ok, "detail": (out.stdout or out.stderr or "").strip()}


_VERSION_STAMP_RE = re.compile(r'(?m)^__version__ = "([^"]+)"$')


def _read_version_stamp(stamp_path: Path) -> Optional[str]:
    if not stamp_path.exists():
        return None
    m = _VERSION_STAMP_RE.search(stamp_path.read_text(encoding="utf-8"))
    return m.group(1) if m else None


def _resolve_shipped_model_source() -> tuple[Path, str]:
    """Resolve the exact model snapshot/file selected by the running engine."""
    from ..retrieval.embed import OnnxEmbedder

    embedder = OnnxEmbedder()
    onnx_path, base = embedder._resolve_model_files()
    if Path(onnx_path).name != Path(embedder._onnx_file).name:
        raise RuntimeError(
            f"resolved ONNX file {onnx_path!r} does not match "
            f"the selected model contract {embedder._onnx_file!r}"
        )
    return Path(base), embedder._onnx_file


def _build_probe_feed(sess: Any, ii: Any, am: Any) -> dict[str, Any]:
    import numpy as np

    feed: dict[str, Any] = {}
    for inp in sess.get_inputs():
        low = inp.name.lower()
        if "input_id" in low:
            feed[inp.name] = ii
        elif "attention" in low:
            feed[inp.name] = am
        elif "token_type" in low:
            feed[inp.name] = np.zeros_like(ii)
        else:
            raise ValueError(f"unsupported ONNX model input {inp.name!r}")
    return feed


def _check_model_files(root: Path, onnx_file: str) -> tuple[Path, Path]:
    if root.is_symlink() or not root.is_dir():
        raise OSError(f"staged model directory is missing or symlinked: {root}")
    root_real = root.resolve()
    for entry in root.rglob("*"):
        if entry.is_symlink():
            raise OSError(f"staged model contains symlink: {entry}")
    onnx_path = root / onnx_file
    tok_path = root / "tokenizer.json"
    for req in (onnx_path, tok_path):
        if req.is_symlink() or not req.is_file():
            raise FileNotFoundError(f"staged model missing required file: {req.name}")
        if root_real not in req.resolve().parents:
            raise OSError(f"staged model file escapes staging dir: {req}")
        if req.stat().st_size == 0:
            raise ValueError(f"staged model file is empty: {req.name}")
    return onnx_path, tok_path


def _encode_probe_tokens(tok_path: Path, prompt: str) -> tuple[Any, Any]:
    import numpy as np
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(tok_path))
    try:
        tok.enable_truncation(max_length=512)
        tok.enable_padding(pad_id=0, pad_token="<pad>")
        enc = tok.encode_batch([prompt])
        ids = [list(e.ids) or [0] for e in enc]
        masks = [list(e.attention_mask) or [1] * len(ids[i]) for i, e in enumerate(enc)]
        return np.array(ids, dtype=np.int64), np.array(masks, dtype=np.int64)
    finally:
        del tok


def _verify_production_model_pins(
    model_dir: Path,
    onnx_path: Path,
    onnx_file: str,
    *,
    model_id: str | None = None,
    quantization: str | None = None,
) -> OnnxModelSpec:
    """Enforce the exact production SHA-256 artifact checks before inference."""
    spec = _resolve_onnx_model_spec(model_id, quantization)
    if Path(onnx_file).as_posix() != Path(spec.onnx_file).as_posix():
        raise RuntimeError(
            f"staged model file {onnx_file!r} does not match selected model contract "
            f"{spec.onnx_file!r}"
        )
    embedder = OnnxEmbedder(
        local_dir=str(model_dir),
        onnx_file=spec.onnx_file,
        model_id=model_id,
        quantization=quantization,
    )
    try:
        embedder._check_pins(str(onnx_path), str(model_dir))
    except EmbedderUnavailable as exc:
        raise RuntimeError(
            f"staged model failed production artifact verification: {exc}"
        ) from exc
    return spec


def validate_staged_model(
    model_dir: Path,
    onnx_file: str,
    *,
    model_id: str | None = None,
    quantization: str | None = None,
) -> dict[str, Any]:
    """Validate production artifact pins, tokenizer, pooling, and L2 normalization."""
    onnx_path, tok_path = _check_model_files(Path(model_dir), onnx_file)
    spec = _verify_production_model_pins(
        Path(model_dir),
        onnx_path,
        onnx_file,
        model_id=model_id,
        quantization=quantization,
    )
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
    try:
        import numpy as np
        import onnxruntime as ort
        import tokenizers as _tok_mod  # noqa: F401
    except Exception as exc:
        raise RuntimeError(
            f"cannot validate staged model without onnxruntime/tokenizers: {exc}"
        ) from exc
    try:
        ii, am = _encode_probe_tokens(
            tok_path, spec.query_prefix + "brainiac model validation probe"
        )
    except Exception as exc:
        raise RuntimeError(
            f"staged tokenizer validation failed ({tok_path.name}): "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    opts = ort.SessionOptions()
    opts.log_severity_level = 3
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    sess: Any = None
    try:
        sess = ort.InferenceSession(
            str(onnx_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        feed = _build_probe_feed(sess, ii, am)
        outputs = sess.run(None, feed)
        if not outputs:
            raise ValueError("staged ONNX model produced no outputs")
        raw_hidden = np.asarray(outputs[0])
        vectors = pool_and_normalise_hidden(
            raw_hidden,
            am,
            pooling=spec.pooling,
            dim=spec.dim,
            require_exact_dim=True,
        )
        if len(vectors) != 1 or len(vectors[0]) != spec.dim:
            raise ValueError(
                f"staged ONNX model returned unexpected embedding dim "
                f"(got {len(vectors[0]) if vectors else 0}, expected {spec.dim})"
            )
        norm = math.sqrt(sum(v * v for v in vectors[0]))
        if not math.isfinite(norm) or abs(norm - 1.0) > 1e-3:
            raise ValueError(f"staged ONNX embedding is not unit-normalised (norm={norm})")
        shape = [int(dim) for dim in raw_hidden.shape]
    except Exception as exc:
        raise RuntimeError(
            f"staged ONNX model validation failed ({onnx_path.name}): "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    finally:
        del sess
    return {
        "validated": True,
        "output_shape": shape,
        "embedding_dim": spec.dim,
        "pooling": spec.pooling,
        "model_id": spec.model_id,
    }


def _copy_model_files(base: Path, dst_root: Path, rels: tuple[str, ...]) -> list[str]:
    copied: list[str] = []
    for rel in rels:
        src = base / rel
        if not src.is_file():
            continue
        dst = dst_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=True)
        copied.append(rel)
    return copied


def prepare_model_stage(
    brain_dir: Path, source: tuple[Path, str]
) -> tuple[Path, dict[str, Any]]:
    """Copy and validate a model snapshot in a host-private dir, then stage it."""
    base, onnx_file = source
    required = (onnx_file, "tokenizer.json")
    optional = ("tokenizer_config.json", "special_tokens_map.json", "config.json")
    missing = [rel for rel in required if not (base / rel).is_file()]
    if missing:
        raise FileNotFoundError(
            f"selected model snapshot {base} is incomplete; missing {', '.join(missing)}"
        )
    if brain_dir.is_symlink():
        raise OSError(f"refusing to stage model through a symlink: {brain_dir}")
    model_dir = brain_dir / "model"
    assert_safe_target_dir(model_dir, kind="model")
    brain_dir.mkdir(parents=True, exist_ok=True)
    host_copy = make_host_verify_dir(brain_dir, prefix="model-verify-")
    staged: Optional[Path] = None
    try:
        copied = _copy_model_files(base, host_copy, (*required, *optional))
        probe = validate_staged_model(host_copy, onnx_file)
        manifest = snapshot_tree_nofollow(host_copy, label="host verified model")
        staged = Path(tempfile.mkdtemp(prefix=".model-stage-", dir=brain_dir))
        _copy_model_files(host_copy, staged, tuple(copied))
        verify_tree_matches_manifest(manifest, staged, label="staged model")
        info = {
            "model_dir": str(model_dir),
            "model_file": onnx_file,
            "model_files": copied,
            "model_bytes": sum((host_copy / rel).stat().st_size for rel in copied),
            "model_dirs": sorted(manifest.dirs),
            "model_sha256": dict(manifest.files),
            "validated": probe["validated"],
            "output_shape": probe["output_shape"],
        }
        return staged, info
    except BaseException:
        if staged is not None and staged.exists():
            shutil.rmtree(staged, ignore_errors=True)
        raise
    finally:
        if host_copy.exists():
            shutil.rmtree(host_copy, ignore_errors=True)


def _stage_model_cache(brain_dir: Path, source: tuple[Path, str]) -> dict:
    """Validate and transactionally replace ``.brain/model`` with the selected snapshot."""
    recover_staging_tx(brain_dir, journal_name=".staging-tx-model.json")
    staged, info = prepare_model_stage(brain_dir, source)
    manifest = TreeManifest(
        dirs=frozenset(info["model_dirs"]),
        files=dict(info["model_sha256"]),
    )
    tx = StagingTransaction(brain_dir, journal_name=".staging-tx-model.json")
    try:
        tx.add("model", staged, kind="model")
        tx.activate()
        verify_tree_matches_manifest(manifest, brain_dir / "model", label="activated model")
        tx.commit()
    except BaseException:
        tx.rollback()
        raise
    return info
