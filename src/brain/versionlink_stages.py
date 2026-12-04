# brain-deprecated-shim
"""Old path of ``brain.maintenance.versionlink_stages`` (ADR-0016 4.2); removed in 1.0.0."""
import importlib
import sys

sys.modules[__name__] = importlib.import_module("brain.maintenance.versionlink_stages")
