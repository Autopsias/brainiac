"""Wikilink parsing: the one pattern set and the linear-time scan over it.

A leaf, so ``hygiene`` can parse links without importing the ``brain.graph``
facade, which re-exports every name here.
"""
from __future__ import annotations

import re
from typing import Iterator


# [[target]] | [[target|alias]] | [[target#heading]] | [[target#heading|alias]]
# Alias text is matched non-greedily and right-anchored to the FINAL ]] so an
# alias containing nested brackets (e.g. "display [x]") doesn't truncate the
# match at the first ']' and drop the link entirely (M-5).
# Target and heading classes exclude newlines (\n\r) so an UNTERMINATED "[[X"
# can't run away across lines and borrow a later link's closing "]]" — that
# runaway match both invented garbage stale targets and destroyed the real
# link whose "]]" it stole (field bug 2, 2026-07-13). The alias branch uses
# "." which already excludes newlines without re.DOTALL, so it needs no change.
_WIKILINK = re.compile(r"\[\[([^\]\|#\n\r]+)(?:#[^\]\|\n\r]+)?(?:\|.+?)?\]\]")


# F128: finditer on _WIKILINK retries every "[[" inside a run that already failed and
# rescans the alias to end-of-line from each one, so a hostile one-line body (64 MB
# VM drafts) is quadratic. iter_wikilinks yields the same links in one linear pass;
# scan note bodies with it, never _WIKILINK.finditer (mirrored in tools/validate.py).
_WIKILINK_OPEN = re.compile(r"\[\[([^\]\|#\n\r]+)(?:#[^\]\|\n\r]+)?")


_WIKILINK_ALIAS = re.compile(r".+?\]\]")


def iter_wikilinks(body: str) -> Iterator[re.Match[str]]:
    """Yield a match per wikilink in ``body``; ``.group(1)`` is the target, exactly
    as ``_WIKILINK.finditer`` gives it (other groups/spans differ)."""
    pos = dead = 0
    while m := _WIKILINK_OPEN.search(body, pos):
        # Every "[[" inside this run ends at `end` too and fails or not as this one
        # does, so resume there instead of retrying each of them.
        pos = end = m.end()
        if body.startswith("]]", end):
            pos = end + 2
        elif body.startswith("|", end) and end >= dead:
            alias = _WIKILINK_ALIAS.match(body, end + 1)
            if not alias:
                # No "]]" in the rest of this line: no later "|" on it closes either.
                nl = body.find("\n", end)
                dead = len(body) if nl < 0 else nl
                continue
            pos = alias.end()
        else:
            continue
        yield m


def parse_wikilinks(body: str) -> list[str]:
    """Return the raw link targets in a note body, order-preserving, de-duped.

    Strips ``#heading`` anchors and ``|alias`` display text; the target is the
    note reference (an id, a path stem, or a title)."""
    seen: dict[str, None] = {}
    for m in iter_wikilinks(body or ""):
        target = m.group(1).strip()
        if target:
            seen.setdefault(target, None)
    return list(seen)
