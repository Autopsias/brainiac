"""Derived wikilink graph: BFS + Personalized PageRank, DISCOVERY-ONLY (RET-03).

Structure in this vault is wikilinks, not folders (substrate-spec §1). For a
multi-entity / multi-hop question, following ``[[links]]`` between notes surfaces
context that neither lexical nor dense retrieval reaches in one shot. Two
on-demand traversals are offered:

  * **Wikilink-BFS** — breadth-first neighbours of a seed set out to ``depth``
    hops (treating links as undirected so backlinks count).
  * **Personalized PageRank (PPR)** — random-walk-with-restart biased to the
    seed set; ranks the whole reachable neighbourhood by graph centrality
    *relative to the seeds*. Better than raw BFS when many notes are 1-2 hops
    out and you want the few that matter.

THE GRAPH IS DISCOVERY-ONLY AND NEVER AUTHORITATIVE. It is derived from note
bodies (rebuildable, disposable) and its edges are heuristic (a ``[[link]]`` is
an association, not a verified claim). Every result is tagged
``authoritative: False`` / ``provenance: "graph-derived (discovery-only)"``. Its
sole job is to nominate candidate note ids to feed back into the AUTHORITATIVE
surfaces (hybrid_search / get / grep); a curated note and the retrieval cascade
WIN on any conflict. Callers must never quote a graph result as fact without
confirming it on the cited note.

Built on demand from the ``notes`` table (id + body) of an open index
connection — no schema change, no migration, no persisted edge table.
"""
from __future__ import annotations

import datetime
import sqlite3

from .link_targets import _build_resolver, resolve_target  # noqa: F401
from .wikilinks import (  # noqa: F401  (facade re-export)
    _WIKILINK as _WIKILINK,
    _WIKILINK_ALIAS as _WIKILINK_ALIAS,
    _WIKILINK_OPEN as _WIKILINK_OPEN,
    iter_wikilinks as iter_wikilinks,
    parse_wikilinks as parse_wikilinks,
)
from dataclasses import dataclass, field
from typing import Any, Iterable


PROVENANCE = "graph-derived (discovery-only)"


@dataclass
class LinkGraph:
    """A directed wikilink graph with a resolver for id/stem/title targets.

    ``out[a]`` are the notes ``a`` links to; ``inn[b]`` are the notes that link
    to ``b``. ``undirected_adj`` merges both directions (discovery treats a link
    as a symmetric association)."""

    out: dict[str, set[str]] = field(default_factory=dict)
    inn: dict[str, set[str]] = field(default_factory=dict)
    nodes: set[str] = field(default_factory=set)
    unresolved: dict[str, list[str]] = field(default_factory=dict)

    def neighbours(self, node: str) -> set[str]:
        return self.out.get(node, set()) | self.inn.get(node, set())

    @property
    def undirected_adj(self) -> dict[str, set[str]]:
        adj: dict[str, set[str]] = {n: set() for n in self.nodes}
        for a, outs in self.out.items():
            for b in outs:
                adj.setdefault(a, set()).add(b)
                adj.setdefault(b, set()).add(a)
        return adj


#: Resolver construction and lookup live in ``link_targets`` — one module
#: owns link-target resolution. Re-exported here because existing callers
#: and tests import ``graph._build_resolver``.
#: BLK-01 — the note-level bulk-link stamp. A wikilink is parsed down to its
#: TARGET (``_WIKILINK`` above discards everything around it), so a per-LINK
#: provenance marker cannot be read back out of the graph. Isolation is
#: therefore per NOTE: a note written by a bulk relinking pass carries this
#: frontmatter key, and every edge it contributes can be dropped as a unit.
#: That makes the with/without-bulk-links counterfactual a real measurement
#: rather than a promise — which matters because bulk edges have MEASURED
#: harm on this vault (4,353 graphify-inferred edges rescued zero floor labels
#: and cost one, through PageRank dilution).
BULK_LINK_KEY = "bulk_link_batch"


