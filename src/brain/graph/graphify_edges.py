"""Inferred graph-edge scoring."""
from __future__ import annotations

import datetime
from typing import Any, Callable, Iterator

from . import LinkGraph

_BLOCK_ROWS = 512


def _nearest_notes(
    ids: list[str],
    vectors: dict[str, list[float]],
    *,
    cosine: Callable[[list[float], list[float]], float],
    topk: int,
) -> Iterator[tuple[str, list[tuple[str, float]]]]:
    """Yield each note with its ``topk`` nearest notes, nearest first.

    In memory, in blocks: one store query per note took hours on an 8,000-note
    vault (measured 2026-12-01: 0.8 s a query).
    """
    import numpy as np  # local: keeps numpy off the CLI start-up path

    matrix = np.array([vectors[note_id] for note_id in ids], dtype="float32")
    matrix /= np.maximum(np.linalg.norm(matrix, axis=1, keepdims=True), 1e-12)
    k = min(topk, len(ids) - 1)
    for start in range(0, len(ids), _BLOCK_ROWS):
        block = matrix[start:start + _BLOCK_ROWS] @ matrix.T
        for offset, row in enumerate(block):
            note_id = ids[start + offset]
            row[start + offset] = -np.inf
            ranked = [
                (ids[j], cosine(vectors[note_id], vectors[ids[j]]))
                for j in np.argpartition(-row, k - 1)[:k]
            ]
            yield note_id, sorted(ranked, key=lambda item: -item[1])


def _record_edge_candidate(
    seen_pairs: dict[tuple[str, str], dict[str, Any]],
    adj: dict[str, set[str]],
    note_id: str,
    neighbour: str,
    similarity: float,
    updated_by_id: dict[str, Any],
    *,
    today: datetime.date,
    score_floor: float,
    bridge_boost: Callable[[dict[str, set[str]], str, str], tuple[float, int]],
    recency_boost: Callable[[datetime.date, Any, Any], float],
) -> None:
    """Score and retain one candidate edge when it clears the gates."""
    if similarity < score_floor:
        return
    if neighbour in adj.get(note_id, set()):
        return
    pair = (
        (note_id, neighbour)
        if note_id < neighbour
        else (neighbour, note_id)
    )
    if pair in seen_pairs and seen_pairs[pair]["cosine"] >= similarity:
        return
    bridge, shared = bridge_boost(adj, note_id, neighbour)
    recency = recency_boost(
        today,
        updated_by_id.get(note_id),
        updated_by_id.get(neighbour),
    )
    score = similarity * (1.0 + bridge + recency)
    reason = f"embedding cosine {similarity:.3f}"
    if shared:
        reason += f"; {shared} shared wikilink neighbour(s)"
    if recency > 0:
        reason += "; both recently updated"
    seen_pairs[pair] = {
        "kind": "INFERRED",
        "from": pair[0],
        "to": pair[1],
        "cosine": round(similarity, 6),
        "score": round(score, 6),
        "reason": reason,
    }


def _collect_edge_candidates(
    link_graph: LinkGraph,
    ids: list[str],
    vectors: dict[str, list[float]],
    updated_by_id: dict[str, Any],
    *,
    today: datetime.date,
    topk: int,
    score_floor: float,
    cosine: Callable[[list[float], list[float]], float],
    bridge_boost: Callable[[dict[str, set[str]], str, str], tuple[float, int]],
    recency_boost: Callable[[datetime.date, Any, Any], float],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Collect scored inferred-edge candidates before degree capping."""
    adj = link_graph.undirected_adj  # the property rebuilds the whole graph: read once
    seen_pairs: dict[tuple[str, str], dict[str, Any]] = {}
    for note_id, ranked in _nearest_notes(ids, vectors, cosine=cosine, topk=topk):
        for neighbour, similarity in ranked:
            _record_edge_candidate(
                seen_pairs,
                adj,
                note_id,
                neighbour,
                similarity,
                updated_by_id,
                today=today,
                score_floor=score_floor,
                bridge_boost=bridge_boost,
                recency_boost=recency_boost,
            )
    return seen_pairs


def _select_capped_edges(
    seen_pairs: dict[tuple[str, str], dict[str, Any]],
    *,
    topk: int,
    global_cap_multiplier: float,
    explicit_edge_count: int,
) -> list[dict[str, Any]]:
    """Apply global and per-note caps to scored candidates."""
    global_cap = int(global_cap_multiplier * explicit_edge_count)
    ordered = sorted(seen_pairs.values(), key=lambda edge: -edge["score"])
    degree: dict[str, int] = {}
    selected: list[dict[str, Any]] = []
    for edge in ordered:
        if len(selected) >= global_cap:
            break
        first, second = edge["from"], edge["to"]
        if degree.get(first, 0) >= topk or degree.get(second, 0) >= topk:
            continue
        degree[first] = degree.get(first, 0) + 1
        degree[second] = degree.get(second, 0) + 1
        selected.append(edge)
    return selected


def build_inferred_edges(
    conn: Any,
    backend: Any,
    link_graph: LinkGraph,
    *,
    today: datetime.date,
    topk: int,
    score_floor: float,
    global_cap_multiplier: float,
    explicit_edge_count: int,
    note_vectors: Callable[[Any, Any], dict[str, list[float]]],
    cosine: Callable[[list[float], list[float]], float],
    bridge_boost: Callable[[dict[str, set[str]], str, str], tuple[float, int]],
    recency_boost: Callable[[datetime.date, Any, Any], float],
) -> list[dict[str, Any]]:
    """Build capped inferred edges from persisted vectors."""
    vectors = note_vectors(conn, backend)
    ids = sorted(vectors)
    if len(ids) < 2:
        return []

    updated_by_id = dict(conn.execute("SELECT id, updated FROM notes").fetchall())

    seen_pairs = _collect_edge_candidates(
        link_graph,
        ids,
        vectors,
        updated_by_id,
        today=today,
        topk=topk,
        score_floor=score_floor,
        cosine=cosine,
        bridge_boost=bridge_boost,
        recency_boost=recency_boost,
    )
    return _select_capped_edges(
        seen_pairs,
        topk=topk,
        global_cap_multiplier=global_cap_multiplier,
        explicit_edge_count=explicit_edge_count,
    )
