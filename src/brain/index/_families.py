"""Index duplicate-family collapse."""
from __future__ import annotations

from ._settings import _family_collapse_enabled, _family_min_body
from ._shared import _ExactLeg, _FamilyCollapse
from .protocols import HostBound


class FamilyService(HostBound):
    """Index duplicate-family collapse."""

    def _collapse_duplicate_families(
        self, lex: list[int], dense: list[int], exact: "_ExactLeg",
    ) -> _FamilyCollapse:
        """Collapse HYG-01 duplicate families before scoring the legs."""
        from ..index_stages.duplicate_families import collapse_duplicate_families

        return collapse_duplicate_families(
            self._host,
            lex,
            dense,
            exact,
            enabled=_family_collapse_enabled(),
            min_body=_family_min_body(),
            collapse_factory=_FamilyCollapse,
        )
