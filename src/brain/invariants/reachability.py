"""Read-only reachability artifact metric for the corpus watchdog."""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
from typing import Any

from .._support.regular_file import read_regular_text

REACHABILITY_GLOB_ENV = "BRAIN_INVARIANTS_REACHABILITY_GLOB"


def _bucket(rec: dict[str, Any], reached: dict[str, Any]) -> str:
    """The exclusive bucket (first match wins) for one unreachable gold doc."""
    if rec.get("present_in_index") is False:
        return "absent_from_index"
    if str(rec.get("stratum") or "") == "multi_hop":
        return "requires_multi_hop"
    if reached.get("optin_any_leg"):
        return "variant_recoverable"
    return "ranking_gap"


def unreachable_gold(vault: Path) -> dict[str, Any]:
    """Count gold documents no ranking leg reaches.

    The fold reads the newest reachability artifact and never re-runs the
    expensive embedded sweep. A missing or malformed artifact is unavailable,
    not a regression.
    """
    patterns = os.environ.get(REACHABILITY_GLOB_ENV, "").strip()
    globs = ([p for p in patterns.split(":") if p]
             if patterns else [str(vault / ".brain" / "eval" / "s06-reachability*.json")])
    import glob as _glob

    candidates: list[Path] = []
    for pattern in globs:
        candidates.extend(Path(p) for p in _glob.glob(pattern))
    if not candidates:
        return {"value": None, "available": False, "artifact": None,
                "generated": None, "age_days": None, "labels": None}
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    try:
        data = json.loads(read_regular_text(newest))
        labels = data.get("labels") or []
        unreachable = 0
        # F1 (2026-08-18): one flat number conflated three populations, so
        # the headline stays but every count is bucketed — same doctrine as
        # unlinked_sources ("0 unlinked" must never quietly mean "0 except
        # the ones we skip", inverted: "54 unreachable" must not quietly
        # include the ones no ranking change can fix). Buckets are exclusive,
        # first match wins, and they always sum to `value`.
        buckets = {"absent_from_index": 0, "requires_multi_hop": 0,
                   "variant_recoverable": 0, "ranking_gap": 0}
        # EXC-01: WHICH documents, not just how many. A question that says
        # "19 gold documents are unreachable" is not decidable — the owner
        # cannot choose "reinstate from the _resolved batch" without knowing
        # what to reinstate. The ids are also what makes the question's
        # subject STABLE: a different document going missing at the same count
        # is a different question, and must be asked rather than skipped as
        # already-decided.
        docs: list[str] = []
        for rec in labels:
            if not isinstance(rec, dict):
                continue
            reached = rec.get("reached") or {}
            if reached.get("default_any_leg"):
                continue
            unreachable += 1
            doc = str(rec.get("doc") or "").strip()
            if doc:
                docs.append(doc)
            buckets[_bucket(rec, reached)] += 1
    except (OSError, ValueError, AttributeError) as exc:
        return {"value": None, "available": False, "artifact": str(newest),
                "generated": None, "age_days": None, "labels": None,
                "error": f"{type(exc).__name__}: {exc}"}
    generated = str(data.get("generated") or "")
    age_days = None
    try:
        age_days = (datetime.date.today()
                    - datetime.date.fromisoformat(generated[:10])).days
    except ValueError:
        pass
    return {
        "value": unreachable, "available": True, "artifact": str(newest),
        "generated": generated or None, "age_days": age_days,
        "labels": len(labels), "buckets": buckets,
        "unreachable_docs": sorted(set(docs)),
    }
