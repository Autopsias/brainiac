"""Capture-path frontmatter enforcement (UX-01).

Both host-native clients (Codex/Claude Code/Gemini CLI) and sandboxed VM clients
(Cowork) route through enforce() to guarantee frontmatter before any write.
The host signs and indexes; the VM drops to capture-inbox/ unsigned and unindexed.

    host:  enforce() → draft_capture() → drain-on-invoke in the same call
           (validate + sanitise + sign + index) → incremental sync → snapshot
    VM:    enforce() → draft_capture() (capture-inbox/; unsigned, unindexed)
           host drain-on-invoke picks it up on the next brain run

No signing key is ever read or resolved here.
"""
from __future__ import annotations

import datetime
import hashlib
import re
from typing import Any

from . import frontmatter as fm
from . import provenance as prov

REQUIRED_KEYS: tuple[str, ...] = ("id", "type", "classification", "created")
_CAPTURE_CLASSIFICATION_DEFAULT = "Internal"
_CAPTURE_TYPE_DEFAULT = "note"


def _today() -> str:
    return datetime.date.today().isoformat()


def _derive_id(body: str) -> str:
    h = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    return f"capture-{h}"


#: A frontmatter key is written raw, so it must be one plain line (F11).
_PLAIN_KEY = re.compile(r"[A-Za-z0-9_.-]+")


_DATE_KEYS = frozenset({"created", "updated", "captured", "document_date",
                        "effective_date", "superseded_date", "provenance.sent"})


def enforce(content: str, *, override: dict[str, Any] | None = None) -> str:
    """Return content with all required capture frontmatter guaranteed.

    Rules:
    - Existing keys are NEVER overwritten (additive only).
    - ``override`` keys take precedence over both existing and defaults.
    - Missing ``classification`` defaults to ``Internal`` so a captured note
      is usable by default without requiring --max-tier elevation.
    - Always sets ``status: draft`` and ``provenance.trust: untrusted`` so the
      host drain treats it as untrusted input during ingest validation.
    - Preserves all other existing frontmatter keys.
    - PRV-01: the email provenance keys (``provenance.sender``/``.sent``/
      ``.conversation_id``/``.subject``) ride through as CLAIMS — sanitized and
      secret-scrubbed, never dropped. ``provenance.verified`` is REMOVED here:
      capture is the untrusted-authoring path, and only the host ingest
      pipeline may assert verification from an archived original.

    The result is STILL UNTRUSTED from the host's perspective until drain-on-invoke
    signs it — the host promote step validates, signs, indexes, and updates status.
    """
    override = override or {}
    # CANONICAL LF, ALWAYS (2026-08-21). Captured email text arrives CRLF, and
    # every consumer in this codebase re-reads a stored note with
    # `Path.read_text`, whose universal-newline translation deletes every `\r`.
    # So a note written with CRLF hashed one way when it was composed and
    # another way when it was read back: the COS ingestion ledger named the
    # bytes on disk while the claim sweep hashed the translated text, and no
    # candidate carrying a carriage return could ever bind (25 of 25 parked as
    # `ledger-digest-mismatch` on run 2026-08-21-run154). Normalising here —
    # the one canonicalizer every candidate and every draft passes through —
    # makes read-back an identity for everything the engine writes, which is
    # what the content-digest contract assumes at every comparison site
    # (claim sweep, batch-accept CAS, hold release).
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    meta, body = fm.parse_text(content)

    nid = override.get("id") or meta.get("id") or _derive_id(body)
    ntype = override.get("type") or meta.get("type") or _CAPTURE_TYPE_DEFAULT
    ncls = (
        override.get("classification")
        or meta.get("classification")
        or _CAPTURE_CLASSIFICATION_DEFAULT
    )
    ncreated = override.get("created") or meta.get("created") or _today()
    nupdated = override.get("updated") or meta.get("updated") or _today()
    ntitle = override.get("title") or meta.get("title") or str(nid)

    block: dict[str, Any] = {
        "id": nid,
        "title": ntitle,
        "type": ntype,
        "classification": ncls,
        "created": ncreated,
        "updated": nupdated,
        "status": "draft",
        "provenance.trust": "untrusted",
    }
    # Preserve any other keys from the original frontmatter (non-clobbering).
    # A caller-supplied `provenance.verified` is dropped, and every provenance
    # CLAIM value is sanitized + secret-scrubbed on the way through (PRV-01).
    for k, v in meta.items():
        if k == prov.VERIFIED_KEY:
            continue
        if k in prov.CLAIM_KEYS:
            sanitized = prov.sanitize_value(v)
            if sanitized is not None:
                block[k] = sanitized
            continue
        if k not in block:
            block[k] = v

    for k in block:
        if not _PLAIN_KEY.fullmatch(str(k)):
            raise ValueError(f"capture: refusing frontmatter key {str(k)[:40]!r}")
    lines = ["---"]
    for k, v in block.items():
        scalar = fm.yaml_date if k in _DATE_KEYS else fm.yaml_scalar
        lines.append(f"{k}: {scalar(v)}")
    lines.append("---")
    lines.append("")
    lines.append(body.lstrip("\n"))

    return "\n".join(lines)


def validate(content: str) -> list[str]:
    """Return a list of validation errors (empty list = valid).

    Called by the host drain before signing to validate untrusted capture
    content. Checks that required keys are present and classification is a
    known tier.
    """
    from .classification import TIERS

    meta, _body = fm.parse_text(content)
    errors: list[str] = []

    if not meta:
        errors.append("no frontmatter")
        return errors

    for key in REQUIRED_KEYS:
        if key not in meta:
            errors.append(f"missing required key: {key}")

    cls_val = str(meta.get("classification", ""))
    if cls_val and cls_val not in TIERS:
        errors.append(f"unknown classification: {cls_val!r} (valid: {list(TIERS)})")

    return errors
