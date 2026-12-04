"""Definitions shared by ``healthreport`` (render) and
``healthreport_sections`` (collection): verdict words, invariant labels and
the trend depth. It imports nothing from the engine, so it can never join an
import cycle.
"""
from __future__ import annotations

VERDICT_HEALTHY = "HEALTHY"
VERDICT_DEGRADED = "DEGRADED"
VERDICT_BROKEN = "BROKEN"

# Trend table depth (spec: "last ~14 rows").
TREND_ROWS = 14

_INVARIANT_LABELS = {
    "unlinked_sources": "unlinked raw sources",
    "cross_tier_twins": "cross-tier name-twins",
    "cross_tier_duplicates": "cross-tier duplicates (content)",
    "cross_tier_candidates": "cross-tier candidates (undecided)",
    "unguarded_ingests": "ingests admitted unguarded",
    "subfloor_families": "sub-floor supersession families",
    "unreachable_gold": "unreachable gold documents",
    "unsigned_notes": "notes with no audit-chain entry",
    "unshelved_deliverables": "deliverables missing from the shelf",
    "stale_shelf_entries": "shelf entries whose note is gone",
    "unanchored_deliverable_payloads": "dropped payloads with no anchor note",
    "supersede_declared_failed": "owner-declared supersessions not applied",
}
