"""Read-only display tool through the broker seam (VIEW-01).

Exposes ``evidence_view`` for compatible chats while keeping plain-text and
structured data tools independently usable.
"""
from __future__ import annotations

from typing import Any

from ._dispatch import dispatch
from ._view_verbs import VIEW_TOOL_META


def register(server: Any, *, core: Any) -> None:
    """Register the read-only ``evidence_view`` display tool on ``server``."""

    @server.tool(meta=VIEW_TOOL_META)
    def evidence_view(
        query: str | None = None,
        receipt_id: str | None = None,
        compare: list[str] | None = None,
        include_neighbors: bool = False,
        max_tier: str | None = None,
    ) -> dict:
        """Render a read-only decision and/or receipt evidence view."""
        args: dict[str, Any] = {}
        if query is not None:
            args["query"] = query
        if receipt_id is not None:
            args["receipt_id"] = receipt_id
        if compare is not None:
            args["compare"] = compare
        if include_neighbors:
            args["include_neighbors"] = True
        if max_tier is not None:
            args["max_tier"] = max_tier
        return dispatch("evidence_view", args, core=core)
