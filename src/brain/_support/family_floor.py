"""Body-identity helpers: the normalized body hash and the size floor it is
measured against. One copy, below every package that consults the
duplicate-family floor (maintenance, invariants, ingest.tierguard,
index_stages.duplicate_families). Stdlib-only, like all of ``brain._support``."""
from __future__ import annotations

import hashlib


def _normalize_body_for_hash(body: str) -> str:
    """Strip trailing whitespace per line + surrounding blank lines. Only
    trailing-whitespace noise is normalized — real content differences (even
    one word) must still produce a different hash."""
    return "\n".join(ln.rstrip() for ln in body.splitlines()).strip()


def _body_bytes(body: str) -> int:
    """The body's size in UTF-8 BYTES — the unit ``$BRAIN_FAMILY_MIN_BODY`` is
    declared in and the unit this fold REPORTS. ``len(str)`` counts Unicode
    scalars, so 400 CJK characters (1,200 bytes) read as 400 and were refused
    below a 1,024-"byte" floor while 400 ASCII characters were the same number.
    One semantics, at every site that consults the floor (ENF-01 round 2)."""
    return len(body.encode("utf-8"))


def _floor_bytes(body: str) -> int:
    """The body's size AS THE DUPLICATE-IDENTITY TEST SEES IT — normalized
    first, then measured in UTF-8 bytes.

    The floor and the identity hash must measure the SAME string or the floor
    is decorative. ``body_sha256`` hashes ``_normalize_body_for_hash(body)``,
    which strips per-line trailing whitespace and surrounding blank lines; the
    floor used to measure the raw bytes. So two copies of an 18-byte failed-OCR
    stub padded with trailing spaces hashed identically AND measured 1,118
    bytes each — above a 1,024-byte floor — and were auto-retired (reproduced,
    adversarial review round 3, 2026-08-10). Whitespace padding is exactly what
    failed OCR and PDF text extraction emit, so this was the live case, not a
    contrived one.

    Only whitespace is discounted: real content still counts every byte."""
    return _body_bytes(_normalize_body_for_hash(body))


def body_sha256(body: str) -> str:
    """sha256 of the BODY ONLY (post-frontmatter), normalized per
    ``_normalize_body_for_hash``. Frontmatter (ids, dates, classification)
    differs trivially between re-ingestions of the same content — hashing
    the body alone is what makes those re-ingestions detectable as
    duplicates in the first place."""

    return hashlib.sha256(_normalize_body_for_hash(body).encode("utf-8")).hexdigest()


def _supersession_families(rows: list, info: dict) -> dict[str, list[str]]:
    """Connected components over the indexed supersession links, by root id."""
    parent: dict[str, str] = {nid: nid for nid in info}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    linked: set[str] = set()
    for nid, _body, sup_by, prev in rows:
        for other in (sup_by, prev):
            o = str(other or "")
            if not o or o not in info or o == nid:
                continue
            linked.add(str(nid))
            linked.add(o)
            ra, rb = find(str(nid)), find(o)
            if ra != rb:
                parent[ra] = rb

    families: dict[str, list[str]] = {}
    for nid in linked:
        families.setdefault(find(nid), []).append(nid)
    return families
