"""Bounded read-only receipt status tool through the broker seam (STATUS-01).

Exposes ``receipt_status`` as a read-only check on one opaque host receipt
identifier (``rcpt_...``). Never accepts file paths, URLs, file contents, or
import commands; staging stays on the explicit local intake / host CLI path,
and ``capture`` remains text-only.
"""
from __future__ import annotations

from typing import Any

from ._dispatch import dispatch


def register(server: Any, *, core: Any) -> None:
    """Register the read-only ``receipt_status`` tool on ``server``."""

    @server.tool()
    def receipt_status(
        receipt_id: str,
        max_tier: str | None = None,
    ) -> dict:
        """Check the status of one opaque host import receipt (read-only)."""
        args: dict[str, Any] = {"receipt_id": receipt_id}
        if max_tier is not None:
            args["max_tier"] = max_tier
        return dispatch("receipt_status", args, core=core)
