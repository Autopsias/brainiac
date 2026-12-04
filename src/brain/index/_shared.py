"""Shared index names the services import from one place (explicit, no ``import *``).

Only the names whose home modules sit in the engine-wide import cycle
(``_models`` and ``security.injection_fold``) come through here. Importing
them straight from each service would add new edges to that cycle, which
``tools/check_architecture_invariants.py`` refuses; this hub keeps the edges
the baseline already records until that cycle is cut at its source.
"""
from __future__ import annotations

from ..security.injection_fold import UNKNOWN_VERDICT as UNKNOWN_VERDICT, stored_verdict as stored_verdict
from ._models import (
    Hit as Hit,
    _ExactLeg as _ExactLeg,
    _FamilyCollapse as _FamilyCollapse,
    _NotePlan as _NotePlan,
    _ResumeState as _ResumeState,
    _SearchTrace as _SearchTrace,
)
