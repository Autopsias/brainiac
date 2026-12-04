"""ES-01 escalation rules, below both of their readers (ADR-0016 prep, s12).

``maintenance_escalation`` judges every maintain branch with these rules, and
``remediation_state.branch_liveness`` judges remediation branches with the SAME
rules. ``remediation_state`` used to import ``maintenance_escalation`` for them;
once both become packages that import closes a cycle
(``brain.remediation`` -> ``brain.maintenance`` -> ... -> ``brain.remediation``).
So the thresholds, the maintenance cadence map and the rule itself live here,
pure and importing nothing from ``brain``. The caller passes the cadence in;
``maintenance_escalation`` re-exports every name, as the same objects.
"""
from __future__ import annotations

import datetime
from typing import Any, Mapping

from .maintain_state_read import parse_count, parse_day

FAILURE_ESCALATE_THRESHOLD = 3   # consecutive_failures >= this -> loud (banner+doctor+notify)
SKIP_ESCALATE_THRESHOLD = 6      # consecutive_skips >= this -> loud (leaked-lock regression guard)
WRITER_BUSY_GRACE_HOURS = 12     # writer_busy_since older than this -> loud even if skip count is low
_STALE_CADENCE_MULTIPLIER = 2    # last_run older than this many cadences -> liveness failure
_CADENCE_DAYS = {
    "daily": 1, "health": 7, "integrity": 7, "graph_hygiene": 7, "digest": 7,
    "golden": 7, "graphify": 30,
    # WAT-01: not in `_ALL_BRANCHES` — it runs inside the daily block rather
    # than as its own date-gated branch — but it DOES write a state row, so
    # naming its cadence here gives it ES-01 liveness escalation for free
    # (last_run older than 2 cadences -> loud). That is the SECOND liveness
    # gate; `invariants.liveness_finding` is the explicit, env-tunable one.
    "corpus_invariants": 1,
}


def cadence_days(branch: str, registry: Mapping[str, int]) -> int:
    """How often ``branch`` is expected to run, in days: this module's map first,
    then the remediation registry's ``registry`` (``remediation.BRANCH_CADENCE_DAYS``,
    or ``{}`` when the registry cannot load), then daily."""
    if branch in _CADENCE_DAYS:
        return _CADENCE_DAYS[branch]
    return registry.get(branch, 1)


def branch_escalation(
    branch: str, entry: dict[str, Any], today: datetime.date, cadence_days: int,
) -> dict[str, Any]:
    """Whether ``branch`` (one ``maintain-state.json`` entry) should escalate
    LOUDLY today, and why. Pure, never raises on malformed data (an
    unparseable date degrades to "can't tell", a bad counter reads as 0).

    ``cadence_days`` is how often ``branch`` is expected to run: the caller looks
    it up (``cadence_days()`` below), so this module imports nothing from ``brain``.

    Returns ``{"escalate": bool, "reasons": [str, ...]}``.
    """
    reasons: list[str] = []

    consecutive_failures = parse_count(entry.get("consecutive_failures")) or 0
    if consecutive_failures >= FAILURE_ESCALATE_THRESHOLD:
        reasons.append(f"{consecutive_failures} consecutive failures")

    consecutive_skips = parse_count(entry.get("consecutive_skips")) or 0
    since = parse_day(entry.get("writer_busy_since"))
    skip_escalate = consecutive_skips >= SKIP_ESCALATE_THRESHOLD or (
        since is not None and (today - since).days * 24 >= WRITER_BUSY_GRACE_HOURS)
    if skip_escalate:
        reasons.append(f"writer-lock held/skipped {consecutive_skips} consecutive run(s)")

    last_run = parse_day(entry.get("last_run"))
    if last_run is not None:
        age_days = (today - last_run).days
        cadence = cadence_days
        if age_days > cadence * _STALE_CADENCE_MULTIPLIER:
            reasons.append(f"last_run {age_days}d ago (expected every ~{cadence}d)")

    return {"escalate": bool(reasons), "reasons": reasons}
