#!/usr/bin/env python3
"""Direct-metrics A/B harness — a ranx-free drop-in for ``eval/harness.py``.

Identical inputs, identical output schema (so ``eval/gate.py`` consumes it
unchanged), identical metrics — but the metrics are computed directly instead of
through ranx. Motivation: ranx hangs/fails under Python 3.14 (numba), the only
interpreter with the ``fastembed``/``onnxruntime`` stack in this environment, so
the e5-large re-run cannot depend on it. The implementations match ranx's
conventions (validated bit-for-bit against the committed MiniLM ranx scorecard,
``_evidence/s10/real-ab-scorecard.json``, before this harness was trusted):

  * recall@k  = |relevant ∩ top-k| / |relevant|     (binary relevance, grade>0)
  * ndcg@k    = DCG@k / IDCG@k, linear gain (grade), discount 1/log2(rank+1)
  * mrr@k     = 1 / rank of first relevant in top-k, else 0

Ranking: docs sorted by score descending; ties broken by the run dict's
insertion order (Python stable sort), matching ranx. An empty retrieval scores 0
on every metric (no crash). Scoring is PAIRED: only qids present in BOTH runs and
in qrels are scored, and the scope is reported.

Usage (same flags as harness.py):
    python3 eval/harness_direct.py \
        --golden eval/golden_set.json --qrels eval/qrels/qrels.json \
        --current eval/runs/current_sc.frozen.json \
        --new eval/runs/new_brain_real_e5large.json \
        --out _evidence/s10/real-ab-scorecard-e5large.json \
        --md  _evidence/s10/real-ab-scorecard-e5large.md \
        --session s10-e5large
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import path_normalize as pn  # noqa: E402

# The GATING metric family. ``eval/gate.py`` decides from these, and
# ``eval/ne_upgrade_gate.py`` imports this exact list and requires every member
# to be non-inferior — so nothing may be appended here without changing what
# those two gates mean.
METRICS = ["recall@5", "recall@10", "recall@20", "ndcg@10", "mrr@10"]

# Reported alongside, never gated on: bpref (HYG-01/s06). Under INCOMPLETE
# judgments — 66 queries, 1-4 judged docs each, no judged negatives at all —
# recall is the most fragile metric there is: a run that surfaces a genuinely
# relevant but UNJUDGED document is scored as if it had surfaced junk, so a
# fusion change that finds new good documents can read as a regression. bpref
# ignores unjudged documents entirely, which is the point of reporting it.
SECONDARY_METRICS = ["bpref"]
SCORED_METRICS = METRICS + SECONDARY_METRICS

# HYG-01: the stratum was called ``monolingual_es`` until 2026-08-09. Its gold
# documents are English prose (verified: all six, 2026-08-09), so it always
# tested cross-lingual ES->EN retrieval and the old name asserted the opposite.
# Frozen artifacts keep the old name — they carry engine+corpus fingerprints and
# rewriting one makes it uncomparable — so the SCORER reads the old name as an
# alias instead.
#
# PT-01, same day, same defect on the other language: ``monolingual_pt`` ->
# ``cross_lingual_pt_en``. All 22 gold documents behind its 12 Portuguese
# questions resolved against the live corpus (codename map applied, 22/22, none
# unresolved) and every one is English prose.
STRATUM_ALIASES = {"monolingual_es": "cross_lingual_es_en",
                   "monolingual_pt": "cross_lingual_pt_en"}


def canonical_stratum(name: str) -> str:
    return STRATUM_ALIASES.get(name, name)


def _load(p: str) -> dict:
    return json.loads(Path(p).read_text(encoding="utf-8"))


def _pctl(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 2)


def _ranked(run_doc: dict[str, float]) -> list[str]:
    """Docs ordered by score desc; ties keep run-dict insertion order (stable
    sort). Validated against the committed MiniLM ranx scorecard: this reproduces
    every recall@{5,10,20} segment value AND every per-query recall@10 (the gate
    inputs) bit-exact. A handful of nDCG@10/MRR@10 values in two ES *smoke* (n=6,
    non-gating) segments differ by <=0.002 from ranx — an irreducible tie-order
    nuance in reported-only secondary metrics; it does not touch the gate."""
    return [d for d, _ in sorted(run_doc.items(), key=lambda kv: -kv[1])]


def _recall_at_k(rel: dict[str, int], ranked: list[str], k: int) -> float:
    rels = {d for d, g in rel.items() if g > 0}
    if not rels:
        return 0.0
    hit = sum(1 for d in ranked[:k] if d in rels)
    return hit / len(rels)


def _ndcg_at_k(rel: dict[str, int], ranked: list[str], k: int) -> float:
    dcg = 0.0
    for i, d in enumerate(ranked[:k], start=1):
        g = rel.get(d, 0)
        if g > 0:
            dcg += g / math.log2(i + 1)
    ideal = sorted((g for g in rel.values() if g > 0), reverse=True)[:k]
    idcg = sum(g / math.log2(i + 1) for i, g in enumerate(ideal, start=1))
    return (dcg / idcg) if idcg > 0 else 0.0


def _mrr_at_k(rel: dict[str, int], ranked: list[str], k: int) -> float:
    rels = {d for d, g in rel.items() if g > 0}
    for i, d in enumerate(ranked[:k], start=1):
        if d in rels:
            return 1.0 / i
    return 0.0


def _bpref(rel: dict[str, int], ranked: list[str]) -> float:
    """bpref (Buckley & Voorhees, SIGIR 2004) — the judgment-robust metric.

    bpref = (1/R) * sum over each retrieved relevant doc r of
            1 - |judged NON-relevant docs ranked above r| / min(R, N)

    R = judged relevant (grade > 0), N = judged non-relevant (grade == 0).
    UNJUDGED documents in the ranking are ignored outright — they neither help
    nor hurt — which is exactly what makes it robust to an incomplete pool.

    N == 0 (this vault's qrels judge no negatives) is not undefined: with no
    judged non-relevant document in existence the count above every r is 0, so
    every retrieved relevant doc contributes 1.0 and bpref collapses to
    "fraction of judged-relevant documents present anywhere in the returned
    list". That is a genuinely different reading from recall@10 — depth-blind
    and unjudged-blind — not a restatement of it. It goes up when the pool of
    judged negatives grows (s03 pools per leg), which is when it starts to bite.
    """
    rels = {d for d, g in rel.items() if g > 0}
    nonrels = {d for d, g in rel.items() if g == 0}
    if not rels:
        return 0.0
    cap = min(len(rels), len(nonrels))
    seen_nonrel = 0
    total = 0.0
    for d in ranked:
        if d in nonrels:
            seen_nonrel += 1
        elif d in rels:
            total += 1.0 if cap == 0 else 1.0 - min(seen_nonrel, cap) / cap
    return total / len(rels)


def _metric(name: str, rel: dict[str, int], ranked: list[str]) -> float:
    if name == "bpref":
        return _bpref(rel, ranked)
    kind, k = name.split("@")
    k = int(k)
    if kind == "recall":
        return _recall_at_k(rel, ranked, k)
    if kind == "ndcg":
        return _ndcg_at_k(rel, ranked, k)
    if kind == "mrr":
        return _mrr_at_k(rel, ranked, k)
    raise ValueError(name)


def _seg_eval(qrels_d: dict, run_d: dict, qids: list[str]) -> dict:
    qd = [q for q in qids if q in qrels_d and qrels_d[q]]
    if not qd:
        return {}
    out: dict[str, float] = {}
    for m in SCORED_METRICS:
        vals = [_metric(m, qrels_d[q], _ranked(run_d.get(q) or {})) for q in qd]
        out[m] = round(sum(vals) / len(vals), 4)
    out["n"] = len(qd)
    return out


def _per_query_recall(qrels_d: dict, run_d: dict, qids: list[str], k: int = 10) -> dict:
    out = {}
    for q in qids:
        if q not in qrels_d or not qrels_d[q]:
            continue
        out[q] = round(_recall_at_k(qrels_d[q], _ranked(run_d.get(q) or {}), k), 6)
    return out


def _remap_qrels(qrels_d: dict, cmap: dict) -> tuple[dict, int]:
    """Apply the codename map to the QRELS doc keys, and count what it moved.

    HYG-02 — reconcile the fixture's anonymization scheme with the corpus
    BEFORE any doc key is compared. Applied to the qrels side only: a run
    already speaks the corpus's own namespace. Never silent — the scorecard
    stamps which map was used and how many keys it moved, so "no map" and
    "map that changed nothing" stay distinguishable."""
    if not cmap:
        return qrels_d, 0
    rewritten = 0
    remapped = {}
    for qid, docs in qrels_d.items():
        out_docs = {}
        for doc, grade in docs.items():
            new_doc = pn.apply_codenames(doc, cmap)
            rewritten += new_doc != doc
            out_docs[new_doc] = grade
        remapped[qid] = out_docs
    return remapped, rewritten


def _segments(qids: list[str], qmeta: dict, qstratum) -> dict[str, list[str]]:
    """The scored ids split into the segments the scorecard reports."""
    segs = {"overall": qids}
    for lng in sorted({qmeta[q]["lang"] for q in qids if q in qmeta}):
        segs[f"lang:{lng}"] = [q for q in qids if qmeta[q]["lang"] == lng]
    for st in sorted({qstratum(q) for q in qids if q in qmeta}):
        segs[f"class:{st}"] = [q for q in qids if qstratum(q) == st]
    segs["held_out"] = [q for q in qids if qmeta.get(q, {}).get("held_out")]
    return segs


def _power_of(seg_name: str, cov: dict, strata_cov: dict) -> str:
    """One segment's power label, from the golden set's own coverage block."""
    if seg_name == "overall":
        return "gate"
    if seg_name.startswith("class:"):
        return strata_cov.get(seg_name[6:], {}).get("power", "smoke")
    if seg_name.startswith("lang:"):
        return cov.get("languages", {}).get(seg_name[5:], {}).get("power", "smoke")
    return "smoke"


def _segment_metrics(qrels_d, cur_runs, new_runs, segs, cov, strata_cov) -> dict:
    """current/new/delta per segment, skipping segments neither system scored."""
    by_segment = {}
    for seg, qids in segs.items():
        cur_m = _seg_eval(qrels_d, cur_runs, qids)
        new_m = _seg_eval(qrels_d, new_runs, qids)
        if not cur_m and not new_m:
            continue
        delta = {}
        for m in SCORED_METRICS:
            if m in cur_m and m in new_m:
                delta[m] = round(new_m[m] - cur_m[m], 4)
        by_segment[seg] = {
            "n": new_m.get("n", cur_m.get("n", 0)),
            "power": _power_of(seg, cov, strata_cov),
            "current": cur_m, "new": new_m, "delta": delta,
        }
    return by_segment


def _bpref_diagnostics(qrels_d: dict, scored: list[str]) -> dict:
    """Report how many scored queries carry judged grade-0 negatives (N > 0).

    Only queries with non-empty judgment maps are counted (matching ``_seg_eval``
    and ``_per_query_recall``). When N == 0 for a query, TREC bpref degrades to
    depth-blind recall (identical to recall@k whenever k >= len(ranked)). Surfacing
    this explicitly keeps zero-negative qrels from masquerading as a real bpref
    measurement.
    """
    effective = [q for q in scored if qrels_d.get(q)]
    with_neg = sum(
        1 for q in effective
        if any(g == 0 for g in qrels_d[q].values())
    )
    without_neg = len(effective) - with_neg
    warning = None
    if effective and without_neg > 0:
        warning = (
            f"N==0 judged grade-0 negatives in {without_neg}/{len(effective)} scored "
            f"queries; bpref degrades to depth-blind recall on those queries."
        )
    return {
        "scored_queries": len(effective),
        "queries_with_negatives": with_neg,
        "queries_without_negatives": without_neg,
        "warning": warning,
    }


def capture_counts(cap: dict) -> dict:
    """EV-01: n_queries / n_error / n_empty / n_capped from a capture's
    per-query outcomes. A legacy capture (no outcomes) yields None for every
    count, printed as `unknown`, never 0. n_capped uses the RAW hit count
    (before document-key de-duplication) against the capture's k."""
    oc = cap.get("outcomes")
    if not isinstance(oc, dict):
        return {"n_queries": None, "n_error": None, "n_empty": None, "n_capped": None}
    k = cap.get("k")
    vals = list(oc.values())
    return {
        "n_queries": len(vals),
        "n_error": sum(1 for o in vals if o.get("status") == "error"),
        "n_empty": sum(1 for o in vals if o.get("status") == "empty"),
        "n_capped": sum(1 for o in vals
                        if o.get("status") == "ok" and k is not None and o.get("raw_hits") == k),
    }


def format_counts(c: dict) -> str:
    """One header fragment, `unknown` for a count the capture never recorded."""
    return " ".join(f"{key}={'unknown' if c.get(key) is None else c[key]}"
                    for key in ("n_queries", "n_error", "n_empty", "n_capped"))


# EV-02: evidence labels that mean "the engine is confident this note answers".
CONFIDENT_EVIDENCE = frozenset({"alias_hit", "exact_title_match", "keyword_exact",
                                "high_vector_match"})


def cal_scorecard(cap: dict) -> dict:
    """EV-02: score a capture of the unanswerable (cal) queries. A query is a
    false-confident hit when its top hit carries a confident evidence label.
    Empty = not confident. A non-empty result with no label is unscorable. The
    rate is only given when nothing is unscorable or errored."""
    oc = cap.get("outcomes")
    if not isinstance(oc, dict):
        raise ValueError("capture has no outcomes (pre-EV-01 capture); re-capture")
    vals = list(oc.values())
    n_error = sum(1 for o in vals if o.get("status") == "error")
    n_empty = sum(1 for o in vals if o.get("status") == "empty")
    live = [o for o in vals if o.get("status") == "ok"]
    n_unscorable = sum(1 for o in live if not o.get("top_evidence"))
    n_conf = sum(1 for o in live if o.get("top_evidence") in CONFIDENT_EVIDENCE)
    rate = n_conf / len(vals) if vals and not n_unscorable and not n_error else "unscorable"
    return {"attempted": len(vals), "confident": n_conf, "empty": n_empty,
            "unscorable": n_unscorable, "errored": n_error,
            "false_confident_hit_rate": rate}


def _build_scorecard(golden: dict, qrels_d: dict, cur: dict, new: dict,
                     session: str, cmap_path, cmap: dict,
                     cmap_rewritten: int) -> dict:
    """The whole scorecard for one paired current-vs-new capture."""
    qmeta = {q["id"]: q for q in golden["queries"]}
    cur_runs, new_runs = cur["runs"], new["runs"]
    cur_lat, new_lat = cur.get("latency_ms", {}), new.get("latency_ms", {})

    scored = sorted(set(cur_runs) & set(new_runs) & set(qrels_d))
    missing_current = sorted(set(qrels_d) - set(cur_runs))
    missing_new = sorted(set(qrels_d) - set(new_runs))
    bpref_diag = _bpref_diagnostics(qrels_d, scored)

    def qstratum(qid: str) -> str:
        return canonical_stratum(qmeta[qid]["stratum"])

    cov = golden.get("coverage", {})
    strata_cov = {canonical_stratum(k): v for k, v in cov.get("strata", {}).items()}

    cl = [cur_lat[q] for q in scored if q in cur_lat]
    nl = [new_lat[q] for q in scored if q in new_lat]

    return {
        "session": session,
        "metrics_engine": "direct (ranx-free; validated vs ranx on MiniLM scorecard)",
        "golden_set": {"schema": golden.get("schema_version"),
                       "total_queries": len(golden["queries"])},
        "current_system": {"label": cur.get("system"), "captured": cur.get("captured"),
                           "index_state": cur.get("index_state"), "scope": cur.get("scope")},
        "new_system": {"label": new.get("system"), "captured": new.get("captured"),
                       "index_state": new.get("index_state"), "scope": new.get("scope")},
        "paired_scope": {"scored_n": len(scored), "scored_ids": scored,
                         "missing_from_current": missing_current,
                         "missing_from_new": missing_new},
        "capture_counts": {"current": capture_counts(cur), "new": capture_counts(new)},
        "bpref_diagnostics": bpref_diag,
        "metrics": {"by_segment": _segment_metrics(
            qrels_d, cur_runs, new_runs,
            _segments(scored, qmeta, qstratum), cov, strata_cov)},
        "latency_ms": {
            "current": {"p50": _pctl(cl, 0.50), "p95": _pctl(cl, 0.95), "n": len(cl)},
            "new": {"p50": _pctl(nl, 0.50), "p95": _pctl(nl, 0.95), "n": len(nl)},
        },
        "per_query_recall@10": {
            "current": _per_query_recall(qrels_d, cur_runs, scored),
            "new": _per_query_recall(qrels_d, new_runs, scored),
        },
        # Per-query recall@20 too — the AGENTIC-budget metric (the agent reads its
        # whole returned working set, not just the top 10). gate.py --metric
        # recall@20 runs the same non-inferiority test on these.
        "per_query_recall@20": {
            "current": _per_query_recall(qrels_d, cur_runs, scored, k=20),
            "new": _per_query_recall(qrels_d, new_runs, scored, k=20),
        },
        "_qlang": {q: qmeta[q]["lang"] for q in scored if q in qmeta},
        "_qstratum": {q: qstratum(q) for q in scored if q in qmeta},
        # HYG-02: which codename map scored this card. `entries: 0` with a
        # present path means the file was absent (identity); a present map that
        # rewrote nothing reads as entries>0, rewritten_doc_keys=0.
        "codename_map": {"path": str(cmap_path), "entries": len(cmap),
                         "rewritten_doc_keys": cmap_rewritten},
    }


def _markdown_report(scorecard: dict, cur: dict, new: dict, session: str,
                     cmap_path, cmap: dict, cmap_rewritten: int) -> str:
    """The human-readable twin of the scorecard JSON."""
    scope = scorecard["paired_scope"]
    lines = [f"# A/B scorecard ({session}) — current (SC) vs new (brain)", "",
             f"- current: `{cur.get('system')}` captured {cur.get('captured')}",
             f"- new: `{new.get('system')}` captured {new.get('captured')}",
             f"- metrics engine: {scorecard['metrics_engine']}",
             f"- capture counts current: {format_counts(scorecard['capture_counts']['current'])}",
             f"- capture counts new: {format_counts(scorecard['capture_counts']['new'])}",
             f"- paired scored set: **{scope['scored_n']}** queries "
             f"(missing from current: {len(scope['missing_from_current'])}, "
             f"from new: {len(scope['missing_from_new'])})",
             f"- codename map: `{cmap_path}` — {len(cmap)} entries, "
             f"{cmap_rewritten} qrel doc keys rewritten",
             "", "## Metrics by segment", "",
             "| segment | n | power | R@10 cur | R@10 new | Δ R@10 | nDCG@10 cur | nDCG@10 new "
             "| MRR@10 cur | MRR@10 new | bpref cur | bpref new | Δ bpref |",
             "|---|--:|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|"]
    for seg, d in scorecard["metrics"]["by_segment"].items():
        c, n, dl = d["current"], d["new"], d["delta"]
        lines.append(
            f"| {seg} | {d['n']} | {d['power']} | {c.get('recall@10','-')} | "
            f"{n.get('recall@10','-')} | {dl.get('recall@10','-')} | "
            f"{c.get('ndcg@10','-')} | {n.get('ndcg@10','-')} | "
            f"{c.get('mrr@10','-')} | {n.get('mrr@10','-')} | "
            f"{c.get('bpref','-')} | {n.get('bpref','-')} | {dl.get('bpref','-')} |")
    lat = scorecard["latency_ms"]
    lines += ["", "## Latency (ms)", "",
              f"- current p50={lat['current']['p50']} p95={lat['current']['p95']}",
              f"- new p50={lat['new']['p50']} p95={lat['new']['p95']}", ""]
    return "\n".join(lines) + "\n"


def _cal_main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="harness_direct.py --cal")
    ap.add_argument("--cal", required=True, help="capture of eval/golden_set_cal.json")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    card = cal_scorecard(_load(args.cal))
    if args.out:
        Path(args.out).write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
    print("cal (reported apart from recall): " + " ".join(f"{k}={v}" for k, v in card.items()))
    return 0


