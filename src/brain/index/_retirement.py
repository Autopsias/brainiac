"""The retired-note predicate: re-exported from ``brain.index_stages.retirement``.

The definitions live in index_stages so the stages never import the
brain.index package back (no import cycle).
"""
from ..index_stages.retirement import (
    MARKER_SUFFIX as MARKER_SUFFIX,
    RETIRED_PREDICATE as RETIRED_PREDICATE,
    retired_ids as retired_ids,
)
