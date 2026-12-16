"""Register the host engine's read-only skill guide."""
from __future__ import annotations

from typing import Any

from ._dispatch import dispatch


def register(server: Any, *, core: Any) -> None:
    @server.tool()
    def skill_guide(name: str) -> dict:
        """Return the named skill from packaged engine files only, never vault content."""
        return dispatch("skill_guide", {"name": name}, core=core)
