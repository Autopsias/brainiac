#!/usr/bin/env python3
"""CLI wrapper: the code lives in ``brain._support.vendor_semantic_deps``.

``python3 tools/vendor_semantic_deps.py <brain_dir> | --demo`` is what
``cowork_workspace_install.sh`` runs, so it must work with no installed engine.
"""
import importlib
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
_TARGET = "brain._support.vendor_semantic_deps"

if __name__ == "__main__":
    runpy.run_module(_TARGET, run_name="__main__")
else:  # `import vendor_semantic_deps` is the very same module object
    sys.modules[__name__] = importlib.import_module(_TARGET)
