"""One wording for "N things need you", shared by the alert, the ping, the CLI and the page."""
from __future__ import annotations

from typing import Any


def needs_you(base: str, count: int, decisions: Any) -> str:
    """``base``, or a text that keeps notices apart from what the owner must decide or do.

    ``decisions`` is absent in a summary from an older engine and when the findings
    feed is broken. Then nobody knows the split, so the text stays ``base``."""
    if not isinstance(decisions, int) or isinstance(decisions, bool) or not 0 <= decisions < count:
        return base
    notices = count - decisions
    word = f"{notices} notice{'s' if notices != 1 else ''}"
    if not decisions:
        return f"{word}, no decision waiting"
    return f"{base} ({decisions} to decide or do, {word})"
