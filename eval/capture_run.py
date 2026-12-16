#!/usr/bin/env python3
"""AUT-04 — capture ONE brain hybrid-search run over the golden set, with the
four knobs the autoresearch skill (.claude/skills/autoresearch/) tunes exposed
as first-class flags: ``--rrf-k``, ``--rerank``/``--no-rerank``,
``--rerank-top``, ``-k``.

Trimmed, parameterised sibling of ``_archive/eval/capture_brain_run.py``
(session s05's frozen-SC-vs-brain A/B) — same run-file schema (so
``eval/harness_direct.py`` + ``eval/gate.py`` consume the output unchanged),
same ``BrainCore.hybrid_search`` call, but only the hybrid/hybrid-rerank path
survives (grep/agentic modes belonged to the retired SC comparison, not
parameter self-tuning) and rrf_k/rerank_top are runtime flags instead of
whatever ``BrainCore.hybrid_search``'s own defaults happen to be.

Usage (one capture per parameter set — call it once for "current", once for
"candidate" each autoresearch iteration):

    python3 eval/capture_run.py --golden eval/golden_set.json \\
        --vault "${BRAIN_VAULT:-vault}" --rrf-k 60 --rerank-top 15 -k 20 \\
        --system baseline --out eval/runs/autoresearch-current.json

Pass --rebuild once per vault session if the index hasn't been built with
vector support yet (``no such table: vec_index`` means this).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import path_normalize as pn  # noqa: E402


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _golden_set_sha256(golden_path: str) -> str | None:
    try:
        return hashlib.sha256(Path(golden_path).read_bytes()).hexdigest()
    except OSError:
        return None


def _fingerprint(index_stats: dict, golden_path: str) -> dict:
    """BL-01 (BR-06): the corpus size/shape a run was captured against, so a
    score from one vault generation is never silently gated against another.
    Missing pieces -> null rather than a crash (index_stats may itself be {}
    on an unbuilt index)."""
    # The version of the CODE THAT RAN, not of whatever wheel is registered in
    # this interpreter: brain.__version__ prefers importlib.metadata (correct
    # for an installed host, ADR-0005), which on a source checkout reports the
    # stale editable install instead — a fingerprint that mislabels the engine
    # it measured defeats the point. brain._version ships in the wheel too, so
    # it is the truthful stamp in both cases.
    try:
        from brain._version import __version__ as engine_version
    except Exception:  # fail-open: falls back to the package version  # noqa: BLE001 — falls back to brain.__version__ for the fingerprint
        try:
            from brain import __version__ as engine_version
        except Exception:  # fail-open: engine version unknown  # noqa: BLE001 — records engine_version as None instead of failing the capture
            engine_version = None
    return {
        "notes": index_stats.get("notes"),
        "chunks": index_stats.get("chunks"),
        "embed_model": index_stats.get("embed_model"),
        "embed_dim": index_stats.get("embed_dim"),
        "engine_version": engine_version,
        "golden_set_sha256": _golden_set_sha256(golden_path),
    }


def _build_parser() -> argparse.ArgumentParser:
    """The capture command line. Every help string here is contract."""
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--golden", required=True)
    ap.add_argument("--vault", default=os.environ.get("BRAIN_VAULT", "vault"),
                    help="vault to retrieve over (default: $BRAIN_VAULT or ./vault)")
    ap.add_argument("--system", required=True, help="run label, e.g. 'current' or 'rrf40'")
    ap.add_argument("--out", required=True)
    ap.add_argument("-k", type=int, default=20,
                    help="agentic-budget default (matches gate.py --metric recall@20)")
    ap.add_argument("--rrf-k", type=int, default=60)
    ap.add_argument("--shipped-defaults", action="store_true",
                    help="capture using shipped reranker defaults (rerank=True, rerank_top=20); "
                         "fails loud if no real reranker is available")
    ap.add_argument("--bare", action="store_true",
                    help="explicit bare hybrid retrieval (rerank=False) for A/B studies")
    ap.add_argument("--rerank", dest="rerank", action="store_true", default=None)
    ap.add_argument("--no-rerank", dest="rerank", action="store_false")
    ap.add_argument("--rerank-top", type=int, default=None)
    # RK-02: the gate is ON unless disabled, so a capture that never named it
    # measured the gated path without saying so. Default None = "not typed"
    # (same precedence as the CLI flag); the RESOLVED value is stamped into
    # params below, so a run file can never again be ambiguous about which
    # rerank path produced it.
    ap.add_argument("--rerank-gate", dest="rerank_gate",
                    action=argparse.BooleanOptionalAction, default=None,
                    help="adaptive rerank gate (RK-02); ON by default, "
                         "--no-rerank-gate forces unconditional reranking")
    ap.add_argument("--warmup", type=int, default=0,
                    help="unmeasured searches per query before timing (default: 0)")
    ap.add_argument("--samples", type=int, default=1,
                    help="measured searches per query; latency stores their median (default: 1)")
    ap.add_argument("--map", default=None,
                    help="optional JSON {brain_rel_path: canonical_source_path}")
    ap.add_argument("--source-root", default=None,
                    help="optional source tree to import brain from (for clean A/B baselines)")
    ap.add_argument("--derived-index-only", action="store_true",
                    help="build/query only the disposable BRAIN_INDEX_DIR index; never "
                         "take the vault's host writer lock (for read-only eval corpora)")
    ap.add_argument("--index-db", default=None,
                    help="optional prebuilt SQLite index to query directly; requires "
                         "--derived-index-only and is never rebuilt")
    ap.add_argument("--read-only-index", action="store_true",
                    help="open --index-db mode=ro so a captured snapshot cannot be mutated")
    ap.add_argument("--embedder", default="hash",
                    help="embedder passed to BrainIndex in derived-index mode "
                         "(default: hash; use auto only for a compatible prebuilt snapshot)")
    ap.add_argument("--vector-backend", default="brute-force",
                    choices=["auto", "brute-force", "sqlite-vec"],
                    help="vector backend passed to BrainIndex in derived-index mode")
    ap.add_argument("--rebuild", action="store_true",
                    help="rebuild the index before capture (needed once if the "
                         "vault's index predates vector support)")
    return ap


def _validate_args(ap: argparse.ArgumentParser, args) -> None:
    """Refuse an argument set that would capture something other than it claims."""
    if args.warmup < 0:
        ap.error("--warmup must be >= 0")
    if args.samples < 1:
        ap.error("--samples must be >= 1")
    if args.index_db and not args.derived_index_only:
        ap.error("--index-db requires --derived-index-only")
    if args.read_only_index and not args.index_db:
        ap.error("--read-only-index requires --index-db")
    if args.index_db and args.rebuild:
        ap.error("--index-db cannot be combined with --rebuild")
    if args.shipped_defaults and args.bare:
        ap.error("--shipped-defaults cannot be combined with --bare")
    if args.shipped_defaults and args.rerank is False:
        ap.error("--shipped-defaults cannot be combined with --no-rerank")
    if args.bare and args.rerank is True:
        ap.error("--bare cannot be combined with --rerank")
    if args.shipped_defaults:
        args.rerank = True
        if args.rerank_top is None:
            args.rerank_top = 20
    elif args.bare:
        args.rerank = False
    elif args.rerank is None:
        args.rerank = False
    if args.rerank_top is None:
        args.rerank_top = 20 if args.rerank else 15


def _preflight_reranker(args):
    """Fail loud when reranking is requested but no real reranker is available."""
    if not args.rerank:
        return None
    from brain.retrieval.rerank import NoopReranker, get_reranker
    reranker = get_reranker("auto")
    if isinstance(reranker, NoopReranker):
        print(
            "ERROR: reranking requested (--shipped-defaults / --rerank) but no real "
            "reranker is available (get_reranker('auto') returned NoopReranker). "
            "Refusing to silently degrade to bare retrieval; install/warm the "
            "ONNX reranker weights or pass --bare explicitly.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return reranker


def _preflight_backend(ap: argparse.ArgumentParser, args) -> None:
    """Fail BEFORE any capture work if the chosen backend cannot be imported,
    or if a named prebuilt index is not there.

    Evaluation corpora can be intentionally mounted read-only. BrainCore
    correctly takes a host writer lock before a production rebuild, but that
    lock belongs under the canonical vault and is neither needed nor permitted
    for a disposable benchmark index. The derived-index lane builds the cache
    directly instead: input notes remain read-only and BRAIN_INDEX_DIR remains
    the sole write target."""
    if args.derived_index_only:
        if args.index_db and not Path(args.index_db).is_file():
            ap.error(f"--index-db does not exist: {args.index_db}")
        modules = ("brain.config", "brain.retrieval.embed", "brain.index", "brain.retrieval.vectors")
    else:
        modules = ("brain.core",)
    for name in modules:
        importlib.import_module(name)


def _load_mapping(ap: argparse.ArgumentParser, map_path: str | None) -> dict[str, str] | None:
    """The optional {brain_rel_path: canonical_source_path} projection.

    S02's owner-vault mapping is deliberately evidence-bearing: alongside the
    actual projection it records its resolution/coverage proof. The original
    bare map form is still accepted so ordinary captures stay
    backward-compatible."""
    if not map_path:
        return None
    mapping_document = json.loads(Path(map_path).read_text(encoding="utf-8"))
    candidate = mapping_document.get("mapping") if isinstance(mapping_document, dict) else None
    if candidate is None:
        candidate = mapping_document
    if not isinstance(candidate, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in candidate.items()
    ):
        ap.error("--map must be a JSON string-to-string map or contain a string-to-string 'mapping' object")
    return candidate


def _open_search(args, vault_root: str):
    """The search callable and the index_state block describing what produced it."""
    if args.derived_index_only:
        from brain import config
        from brain.retrieval.embed import get_embedder
        from brain.index import BrainIndex
        from brain.retrieval.vectors import get_backend
        db_path = (Path(args.index_db).resolve()
                   if args.index_db else config.index_path(vault_root))
        index = BrainIndex(
            db_path=db_path,
            backend=get_backend(args.vector_backend),
            embedder=get_embedder(args.embedder),
            read_only=args.read_only_index,
        )
        if args.rebuild:
            info = index.rebuild(Path(vault_root))
            print(f"rebuilt: {info.get('indexed')} notes, backend={info.get('backend')}, "
                  f"model={info.get('embed_model')}")
        index_stats = index.stats()
        search_fn = index.hybrid_search_with_trace if args.rerank else index.hybrid_search
        return search_fn, {
            "index": index_stats,
            "prebuilt_index": str(db_path) if args.index_db else None,
            "read_only_index": args.read_only_index,
        }, index_stats

    from brain.core import BrainCore
    core = BrainCore(vault=vault_root)
    if args.rebuild:
        info = core.rebuild()
        print(f"rebuilt: {info.get('indexed')} notes, backend={info.get('backend')}, "
              f"model={info.get('embed_model')}")
    index_stats = {}
    try:
        status = core.status()
        index_stats = status.get("index") or {}
        index_state = {"index": index_stats}
    except Exception:  # fail-open: status is optional metadata  # noqa: BLE001 — records an empty index_state and the capture goes on
        index_state = {}
    search_fn = core.hybrid_search_with_trace if args.rerank else core.hybrid_search
    return search_fn, index_state, index_stats


def _unpack_search_result(result):
    """Support both plain ``list[Hit]`` and ``(list[Hit], trace)`` search callables."""
    if isinstance(result, tuple) and len(result) == 2:
        return result[0], result[1]
    return result, None


def _verify_rerank_trace(qid: str, hits: list, trace) -> None:
    """Fail loud (exit 2) if reranking silently fell back to unreranked order during search."""
    if trace is None or not hits:
        return
    gate = getattr(trace, "rerank_gate", None) or {}
    if gate.get("skipped"):
        return
    records = getattr(trace, "_records", None) or {}
    pinned_count = sum(1 for r in records.values() if (r.get("pin") or {}).get("applied"))
    if len(hits) <= pinned_count:
        return
    if not getattr(trace, "rerank_applied", False):
        print(
            f"ERROR: reranking fell back to unreranked order during search for query {qid!r} "
            "(trace.rerank_applied=False without adaptive gate skip). "
            "Refusing to record a silently degraded run; check reranker timeout/runtime "
            "or pass --bare explicitly.",
            file=sys.stderr,
        )
        raise SystemExit(2)


def _capture_one(search, q: dict, args, vault_root: str,
                 mapping: dict[str, str] | None,
                 outcome: dict | None = None) -> tuple[float, dict[str, float]]:
    """One query's median latency and its best score per canonical doc key.

    EV-01/EV-02: when ``outcome`` is given it is filled with the RAW hit count
    (before the document-key de-duplication below) and the top hit's evidence
    label, so the scorecard can count empty and capped queries honestly."""
    for _ in range(args.warmup):
        search(q["text"], k=args.k, rerank=args.rerank,
               rerank_top=args.rerank_top, rrf_k=args.rrf_k,
               rerank_gate=args.rerank_gate)
    samples: list[float] = []
    hits = []
    for _ in range(args.samples):
        t0 = time.perf_counter()
        raw = search(q["text"], k=args.k, rerank=args.rerank,
                     rerank_top=args.rerank_top, rrf_k=args.rrf_k,
                     rerank_gate=args.rerank_gate)
        samples.append((time.perf_counter() - t0) * 1000.0)
        hits, trace = _unpack_search_result(raw)
        if args.rerank:
            _verify_rerank_trace(q.get("id", "<unknown>"), hits, trace)

    doc_scores: dict[str, float] = {}
    n_hits = len(hits)
    if outcome is not None:
        outcome["raw_hits"] = n_hits
        outcome["top_evidence"] = (getattr(hits[0], "evidence", None) or None) if hits else None
    for position, h in enumerate(hits):
        rel = os.path.relpath(h.path, vault_root) if os.path.isabs(h.path) else h.path
        # ``src`` is the frozen canonical key, often a pre-migration path
        # that no longer exists on disk.  Temporal state belongs to the
        # *physical migrated note* (``rel``), then the result is emitted
        # under its canonical qrel key.  Resolving after mapping made every
        # migrated temporal note fall through to a path-date guess.
        src = pn.normalize(rel, mapping)
        if q.get("stratum") == "temporal":
            vstate, _ = pn.resolve_version(rel, vault_root)
            src = f"{src}#{vstate}"
        # Reranking reorders hits without rewriting Hit.score (RRF scale), so
        # emit rank-derived scores (n - position) when reranking is on so
        # harness_direct._ranked() preserves the reranked order.
        score = float(n_hits - position) if args.rerank else h.score
        if src not in doc_scores or score > doc_scores[src]:
            doc_scores[src] = score
    return round(statistics.median(samples), 2), doc_scores


def _run_queries(search, qmeta: dict, args, vault_root: str, mapping):
    """Run every query. A query that raises is recorded as an error with its
    exception type and an empty run; SystemExit (a failed rerank) still stops
    the capture."""
    runs: dict[str, dict[str, float]] = {}
    latency: dict[str, float] = {}
    outcomes: dict[str, dict] = {}
    for qid, q in qmeta.items():
        oc: dict = {"raw_hits": 0, "top_evidence": None, "error_type": None}
        try:
            latency[qid], runs[qid] = _capture_one(search, q, args, vault_root, mapping, oc)
            oc["status"] = "ok" if oc["raw_hits"] else "empty"
        except Exception as exc:  # noqa: BLE001 — recorded as a query error; the scorecard and gate refuse it
            latency[qid], runs[qid] = 0.0, {}
            oc.update(status="error", error_type=type(exc).__name__)
        outcomes[qid] = oc
    return runs, latency, outcomes


def main() -> int:
    ap = _build_parser()
    args = ap.parse_args()
    _validate_args(ap, args)

    source_root = Path(args.source_root).resolve() if args.source_root else REPO / "src"
    sys.path.insert(0, str(source_root))
    _preflight_backend(ap, args)
    preflight_reranker = _preflight_reranker(args)

    golden = json.loads(Path(args.golden).read_text(encoding="utf-8"))
    qmeta = {q["id"]: q for q in golden["queries"]}
    mapping = _load_mapping(ap, args.map)

    vault_root = str(Path(args.vault).resolve())
    search, index_state, index_stats = _open_search(args, vault_root)

    index_state["fingerprint"] = _fingerprint(index_stats, args.golden)
    from brain.index import rerank_gate_enabled
    rerank_gate_on = bool(rerank_gate_enabled(args.rerank_gate))
    params = {"rrf_k": args.rrf_k, "rerank": args.rerank, "rerank_top": args.rerank_top,
              "rerank_gate": rerank_gate_on,
              "rerank_gate_disabled": not rerank_gate_on,
              "rerank_gate_requested": args.rerank_gate}
    if preflight_reranker is not None:
        params["rerank_backend"] = type(preflight_reranker).__name__
        params["rerank_model"] = getattr(preflight_reranker, "model_id", None)
        onnx_dir = (
            getattr(preflight_reranker, "_local_dir", None)
            or os.environ.get("BRAIN_RERANKER_ONNX_DIR")
        )
        params["rerank_onnx_dir"] = os.path.realpath(onnx_dir) if onnx_dir else None
    index_state.update({"params": params, "vault": vault_root, "source_root": str(source_root)})
    if args.rerank:
        index_state["score_semantics"] = "rank-derived (n - position), preserves reranked order"

    runs, latency, outcomes = _run_queries(search, qmeta, args, vault_root, mapping)
    if outcomes and all(o["status"] == "error" for o in outcomes.values()):
        # Every query raised: the index is unusable, not one bad query. Fatal.
        print("ERROR: every query raised (first error type: "
              f"{next(iter(outcomes.values()))['error_type']}); index unusable.",
              file=sys.stderr)
        return 2

    out = {
        "system": args.system,
        "rerank": bool(args.rerank),
        "captured": _iso(),
        "index_state": index_state,
        "k": args.k,
        "runs": runs,
        "outcomes": outcomes,
        "latency_ms": latency,
        "timing": {
            "warmup_per_query": args.warmup,
            "samples_per_query": args.samples,
            "statistic": "median",
        },
        "scope": {"queries_captured": sorted(runs), "n": len(runs),
                  "egress": "retrieval-primitive (no egress filter)",
                  "mapped": bool(mapping)},
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")
    print(f"captured {len(runs)} queries [{args.system}] rrf_k={args.rrf_k} "
          f"rerank={args.rerank} rerank_top={args.rerank_top} k={args.k} -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
