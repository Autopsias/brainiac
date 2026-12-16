"""Engine-only update path for hosts without Claude Code or explicit opt-in."""
from __future__ import annotations

from .flow import (
    _finalize_update,
    _run_dist_rebuild,
    _run_engine_refresh,
    _run_workspace_restage,
    run_engine_only_flow as _run_engine_only_flow,
)


def run_engine_only_flow(*, engine_src, brainiac_home, claude_home, run,
                         dry_run, callbacks) -> dict:
    """Delegate to ``flow.run_engine_only_flow`` while preserving module-level patch seams."""
    return _run_engine_only_flow(
        engine_src=engine_src,
        brainiac_home=brainiac_home,
        claude_home=claude_home,
        run=run,
        dry_run=dry_run,
        callbacks=callbacks,
        _engine_refresh=_run_engine_refresh,
        _dist_rebuild=_run_dist_rebuild,
        _workspace_restage=_run_workspace_restage,
        _finalize=_finalize_update,
    )
