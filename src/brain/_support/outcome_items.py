"""The ``action_required`` item shape, below every module that builds one.

``supersede_declared`` (a permanent root module) builds one, and
``maintenance_outcomes`` moves into the ``brain.maintenance`` package
(ADR-0016); importing it from there would pull the maintenance graph in and
start a cycle. Pure, no imports. ``maintenance_outcomes.action_required_item``
and ``maintenance.action_required_item`` re-export this same function.
"""
from __future__ import annotations

from typing import Any


def action_required_item(
    finding: str, why: str, proposed: str, inspect: str
) -> dict[str, Any]:
    return {"finding": finding, "why": why, "proposed_action": proposed, "inspect": inspect}
