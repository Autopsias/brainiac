"""Metric 3 of the corpus invariants: supersession families auto-linked on a
body below the ENF-01 floor. ``brain.invariants`` re-exports
``subfloor_families``; it lives here because the extract-retry branch reads
its ``members`` and remediation is below invariants."""
from __future__ import annotations

from typing import Any

from .._support.family_floor import _floor_bytes, _supersession_families, body_sha256


def subfloor_families(conn: Any, *, cap: int = 10) -> dict[str, Any]:
    """Supersession families auto-linked on a body BELOW the
    ``$BRAIN_FAMILY_MIN_BODY`` floor (metric 3).

    A family here is a connected component over the indexed supersession
    links whose members all share ONE normalized body hash — the DDP-01
    auto-dedup shape. It counts as sub-floor when any member's body is
    shorter than the floor, which is how a 122-byte ``[no text detected]``
    OCR stub silently retires a different document."""
    from ..index import _family_min_body

    floor = _family_min_body()
    rows = conn.execute(
        "SELECT id, body, superseded_by, previous_version FROM notes").fetchall()
    # UTF-8 BYTES — the unit the floor is declared in and the unit the `B`
    # label below claims. `len(str)` counts Unicode scalars, and chars <= bytes,
    # so this metric flagged a strict SUPERSET of what the writer refuses: a
    # 1,100-byte / 900-character Portuguese family was legitimately merged by
    # `auto_dedup_tier1` and simultaneously counted here as a violation. On an
    # absolute-threshold invariant (any value > 0 is a regression) that is a
    # permanent, unclearable false alarm on a multilingual corpus. Same helper
    # as the writer and the ranker (ENF-01, adversarial review round 2).
    #
    # NORMALIZED bytes (round 3), the same string ``body_sha256`` above hashes
    # and the same one ``auto_dedup_tier1`` now measures. Measuring raw bytes
    # here let a whitespace-padded 18-byte stub read as 1,118 bytes, so the
    # metric agreed with the writer that a sub-floor family was fine.
    info = {str(r[0]): (body_sha256(r[1] or ""), _floor_bytes(r[1] or "")) for r in rows}

    families = _supersession_families(rows, info)

    hits: list[str] = []
    subfloor_members: list[str] = []
    for root, members in sorted(families.items()):
        hashes = {info[m][0] for m in members}
        if len(hashes) != 1:
            continue  # a real revision family, not a byte-identical auto-link
        if min(info[m][1] for m in members) >= floor:
            continue
        hits.append(f"{min(info[m][1] for m in members)}B: " + ", ".join(sorted(members)))
        subfloor_members.extend(members)
    return {
        "value": len(hits),
        "families": len(families),
        "floor": floor,
        "sample": hits[:cap],
        # The FULL population behind `value`, unformatted — the same shape
        # `ingest_guard()["unguarded"]` already gives FIX-02's `reguard`
        # branch, so FIX-03's `extract_retry` reads its own targets straight
        # off the metric instead of re-deriving them from the human-readable
        # `sample` strings (which are capped and unparseable by design).
        # Bounded by UNBOUNDED_METRIC_FIELDS at the PERSISTENCE boundary only
        # (below), never at this in-process return.
        "members": sorted(set(subfloor_members)),
    }
