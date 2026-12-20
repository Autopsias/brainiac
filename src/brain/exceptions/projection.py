"""Host-side tier-filtered projection of individual exception queue entries (EVENTS-01).

Filters individual open questions and operational findings by the caller's
permitted classification tier BEFORE counting, hashing state, or assigning
event identifiers. An above-ceiling entry never alters the visible count,
state digest, sequence number, cursor, or notification stream of a lower-tier
caller.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime
import hashlib
from typing import Any

from .. import classification as _classification
from . import page as _page

_OPERATIONAL_DEFAULT_TIER = "Internal"


@dataclass(frozen=True)
class ReviewQueueProjection:
    """Caller-permitted opaque projection of one vault's review queue."""

    visible_count: int
    state_digest: str
    max_tier: str


def _question_tier(question: dict[str, Any]) -> str:
    """Resolve one open question's classification tier (fail-closed to MNPI)."""
    batch = question.get("batch")
    if isinstance(batch, dict):
        raw_rank = batch.get("tier_rank")
        if (
            isinstance(raw_rank, int)
            and not isinstance(raw_rank, bool)
            and 0 <= raw_rank < len(_classification.TIERS)
        ):
            return _classification.TIERS[raw_rank]
        tiers = [
            t for t in (batch.get("high_tier"), batch.get("low_tier"))
            if t is not None
        ]
        if tiers:
            return _classification.TIERS[max(_classification.rank(t) for t in tiers)]
        return "MNPI"
    explicit = question.get("classification")
    if explicit is not None and str(explicit).strip():
        return _classification.normalize(str(explicit))
    return _OPERATIONAL_DEFAULT_TIER


def _finding_tier(finding_key: str) -> str:
    """Resolve one mount-feed finding's tier."""
    _ = finding_key
    return _OPERATIONAL_DEFAULT_TIER


def _visible_finding_keys(findings: Any, caller_rank: int) -> set[str]:
    """Return finding keys admitted at or below ``caller_rank``."""
    out: set[str] = set()
    if not isinstance(findings, dict):
        return out
    for bucket in ("needs_step", "dead_automation", "untriaged", "other"):
        for item in findings.get(bucket) or ():
            if isinstance(item, (tuple, list)) and item:
                fkey = str(item[0] or "").strip()
                if fkey and _classification.rank(_finding_tier(fkey)) <= caller_rank:
                    out.add(f"f:{fkey}")
    for status_flag, status_key in (
        ("unverified", "exceptions-feed-unverified"),
        ("missing", "exceptions-feed-missing"),
        ("stale", "exceptions-feed-stale"),
    ):
        if findings.get(status_flag):
            if _classification.rank(_finding_tier(status_key)) <= caller_rank:
                out.add(f"f:{status_key}")
            break
    return out


def project_visible_queue(
    core: Any,
    *,
    max_tier: str,
    today: datetime.date | None = None,
) -> ReviewQueueProjection:
    """Project one vault's exception queue through ``max_tier`` before counting.

    Returns only ``visible_count`` and an internal ``state_digest`` computed
    strictly over visible keys. Hidden entries are dropped before counting or
    hashing so they cannot alter any observable output for this caller.
    """
    effective_tier = _classification.normalize(max_tier)
    caller_rank = _classification.rank(effective_tier)
    data = _page.collect_exceptions_data(core, today or datetime.date.today())

    visible_keys: set[str] = set()
    for question in data.get("questions") or ():
        if not isinstance(question, dict):
            continue
        key = str(question.get("key") or "").strip()
        if key and _classification.rank(_question_tier(question)) <= caller_rank:
            visible_keys.add(f"q:{key}")

    visible_keys |= _visible_finding_keys(data.get("findings"), caller_rank)
    ordered = sorted(visible_keys)
    digest = hashlib.sha256("\n".join(ordered).encode("utf-8")).hexdigest()
    return ReviewQueueProjection(
        visible_count=len(ordered),
        state_digest=digest,
        max_tier=effective_tier,
    )