def main() -> int:
    if "--cal" in sys.argv[1:]:
        return _cal_main(sys.argv[1:])
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--golden", required=True)
    ap.add_argument("--qrels", required=True)
    ap.add_argument("--current", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--md", default=None)
    ap.add_argument("--session", default="s05")
    ap.add_argument("--codename-map", default=None,
                    help="HYG-02: fixture-codename -> corpus-name map applied to the "
                         "QRELS doc keys before they are matched against a run's doc "
                         f"keys (default: {pn.CODENAME_MAP_PATH}; absent == identity). "
                         "Pass /dev/null to score with the map deliberately off.")
    args = ap.parse_args()

    cur, new = _load(args.current), _load(args.new)
    cmap_path = args.codename_map or pn.CODENAME_MAP_PATH
    cmap = pn.load_codename_map(args.codename_map)
    qrels_d, cmap_rewritten = _remap_qrels(_load(args.qrels), cmap)

    scorecard = _build_scorecard(_load(args.golden), qrels_d, cur, new,
                                 args.session, cmap_path, cmap, cmap_rewritten)

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(scorecard, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")
    if args.md:
        Path(args.md).write_text(
            _markdown_report(scorecard, cur, new, args.session, cmap_path,
                             cmap, cmap_rewritten), encoding="utf-8")

    if scorecard["bpref_diagnostics"]["warning"]:
        print(f"WARNING: {scorecard['bpref_diagnostics']['warning']}", file=sys.stderr)

    cc = scorecard["capture_counts"]
    print(f"current: {format_counts(cc['current'])} | new: {format_counts(cc['new'])}")
    print(f"scored {scorecard['paired_scope']['scored_n']} paired queries; "
          f"segments={len(scorecard['metrics']['by_segment'])}; "
          f"codename_map={len(cmap)} entries -> {cmap_rewritten} qrel doc keys rewritten")
    print(f"wrote {args.out}" + (f" + {args.md}" if args.md else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
