"""Parked engine switches we keep on purpose, each with an owner and a review date.

Lives in the package, never on the vault mount: the Cowork VM can write the mount.
``alerts.lever_alerts`` reminds the owner once a review date passes.
"""
from __future__ import annotations

from typing import NamedTuple


class Lever(NamedTuple):
    name: str
    kind: str  # "setting" | "function"
    owner: str
    reason: str
    review_date: str  # ISO date


_DEFAULT_REVIEW = "2027-02-14"

LEVERS: tuple[Lever, ...] = (
    Lever("BRAIN_DAILY_NOTE", "setting", "owner",
          "opt-in signed daily note in the publish fold, off by default", _DEFAULT_REVIEW),
    Lever("BRAIN_MULTI_GUARD", "setting", "owner",
          "opt-in correlated-vote guard in retrieval, off by default", _DEFAULT_REVIEW),
)
