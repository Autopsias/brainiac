"""Version-link proposal stages.

The bodies live in ``brain.versionlink`` (which sits below ``brain.maintenance``);
this module stays a real module re-exporting them, because the frozen shim
``brain.versionlink_stages`` points here and brainiac-cos reads
``FORMAT_PREFERENCE`` / ``format_rank`` through it."""
from __future__ import annotations

from ..versionlink import (  # noqa: F401  (re-export)
    FORMAT_PREFERENCE as FORMAT_PREFERENCE,
    NoteView as NoteView,
    _add_family_signals as _add_family_signals,
    _append_verdict as _append_verdict,
    _build_groups as _build_groups,
    _direction_signals as _direction_signals,
    _generate_report as _generate_report,
    _has_recent_successor as _has_recent_successor,
    _marker_result as _marker_result,
    _orient as _orient,
    _partner_ids as _partner_ids,
    _process_partner as _process_partner,
    _rendition_signals as _rendition_signals,
    _skip_pair as _skip_pair,
    analyze as analyze,
    format_rank as format_rank,
    generate as generate,
)