def bulk_linked_ids(conn: sqlite3.Connection, vault: Any) -> set[str]:
    """Ids of notes stamped ``bulk_link_batch: <batch>`` in their frontmatter.

    ponytail: the index stores the post-frontmatter body only, so the stamp is
    read back off disk — and only for the ``brain/`` zone (a few hundred small
    files), because a bulk relinking pass writes derived notes there and never
    into immutable ``raw/``. Widen the zone filter, not this function, if that
    ever stops holding."""
    from pathlib import Path

    from .. import frontmatter as fm
    from ..notes import _vault_root_id, read_note_text_safe

    out: set[str] = set()
    vault_id = _vault_root_id(Path(vault))
    for nid, path in conn.execute(
            "SELECT id, path FROM notes WHERE zone = 'brain'").fetchall():
        p = Path(str(path or ""))
        if not p.is_absolute():
            p = Path(vault) / str(path or "")
        text = read_note_text_safe(p, Path(vault), vault_id)
        if text is None:
            continue
        meta, _body = fm.parse_text(text)
        if meta and str(meta.get(BULK_LINK_KEY) or "").strip():
            out.add(str(nid))
    return out


def build_graph(
    conn: sqlite3.Connection, *, extra_edges: Iterable[tuple[str, str]] | None = None,
    exclude_ids: Iterable[str] | None = None,
) -> LinkGraph:
    """Build the wikilink graph on demand from the index's ``notes`` table.

    Discovery-only and derived: nothing is persisted; re-call to rebuild.

    ``extra_edges`` (GRF-01, ADR-0003 Ruling 6, "Optional") folds additional
    undirected adjacency pairs — the graphify build's INFERRED edges — into
    the SAME graph before BFS/PPR run, so ``graph_expand`` can optionally
    treat them as discovery-only traversal input. Never persisted here; the
    caller decides whether to pass any.

    ``exclude_ids`` (BLK-01) omits those notes AND every edge incident on them
    — including ``extra_edges`` — so the result is the graph the vault would
    have had without them. Used with ``bulk_linked_ids`` above."""
    drop = {str(x) for x in (exclude_ids or ())}
    rows = [r for r in conn.execute(
        "SELECT id, title, path, body FROM notes").fetchall() if str(r[0]) not in drop]
    id_rows = [(r[0], r[1] or "", r[2] or "") for r in rows]
    resolver = _build_resolver(id_rows)
    g = LinkGraph()
    for nid, _title, _path in id_rows:
        g.nodes.add(nid)
        g.out.setdefault(nid, set())
        g.inn.setdefault(nid, set())
    for nid, _title, _path, body in ((r[0], r[1], r[2], r[3]) for r in rows):
        for target in parse_wikilinks(body or ""):
            tgt = resolve_target(resolver, target)
            if tgt is None:
                g.unresolved.setdefault(nid, []).append(target)
                continue
            if tgt == nid:
                continue
            g.out[nid].add(tgt)
            g.inn[tgt].add(nid)
    for a, b in extra_edges or ():
        if a in g.nodes and b in g.nodes and a != b:
            g.out[a].add(b)
            g.inn[b].add(a)
    return g


def wikilink_bfs(
    g: LinkGraph, seeds: Iterable[str], *, depth: int = 2
) -> list[dict[str, Any]]:
    """Breadth-first neighbours of the seeds out to ``depth`` hops (undirected).

    Returns [{id, hops}] excluding the seeds themselves, nearest-first."""
    adj = g.undirected_adj
    seed_set = {s for s in seeds if s in g.nodes}
    visited: dict[str, int] = {s: 0 for s in seed_set}
    frontier = set(seed_set)
    for hop in range(1, max(0, depth) + 1):
        nxt: set[str] = set()
        for node in frontier:
            for nb in adj.get(node, set()):
                if nb not in visited:
                    visited[nb] = hop
                    nxt.add(nb)
        frontier = nxt
        if not frontier:
            break
    out = [
        {"id": nid, "hops": hops, "authoritative": False, "provenance": PROVENANCE}
        for nid, hops in visited.items()
        if nid not in seed_set
    ]
    out.sort(key=lambda d: (d["hops"], d["id"]))
    return out


def _partition_ppr_graph(
    nodes: list[str], adj: dict[str, set[str]], alpha: float,
) -> tuple[list[str], list[tuple[str, float, tuple[str, ...]]]]:
    """Split nodes into dangling nodes and pre-scaled adjacency entries."""
    dangling: list[str] = []
    edges: list[tuple[str, float, tuple[str, ...]]] = []
    for n in nodes:
        nbs = adj.get(n)
        if not nbs:
            dangling.append(n)
        else:
            edges.append((n, alpha / len(nbs), tuple(nbs)))
    return dangling, edges


