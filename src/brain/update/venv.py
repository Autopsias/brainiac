"""The engine venv refresh, split out of ``update.py`` at the 2026-09-04 size
ratchet; engine SOURCE resolution lives in :mod:`brain.setup.engine_source`
and is re-exported here.

This is the only part of the update flow that touches a venv.
``update.py`` re-exports every name, so
``brain.update.<name>`` remains both the call site and the monkeypatch target
for existing callers and tests.
"""
from __future__ import annotations

import os
import shutil
import subprocess  # noqa: F401  (Runner's annotation, and the injected fake's type)
import sys
from pathlib import Path
from typing import Callable, Optional

from ..doctor import detect_install_channel
from ..setup.engine_source import (  # noqa: F401  (facade re-export)
    CLAUDE_HOME_ENV_VAR as CLAUDE_HOME_ENV_VAR,
    _owned_by_current_uid as _owned_by_current_uid,
    claude_home_default as claude_home_default,
    resolve_engine_source as resolve_engine_source,
)
from .channels import refresh_engine_channel
from .plugins import _default_runner

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

def _packaged_script(name: str, engine_src: Optional[Path] = None) -> Optional[Path]:
    """Resolve a bundled script (``vm-selftest.sh``, ``brainiac-alerts.sh``)
    from either the packaged wheel mirror (``brain/_assets/scripts/``) or the
    checkout's own ``scripts/`` original — first hit wins. Returns None if
    neither exists."""
    candidates: list[Path] = []
    try:
        from importlib.resources import files
        candidates.append(Path(str(files("brain") / "_assets" / "scripts" / name)))
    except Exception:  # fail-open: packaged script is optional; other candidates follow  # noqa: BLE001 — skips the packaged candidate and tries the engine_src ones
        pass
    if engine_src is not None:
        candidates.append(engine_src / "src" / "brain" / "_assets" / "scripts" / name)
        candidates.append(engine_src / "scripts" / name)
    for c in candidates:
        if c.is_file():
            return c
    return None


# --------------------------------------------------------------------------
# Engine venv refresh — resolves the engine source path from the workspace
# registry / explicit override, NEVER a hardcoded ~/brainiac (HARDEN:codex-MEDIUM).
# --------------------------------------------------------------------------

def _venv_bin(venv_dir: Path, name: str) -> Path:
    """Path to an executable inside a venv, cross-platform (Windows fix): POSIX
    venvs put executables in ``bin/`` bare; Windows in ``Scripts\\`` with a
    ``.exe`` suffix."""
    if os.name == "nt":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def refresh_engine_venv(
    engine_src: Optional[Path], brainiac_home: Path, run: Runner = _default_runner,
    *, pin_version: Optional[str] = None, pin_artifact: Optional[dict] = None,
) -> dict:
    """Channel-aware refresh (PYP-04 / RC2): detect which channel the host is
    actually on — the legacy editable dev checkout, a plain wheel in
    ``~/.brainiac/venv`` (RC2: previously misdetected as editable), or one of
    the three PyPI channels (uv tool / pipx / pip --user) — and run THAT
    channel's own upgrade command. Detecting the live channel via the
    PATH-resolved `brain` binary is what makes `brain update` self-heal the
    right thing regardless of how the engine was installed.
    """
    return refresh_engine_channel(
        engine_src,
        brainiac_home,
        run,
        detect_channel=detect_install_channel,
        venv_bin=_venv_bin,
        which_brain=shutil.which("brain"),
        python_executable=sys.executable,
        pin_version=pin_version,
        pin_artifact=pin_artifact,
    )
