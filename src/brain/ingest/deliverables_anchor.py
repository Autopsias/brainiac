"""Where a drop-lane deliverable's anchor note lives, and the lane's
``provenance.produced_by`` stamp. The lane itself is
``brain.deliverables.drop_lane`` (which re-exports these); they stay here, below
``brain.supersede_declared``, because that module reads them too."""
from __future__ import annotations

from pathlib import Path
from typing import Any

#: DLV-09(d) — the AUTOMATIC half of the marker, stamped on every note this lane
#: creates and independent of ``deliverable:``. The marker is the judgment step;
#: this stamp is unconditional, which is what makes "produced but unmarked" a
#: countable set rather than an unknowable one.
PRODUCED_BY = "inbox-deliverables"

_ANCHOR_SUBTREE = "brain/resources"


def anchor_id(slug: str) -> str:
    return f"{slug}-deliverable"


def anchor_rel(slug: str) -> str:
    return f"{_ANCHOR_SUBTREE}/{anchor_id(slug)}.md"


def existing_anchor_rel(vault: Any, slug: str) -> str | None:
    """Where the anchor for ``slug`` sits now, or ``None``. auto-PARA
    (maintenance/para.py) moves a superseded anchor to ``brain/archive/``,
    and that anchor still exists: re-writing it at ``anchor_rel`` would mint a
    duplicate id, and counting it missing is a false regression."""
    for rel in (anchor_rel(slug), f"brain/archive/{anchor_id(slug)}.md"):
        if (Path(vault) / rel).is_file():
            return rel
    return None
