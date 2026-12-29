"""Run ``python -m <module>`` so that no file of the start folder can take its place."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def run_python_module(run: Runner, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Run ``python -m <module>`` from an empty private folder. Python looks for the module in the start
    folder first, so a file named pip.py in a downloaded folder would run with the rights of the owner."""
    with tempfile.TemporaryDirectory(prefix="brainiac-run-") as empty:
        return run(cmd, cwd=empty, **kwargs)


def absolute_program(program: Path | str) -> str:
    """A path stays valid in another folder; a bare name such as ``python3`` is found on PATH."""
    return os.path.abspath(program) if os.path.dirname(str(program)) else str(program)
