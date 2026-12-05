"""ENF-03 content-decided cross-tier duplicate detection primitives."""
from __future__ import annotations

import re
from typing import Any

from .coverage import link_coverage_exclusion as link_coverage_exclusion
from .shared import SAMPLE_CAP

_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}-(?=.)")

def cross_tier_twins(conn: Any, *, cap: int = SAMPLE_CAP) -> dict[str, Any]:
    """``<ingest-date>-<slug>`` / ``<slug>`` id pairs at DIFFERENT
    classifications (metric 2). Reports the whole twin population alongside
    the cross-tier subset — a twin count alone says nothing about exposure."""
    rows = conn.execute("SELECT id, classification FROM notes").fetchall()
    cls = {str(r[0]): str(r[1] or "") for r in rows}
    pairs = 0
    cross: list[tuple[str, str]] = []
    for nid in sorted(cls):
        if not _DATE_PREFIX.match(nid):
            continue
        stem = _DATE_PREFIX.sub("", nid, count=1)
        if stem not in cls:
            continue
        pairs += 1
        if cls[nid] != cls[stem]:
            cross.append((nid, stem))
    return {
        "value": len(cross),
        "pairs": pairs,
        "sample": [f"{a} ({cls[a] or 'unlabelled'}) / {b} ({cls[b] or 'unlabelled'})"
                    for a, b in cross[:cap]],
        # EXC-01: the cross-tier pairs themselves, in the shape the
        # content detector returns them, so one owner question can be staged
        # per pair. `pairs` above is the whole TWIN population (a count) and
        # was already taken; this is the CROSS-tier subset.
        "cross_pairs": [{"a": a, "a_tier": cls[a], "b": b, "b_tier": cls[b]}
                        for a, b in cross],
    }


# ENF-03 primitives live in brain.ingest.crosstier (the ingest guard runs on
# them); re-exported so this detector and its callers share one definition.
from ..ingest.crosstier import (  # noqa: E402,F401  (re-export)
    CROSS_TIER_CANDIDATE as CROSS_TIER_CANDIDATE,
    CROSS_TIER_MIN_TOKENS as CROSS_TIER_MIN_TOKENS,
    CROSS_TIER_SAME_DOC as CROSS_TIER_SAME_DOC,
    CROSS_TIER_SCREEN as CROSS_TIER_SCREEN,
    CROSS_TIER_SHINGLE as CROSS_TIER_SHINGLE,
    CROSS_TIER_SKETCH as CROSS_TIER_SKETCH,
    CROSS_TIER_SKIP_REASONS as CROSS_TIER_SKIP_REASONS,
    _CT_FRONTMATTER as _CT_FRONTMATTER,
    _CT_WORD as _CT_WORD,
    _ct_shingles as _ct_shingles,
    _ct_sketch as _ct_sketch,
    _ct_tokens as _ct_tokens,
    _jaccard as _jaccard,
    screen_gate as screen_gate,
)


def _ct_exclusion(path: str, zone: str, ilv: Any) -> str | None:
    return link_coverage_exclusion(path=path, zone=zone, is_latest_version=ilv)


def cross_tier_candidates_entry(dup: dict[str, Any]) -> dict[str, Any]:
    """Metric 6 — the UNDECIDED half of metric 5, ratcheted on its own so a
    growing pile of pairs the detector cannot decide alerts exactly like a
    growing pile it can. ``cross_tier_twins`` had no undecided bucket at all,
    which is why its "0 unclassified" was structurally incapable of being
    anything else (s12 acceptance review, criterion 3)."""
    if dup.get("error"):
        return {"value": None, "error": dup["error"]}
    return {
        "value": dup.get("candidates"),
        "answered": dup.get("answered_candidates", 0),
        "population": dup.get("population"),
        "comparable": dup.get("comparable"),
        "coverage": dup.get("coverage"),
        "sample": dup.get("candidate_sample") or [],
        # EXC-01: the undecided half's own pair population (see the sibling
        # note in `invariants_metrics._cross_tier_duplicates_impl`).
        "pairs": dup.get("candidate_pairs") or [],
    }


# ---------------------------------------------------------------------------
# ENF-04 — the ingest-time cross-tier guard's own numbers (metric 7).
#
# The guard (`brain.ingest.tierguard`) stamps EVERY note the ingest pipeline
# writes with `classification_guard: clear|raised|subfloor|unavailable`, so its
# outcome is recorded in the note's own signed frontmatter rather than in a
# side ledger that can be lost or forged. This reads them back.
#
# ONE of the four statuses ratchets, and the choice is deliberate. `raised` and
# `subfloor` are MONOTONE over an append-only zone (`raw/` is immutable), so a
# min-ever floor would alert on every single firing of a working guard — a
# false-alarm generator, not a watchdog. `unavailable` is different: it means
# the guard was supposed to run and COULDN'T (no index, a read error, or
# `$BRAIN_INGEST_TIER_GUARD_DISABLED`). It should be 0 and stay 0, so the
# ratchet is exactly right there and fires precisely when the guard dies.
#
# The invariant the guard SERVES — one document, one classification — already
# ratchets, as `cross_tier_duplicates`/`cross_tier_candidates`. Holding those
# at their floor is the guard's job; this metric only proves the guard is alive
# and shows what it did (AGENTS.md §4 rule 6).
# ---------------------------------------------------------------------------
