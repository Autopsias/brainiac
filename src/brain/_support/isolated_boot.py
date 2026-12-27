"""The ``-c`` preamble of an isolated (``-I``) child that must run THIS brain package."""
from __future__ import annotations

import sys
from pathlib import Path

# argv[1] is the folder that holds the brain package. Loading it by file means nothing
# in the caller's folder can stand in for it. The folder is then APPENDED to the import
# path: after ``pip install --user`` the dependencies sit there and -I hides them, and
# appending keeps anything in it from overriding the stdlib.
LOAD_BRAIN = (
    "import importlib.util as u, sys; "
    "s = u.spec_from_file_location('brain', sys.argv[1] + '/brain/__init__.py'); "
    "m = u.module_from_spec(s); sys.modules['brain'] = m; s.loader.exec_module(m); "
    "import site; site.addsitedir(sys.argv[1]); ")

_RUN_MODULE = (
    "import runpy, sys; del sys.argv[:{drop}]; "
    "runpy.run_module(sys.argv[0], run_name='__main__', alter_sys=True)")


def module_argv(module: str) -> list[str]:
    """``python -m <module>`` for THIS brain, which never imports from the caller's folder.

    Plain ``-m`` puts that folder first, so a ``brain/`` folder in it would run."""
    root = Path(__file__).resolve().parents[2]
    # An engine update can move the package folder; the environment then has the new one.
    found = (root / "brain" / "__init__.py").is_file()
    utf8 = ["-X", "utf8"] if sys.flags.utf8_mode else []  # -I ignores PYTHONUTF8
    if not found:
        return [sys.executable, *utf8, "-I", "-c", _RUN_MODULE.format(drop=1), module]
    return [sys.executable, *utf8, "-I", "-c", LOAD_BRAIN + _RUN_MODULE.format(drop=2),
            str(root), module]