def personalized_pagerank(
    g: LinkGraph,
    seeds: Iterable[str],
    *,
    alpha: float = 0.85,
    iters: int = 40,
    tol: float = 1e-9,
) -> dict[str, float]:
    """Random-walk-with-restart biased to ``seeds`` over the undirected graph.

    ``r = (1-alpha)*p + alpha * sum_j r[j] * (1/deg[j]) for j in adj``, where
    ``p`` restarts uniformly onto the seed set. Returns id -> score (sums ~1)."""
    adj = g.undirected_adj
    nodes = list(g.nodes)
    if not nodes:
        return {}
    seed_set = [s for s in seeds if s in g.nodes]
    if not seed_set:
        return {}
    inv_seeds = 1.0 / len(seed_set)
    restart = {n: 0.0 for n in nodes}
    for s in seed_set:
        restart[s] = inv_seeds
    rank = dict(restart)
    base_nxt = {n: (1.0 - alpha) * restart[n] for n in nodes}
    dangling, edges = _partition_ppr_graph(nodes, adj, alpha)
    for _ in range(max(1, iters)):
        nxt = dict(base_nxt)
        if dangling:
            dangling_share = alpha * sum(rank[j] for j in dangling) * inv_seeds
            for s in seed_set:
                nxt[s] += dangling_share
        for j, weight, nbs in edges:
            spread = rank[j] * weight
            for nb in nbs:
                nxt[nb] += spread
        delta = sum(abs(nxt[n] - rank[n]) for n in nodes)
        rank = nxt
        if delta < tol:
            break
    return rank


#: Scores within ``PPR_TIE_TOL`` (three orders of magnitude finer than the 1e-9
#: convergence tolerance and six orders finer than the 6-decimal output) are
#: treated as numerically equivalent ties so floating-point summation order
#: never flips ranked results or cutoff membership.
PPR_TIE_TOL = 1e-12


def rank_ppr_candidates(
    candidates: Iterable[str],
    ppr_scores: dict[str, float],
    *,
    bfs_hops: dict[str, int] | None = None,
    tie_tol: float = PPR_TIE_TOL,
) -> list[str]:
    """Deterministically rank PPR candidates with explicit near-tie clustering.

    Candidates whose scores fall within ``tie_tol`` of the cluster's leading
    score are ordered by ``(bfs_hops, note_id)`` instead of raw float noise.
    """
    hops = bfs_hops or {}
    ordered = sorted(candidates, key=lambda n: -ppr_scores.get(n, 0.0))
    ranked: list[str] = []
    i = 0
    while i < len(ordered):
        anchor = ppr_scores.get(ordered[i], 0.0)
        j = i + 1
        while (
            j < len(ordered)
            and (anchor - ppr_scores.get(ordered[j], 0.0)) <= tie_tol
        ):
            j += 1
        cluster = ordered[i:j]
        cluster.sort(key=lambda n: (hops.get(n, 99), n))
        ranked.extend(cluster)
        i = j
    return ranked


