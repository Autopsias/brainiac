"""Constants and pure helpers shared by the ingest pipeline modules.

A leaf: it imports no ``pipeline*`` sibling. ``brain.ingest.pipeline`` re-exports
these names; the pipeline modules read them from here, so a test patches here.
"""
from __future__ import annotations

import datetime as _dt
import errno
import os
import re
from pathlib import Path
from typing import Any

from . import handlers as H
from ..audit import AuditError

INBOX_DIRNAME = "inbox"
PROCESSING_DIRNAME = "_processing"
QUARANTINE_DIRNAME = "_quarantine"
DUPLICATE_DIRNAME = "_duplicate"
OPERATIONAL_DIRNAME = "_operational"
MANIFEST_RELPATH = ("ingest-manifest.json",)
FAILURES_RELPATH = ("ingest-failures.json",)

MAX_INGEST_FAILURES = 3
STALE_PROCESSING_SECONDS = 15 * 60
MAX_INGEST_BYTES = 200 * 1024 * 1024
MAX_NESTED_DEPTH = 3
MAX_TOTAL_NESTED_BYTES = 500 * 1024 * 1024
MAX_TOTAL_NESTED_ITEMS = 1000

_SYSTEMIC_OSERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EROFS})


def _is_systemic_error(exc: BaseException) -> bool:
    """Return whether an exception represents a batch-wide host outage."""
    if isinstance(exc, AuditError):
        return True
    return isinstance(exc, OSError) and exc.errno in _SYSTEMIC_OSERRNOS


def inbox_dir(vault: Path) -> Path:
    return vault / INBOX_DIRNAME


def _yaml_dq_escape(value: str) -> str:
    """Escape a value for a YAML double-quoted scalar."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _build_frontmatter(meta: dict[str, Any], body: str) -> str:
    """Serialize ingest frontmatter with the established hardened escaping."""
    from .. import frontmatter as fm

    lines = ["---"]
    for key, raw_value in meta.items():
        value = raw_value
        if isinstance(value, bool):
            lines.append(f"{key}: {'true' if value else 'false'}")
        elif isinstance(value, str):
            value = H.strip_control_chars(value)
            if key.startswith(("provenance.", "injection_assessment.")):
                lines.append(f"{key}: {fm.yaml_scalar(value)}")
            elif any(char in value for char in ':#"\\'):
                lines.append(f'{key}: "{_yaml_dq_escape(value)}"')
            else:
                lines.append(f"{key}: {value}")
        else:
            lines.append(f"{key}: {value}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + body.rstrip() + "\n"


_DOC_DATE_RES = (
    re.compile(r"^(\d{4})[-_. ](\d{1,2})[-_. ](\d{1,2})(?!\d)"),
    re.compile(r"^(\d{4})(\d{2})(\d{2})(?!\d)"),
    re.compile(r"^(\d{2})(\d{2})(\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?=\.[A-Za-z0-9]+$|$)"),
)


def _derive_document_date(name: str, today: str) -> str | None:
    """Derive a conservative document date from the original filename."""
    for expression in _DOC_DATE_RES:
        match = expression.search(name)
        if not match:
            continue
        year, month, day = (int(group) for group in match.groups())
        if year < 100:
            year += 2000
        try:
            derived = _dt.date(year, month, day)
        except ValueError:
            continue
        if year >= 1990 and derived <= _dt.date.fromisoformat(today):
            return derived.isoformat()
    return None


def _meta(
    slug: str,
    today: str,
    archive_path: Path,
    vault: Path,
    body_sha: str,
    prov: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build source frontmatter before the ENF-04 tier verdict."""
    from .. import provenance as provenance

    meta: dict[str, Any] = {
        "id": slug,
        "type": "source",
        "classification": "Internal",
        "captured": today,
        "origin": str(archive_path.relative_to(vault)),
        "sha256": body_sha,
        "immutable": True,
    }
    document_date = _derive_document_date(archive_path.name, today)
    if document_date and document_date != today:
        meta["document_date"] = document_date
    fields = provenance.claim_from(prov)
    if fields or str((prov or {}).get("lane") or "") == "attachment":
        host_verified = bool((prov or {}).get("verified"))
        # No `verified_texts`: an .eml's subject/sender/attachment name are
        # composed by its SENDER (host-PARSED is not host-TRUSTED; no SPF/DKIM
        # is checked), so a mapped keyword in them must never lower the MNPI
        # default.
        tier, _reason = provenance.email_classification(
            vault,
            proposed=(prov or {}).get("classification"),
            category=(prov or {}).get("category"),
        )
        meta["classification"] = tier
        meta.update(provenance.frontmatter_keys(fields, verified=host_verified))
    return meta


def _operational_type(markdown: str) -> str:
    """Return the operational source type declared in leading frontmatter."""
    if os.environ.get("BRAIN_INGEST_ALLOW_OPERATIONAL", "").strip() not in (
        "",
        "0",
        "false",
        "False",
    ):
        return ""
    from .source_types import OPERATIONAL_SOURCE_TYPES, embedded_source_type

    declared = embedded_source_type(markdown)
    return declared if declared in OPERATIONAL_SOURCE_TYPES else ""
