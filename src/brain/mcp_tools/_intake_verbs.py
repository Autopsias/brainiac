"""Bounded read-only receipt status lookup for the MCP broker (STATUS-01).

Accepts one opaque host receipt identifier (``rcpt_...``), refuses paths,
URLs, file contents, extra arguments, and arbitrary import commands, enforces
the canonical local ``Principal`` tuple, and reuses the host status projection
so missing, foreign, expired, and access-revoked receipts are indistinguishable.
"""
from __future__ import annotations

import re
from typing import Any

from ._catalog import _ACTIVE_PRINCIPAL, resolve_principal, resolve_profile
from ._results import SafeResultError

_OPAQUE_RECEIPT_ID_RE = re.compile(r"\Arcpt_[A-Za-z0-9_-]{8,96}\Z", re.ASCII)
_ALLOWED_ARGS: frozenset[str] = frozenset({"receipt_id", "max_tier"})


def _validate_receipt_id(raw: Any) -> str:
    """Allow-list validation for one opaque receipt identifier."""
    if not isinstance(raw, str) or not _OPAQUE_RECEIPT_ID_RE.fullmatch(raw):
        raise SafeResultError(
            "invalid_arguments",
            "receipt_status requires an opaque receipt_id (rcpt_...) and "
            "refuses paths, URLs, file contents, and import commands.",
        )
    return raw


def dispatch_receipt_status(
    _tool: str,
    args: dict[str, Any],
    *,
    core: Any,
    max_tier: str,
) -> dict[str, Any]:
    """Read-only lookup of one host import receipt bound to the caller principal."""
    from ..ingest import receipt_store, receipts

    if not isinstance(args, dict):
        raise SafeResultError(
            "invalid_arguments",
            "receipt_status expects an object with receipt_id.",
        )
    unexpected = set(args) - _ALLOWED_ARGS
    if unexpected:
        raise SafeResultError(
            "invalid_arguments",
            "receipt_status accepts only receipt_id and optional max_tier.",
        )
    receipt_id = _validate_receipt_id(args.get("receipt_id"))
    core._require_host("inspect ingest receipts")

    principal = _ACTIVE_PRINCIPAL.get()
    if principal is None:
        principal = resolve_principal(
            role=getattr(core, "role", None) or "host",
            max_tier=max_tier,
            client_scope=resolve_profile(),
        )
    caller = receipt_store.normalize_principal(principal)
    if caller is None:
        return receipts.project_receipt_status(
            receipt_store.not_found_response(receipt_id)
        )
    looked = receipt_store.lookup_receipt(core.vault, receipt_id, caller, core=core)
    return receipts.project_receipt_status(looked)
