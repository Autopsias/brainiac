"""ING-01/ING-02 — document ingestion pipeline (ADR-0003 Ruling 1).

Drop a file into ``<vault>/inbox/``; the HOST-only ``brain ingest`` verb (also
folded into every host ``brain sync``, per the s01 cadence amendment) extracts
it to Markdown, archives the untouched original immutably under
``raw/originals/``, and commits the extracted source through the existing
audited ``write_note`` path. Unhandled/failed files quarantine to
``inbox/_quarantine/<reason>/`` — never silently dropped.

Public surface: :func:`run_ingest` (orchestrator) and :func:`capability_report`
(which handlers are usable given installed deps) — both re-exported from
``.pipeline`` and ``.handlers``.

Both names and submodules load on first access: ``brain.invariants`` imports
``guard_census`` from here on every start, so an eager import would load the
document libraries for every command.
"""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .handlers import ExtractResult, Handler, capability_report
    from .pipeline import inbox_dir, run_ingest

__all__ = ["ExtractResult", "Handler", "capability_report", "inbox_dir", "run_ingest"]

_NAMES = {
    "ExtractResult": "handlers", "Handler": "handlers", "capability_report": "handlers",
    "inbox_dir": "pipeline", "run_ingest": "pipeline",
}
# The submodules the former eager imports left as attributes of this package.
_SUBMODULES = frozenset({
    "crosstier", "handlers", "pipeline", "pipeline_common", "pipeline_files",
    "pipeline_move_rescue", "source_types", "tierguard", "tierguard_verdict",
})


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        return import_module(f".{name}", __name__)
    if name in _NAMES:
        value = getattr(import_module(f".{_NAMES[name]}", __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
