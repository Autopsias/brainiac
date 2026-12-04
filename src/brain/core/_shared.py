"""Core dependency definitions."""
from __future__ import annotations

import os as os
from pathlib import Path
from typing import Any

from .. import classification as classification, config as config, frontmatter
from ..audit import AuditChain as AuditChain, KeyUnavailable as KeyUnavailable
from ..drafts.drain import DraftDrainService as DraftDrainService
from ..folds import (
    DailyFoldsService as DailyFoldsService,
    DeliverablesFoldsService as DeliverablesFoldsService,
    GraphFoldsService as GraphFoldsService,
    GoldenFoldsService as GoldenFoldsService,
    IntakeFoldsService as IntakeFoldsService,
    InvariantFoldsService as InvariantFoldsService,
    MaintenanceOrchestratorService as MaintenanceOrchestratorService,
    MaintenanceRun as MaintenanceRun,
    OrganizationFoldsService as OrganizationFoldsService,
    PreflightFoldsService as PreflightFoldsService,
    PublishFoldsService as PublishFoldsService,
    RemediationFoldsService as RemediationFoldsService,
    ReportingFoldsService as ReportingFoldsService,
    RetentionFoldsService as RetentionFoldsService,
    WatchdogFoldsService as WatchdogFoldsService, WeeklyFoldsService as WeeklyFoldsService,
)
from ..graph.ops import GraphOpsService as GraphOpsService
from ..golden.ops import GoldenOpsService as GoldenOpsService
from ..index import BrainIndex as BrainIndex, Hit as Hit
from ..lock import WriterLockBusy as WriterLockBusy, vault_writer_lock as vault_writer_lock
from ..notes import safe_slug as safe_slug, sha256_text as sha256_text
from ._retrieval_ops import (
    MULTI_GUARD_STRONG_RANK as MULTI_GUARD_STRONG_RANK,
    MULTI_MAX_VARIANTS as MULTI_MAX_VARIANTS,
    MULTI_RRF_K as MULTI_RRF_K,
    RetrievalOpsService as RetrievalOpsService,
)
from ._status_ops import StatusOpsService as StatusOpsService
from ..update_ops import UpdateOpsService as UpdateOpsService
from .._support.containment import contained_in as _contained_in

def source_repo_root(start: Path | None = None) -> Path | None:
    """Depth-independent source-checkout root for repo-relative dev artifacts.

    Returns the nearest ancestor of ``start`` (default: THIS file) that carries
    both ``pyproject.toml`` and ``src/brain`` — never ``parents[N]`` depth
    arithmetic, which silently resolved to ``src/`` after the tier-4 split
    moved ``brain/core.py`` one directory deeper into ``brain/core/`` and the
    autoresearch/framework-sync lookups started reading nonexistent paths
    under ``src/eval`` and ``src/tools``. A candidate ancestor counts ONLY
    when the resolved ``start`` lies inside that candidate's ``src/brain``
    (resolved-path containment, ``_contained_in`` — never string prefixes):
    an INSTALLED copy, in site-packages ANYWHERE — including a ``.venv``
    nested inside a checkout — sees the checkout's markers above it without
    being source of that checkout, so it resolves to ``None``. A DIRECTORY
    ``start`` is its own first candidate, so ``source_repo_root(<repo root>)``
    returns that root. ``None`` when the engine runs from an installed
    package (site-packages), where repo-relative artifacts (``eval/runs``,
    ``tools/``) legitimately do not exist — callers must treat that as
    "not applicable", never as an error.
    """
    here = (start if start is not None else Path(__file__)).resolve()
    candidates = (here, *here.parents) if here.is_dir() else here.parents
    for parent in candidates:
        if not ((parent / "pyproject.toml").is_file()
                and (parent / "src" / "brain").is_dir()):
            continue
        # An ancestor's markers prove a checkout only when the START path is
        # source of THAT checkout — never for an installed copy that merely
        # sits below it (.venv/site-packages). The start directory itself is
        # the caller's own claim, so it needs no containment proof.
        if here == parent or _contained_in(here, parent / "src" / "brain"):
            return parent
    return None


def _stamp_draft_frontmatter(content: str, note_id: str, is_source: bool) -> str:
    """Return ``content`` with draft markers ensured (idempotent, non-clobbering).

    Guarantees the staged file carries frontmatter with an ``id``, ``status:
    draft`` and ``provenance.trust: untrusted`` so (a) the host drain's
    ``load_note`` can read it and (b) any reader can see it is an uncommitted,
    untrusted draft. Existing keys are never overwritten — capture is additive.
    """
    meta, body = frontmatter.parse_text(content)
    if not content.startswith("---") or not meta:
        # No (or unparseable) frontmatter — synthesise a minimal block.
        dtype = "source" if is_source else "note"
        return (
            f"---\nid: {note_id}\ntype: {dtype}\nstatus: draft\n"
            f"provenance.trust: untrusted\n---\n\n{content.lstrip()}\n"
        )
    parts = frontmatter.split(content)
    if parts is None:
        return content
    block, after = parts
    additions = []
    if "id" not in meta:
        additions.append(f"id: {note_id}")
    if "status" not in meta:
        additions.append("status: draft")
    if "provenance.trust" not in meta:
        additions.append("provenance.trust: untrusted")
    if not additions:
        return content
    new_block = block.rstrip("\n") + "\n" + "\n".join(additions) + "\n"
    return f"---{new_block}---{after}"

def _audit_status_summary(audit_res: dict[str, Any]) -> str:
    """One line naming WHAT is wrong with the chain — signature/linkage errors
    and, since INT-02, content drift. "status=content_drift (0 error(s))" alone
    reads like a chain with nothing wrong."""
    parts = [f"audit chain status={audit_res.get('status')}",
             f"({len(audit_res.get('errors', []))} chain error(s)"]
    unexplained = audit_res.get("content_drift_unexplained")
    if unexplained:
        parts.append(f", {unexplained} of {audit_res.get('content_drift_count')} "
                     f"signed note(s) changed after signing with no disposition")
    return "".join(parts) + ")"

class RoleError(RuntimeError):
    """A host-broker operation was attempted from the read+draft-only VM leg.

    The VM leg (``role=vm``) may never write notes, mutate/WAL the index, publish
    a snapshot, or resolve a signing key. These ops fail with RoleError BEFORE
    any signing-key resolution or index write is attempted (S06 hard guarantee).
    """


from ..supersession.errors import (  # noqa: E402  (re-export; defined below brain.core)
    SupersedeJournalUnreadable as SupersedeJournalUnreadable,
    SupersedePreconditionFailed as SupersedePreconditionFailed,
)