def graph_expand(
    conn: sqlite3.Connection,
    seeds: Iterable[str],
    *,
    depth: int = 2,
    k: int = 10,
    use_ppr: bool = True,
    extra_edges: Iterable[tuple[str, str]] | None = None,
    max_tier: str | None = None,
    exclude_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """On-demand multi-hop expansion for multi-entity / multi-hop queries.

    Combines wikilink-BFS (reachability + hop distance) with PPR (centrality
    relative to the seeds) and returns DISCOVERY-ONLY candidate note ids to feed
    back into the authoritative surfaces. Never authoritative on its own.

    ``extra_edges`` (GRF-01, optional): graphify's INFERRED edges, folded into
    the SAME derived graph when the caller opts in (``brain graph-expand
    --use-inferred``) — still discovery-only, still gated the same way.

    ``max_tier`` (closed-stacks S02/DESK-02) drops every note above that tier
    BEFORE the graph is built, before seeds are resolved, and before traversal
    — not from the result list afterwards. Filtering the results alone leaves
    an EXISTENCE ORACLE, and it was open: seeding a guessed MNPI id returned
    ``resolved_seeds: ['<that id>']`` while a nonsense id returned
    ``unresolved_seeds: ['<nonsense>']``, so an Internal-capped caller could
    confirm any note it may not read by guessing its id (measured 2026-08-28).
    Dropping pre-resolution makes an above-ceiling seed indistinguishable from
    one that does not exist, and reusing ``build_graph``'s ``exclude_ids`` —
    which omits the node AND every edge incident on it — also stops a hidden
    note bridging two visible ones and moving the PPR ordering.

    ``exclude_ids`` names more notes to drop in the same way: a tier conflict
    withholds them, but the index still holds their old tier.

    ``None`` (the default) preserves the historical behaviour the CLI relies
    on: it gates AFTER the fact and reports a truthful ``withheld`` count."""
    hidden = set(exclude_ids)
    all_rows = conn.execute(
        "SELECT id, title, path, classification FROM notes").fetchall()
    if max_tier is not None:
        from ..classification import ClassificationFilter

        allows = ClassificationFilter(max_tier=max_tier).allows
        hidden |= {str(r[0]) for r in all_rows if not allows(r[3])}
    g = build_graph(conn, extra_edges=extra_edges, exclude_ids=hidden)
    seed_list = list(dict.fromkeys(seeds))
    resolver = _build_resolver(
        [(r[0], r[1] or "", r[2] or "")
         for r in all_rows if str(r[0]) not in hidden]
    )
    resolved_seeds = [resolve_target(resolver, s) or s for s in seed_list]
    known_seeds = [s for s in resolved_seeds if s in g.nodes]

    bfs = wikilink_bfs(g, known_seeds, depth=depth)
    bfs_hops = {d["id"]: d["hops"] for d in bfs}

    ppr_scores: dict[str, float] = (
        personalized_pagerank(g, known_seeds) if use_ppr else {}
    )

    candidates = set(bfs_hops)
    if use_ppr:
        candidates |= {n for n, s in ppr_scores.items() if s > 0.0}
    candidates -= set(known_seeds)

    ranked = rank_ppr_candidates(candidates, ppr_scores, bfs_hops=bfs_hops)[:k]

    # Title + classification lookup (classification lets the CLI egress gate
    # filter graph candidates so the discovery surface cannot leak the existence
    # of a withheld note).
    meta = {
        r[0]: (r[1], r[3], r[2]) for r in all_rows
    }
    results = [
        {
            "id": nid,
            "title": meta.get(nid, (nid, ""))[0],
            "classification": meta.get(nid, (nid, ""))[1],
            # the tier-conflict rule tells brain/ from raw/ by the path
            "path": meta.get(nid, (nid, "", ""))[2],
            "hops": bfs_hops.get(nid),
            "ppr": round(ppr_scores.get(nid, 0.0), 6),
            "authoritative": False,
            "provenance": PROVENANCE,
        }
        for nid in ranked
    ]
    return {
        "seeds": seed_list,
        "resolved_seeds": known_seeds,
        "unresolved_seeds": [s for s in resolved_seeds if s not in g.nodes],
        "depth": depth,
        "method": ("wikilink-bfs+ppr" if use_ppr else "wikilink-bfs")
                  + ("+inferred" if extra_edges else ""),
        "authoritative": False,
        "provenance": PROVENANCE,
        "note": "discovery-only candidate ids; confirm on the cited note via "
                "`brain get <id>` before asserting — never authoritative.",
        "results": results,
    }


# --------------------------------------------------------------------------
# Curation folds (AUT-02, ADR-0003 Ruling 5 Sunday branch): stale wikilink
# targets + a staleness revisit sample. Both reuse this same derived graph —
# DISCOVERY-ONLY, never authoritative, exactly like graph_expand above.
# --------------------------------------------------------------------------
def stale_wikilink_targets(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Outbound wikilinks whose target has vanished (no note resolves to it
    any more) or has moved to ``archive/`` while still linked from an active
    note. UNFILTERED (note-shaped, by id) — caller egress-gates ``from`` and
    ``target`` before surfacing, same discipline as ``near_dup``."""
    rows = conn.execute(
        "SELECT id, title, path, classification, body FROM notes"
    ).fetchall()
    resolver = _build_resolver([(r[0], r[1] or "", r[2] or "") for r in rows])
    meta = {
        r[0]: {"id": r[0], "title": r[1], "path": r[2], "classification": r[3]}
        for r in rows
    }
    out: list[dict[str, Any]] = []
    for nid, _title, _path, _cls, body in rows:
        for target in parse_wikilinks(body or ""):
            resolved = resolve_target(resolver, target)
            if resolved is None:
                out.append({
                    "from": meta[nid], "target": None, "target_text": target,
                    "reason": "vanished",
                })
                continue
            if resolved == nid:
                continue
            tpath = (meta[resolved]["path"] or "").replace("\\", "/")
            if tpath.startswith("archive/") or "/archive/" in tpath:
                out.append({
                    "from": meta[nid], "target": meta[resolved], "target_text": target,
                    "reason": "archived",
                })
    return out


def revisit_sample(
    conn: sqlite3.Connection, today: datetime.date, *, k: int = 10
) -> list[dict[str, Any]]:
    """Notes overdue for a re-read, ranked by ``age_days * (centrality + 1)``.

    Centrality is the existing wikilink-BFS+PPR module's Personalized
    PageRank run with EVERY note as its own seed (uniform restart across the
    whole corpus) — i.e. standard whole-corpus PageRank, reusing
    ``personalized_pagerank`` rather than a new ranking module (this
    supersedes the curation skill's previously-documented "global centrality
    is gap G3, age-only fallback" framing). The ``+1`` smoothing means an
    isolated/orphan note (centrality 0) still ranks by age alone rather than
    scoring zero and never surfacing.

    Upgrade path (s10, grf-01): once ``graphify`` builds INFERRED
    (embedding-neighbour) edges, feed the merged explicit+INFERRED graph into
    this same function for a richer centrality signal — the ranking formula
    itself does not need to change.

    UNFILTERED (note-shaped, by id) — caller egress-gates before surfacing.
    """
    g = build_graph(conn)
    centrality = personalized_pagerank(g, list(g.nodes)) if g.nodes else {}
    rows = conn.execute(
        "SELECT id, title, path, classification, updated FROM notes"
    ).fetchall()
    scored: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    for nid, title, path, classification, updated in rows:
        try:
            age_days = max(
                (today - datetime.date.fromisoformat(str(updated)[:10])).days, 0
            )
            unparseable = False
        except (TypeError, ValueError):
            # An unreadable stamp means we do NOT know when this was last
            # touched -- which is a reason to re-read it, not a reason to
            # treat it as fresh. Until 2026-08-30 the except body was a bare
            # `pass`, leaving age_days at 0, so score was 0 * (c+1) = 0: the
            # LOWEST possible. A note with a broken date could never surface
            # in the top k however old or central it was, and the notes with
            # the worst metadata are exactly the ones curation most needs to
            # see. Measured on the reference vault: three raw sources
            # carrying `captured: unknown` were permanently invisible here.
            # Rank them as maximally overdue instead (below), never as new.
            age_days = 0
            unparseable = True
        cscore = centrality.get(nid, 0.0)
        row = {
            "id": nid, "title": title, "path": path, "classification": classification,
            "updated": updated, "age_days": age_days,
            "centrality": round(cscore, 6), "score": round(age_days * (cscore + 1.0), 3),
        }
        if unparseable:
            row["updated_unparseable"] = True
            unknown.append(row)
        else:
            scored.append(row)
    if unknown:
        # Borrow the oldest REAL age in the corpus rather than invent a
        # constant: an unknown stamp ranks with the most overdue notes, and
        # centrality still separates them from each other.
        oldest = max((d["age_days"] for d in scored), default=0)
        # ...but never zero. `oldest` is 0 whenever no note is older than today
        # -- including the case where NOTHING parses at all. At weight 0 every
        # borrowed score collapses to 0.0 and the sort falls through to the id
        # tiebreak, so the notes land in alphabetical order and the sentence
        # above ("centrality still separates them") is not delivered.
        #
        # The floor is 1.0, and it is NOT neutral: when every real note is also
        # age 0, an undated note scores `centrality + 1` and therefore outranks
        # a dated note scoring 0.0. That is the intended reading -- a note whose
        # date cannot be read is a note nobody can say is fresh -- but it is a
        # behaviour, not a no-op, so it is stated here and pinned by
        # tests/test_revisit_unparseable_date.py.
        #
        # `age_days` stays 0 on that path, because 0 is what was measured; the
        # renderers print age and score side by side, so a fabricated age would
        # read as a fact. The pair is deliberately allowed to look inconsistent.
        weight = oldest if oldest > 0 else 1.0
        for row in unknown:
            row["age_days"] = oldest
            row["score"] = round(weight * (row["centrality"] + 1.0), 3)
        scored.extend(unknown)
    scored.sort(key=lambda d: (-d["score"], d["id"]))
    return scored[:k]

# GRH-01 hygiene fold lives in graph_hygiene.py since the 2026-08-16 size
# ratchet; re-exported here so `brain.graph.graph_hygiene_metrics` (the name
# every caller and test uses) keeps working.
from .hygiene import (  # noqa: E402,F401  (facade re-export)
    _GENERATED_MAP_BASENAMES as _GENERATED_MAP_BASENAMES,
    _connected_components as _connected_components,
    graph_hygiene_metrics as graph_hygiene_metrics,
)
