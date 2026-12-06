"""The key store (ADR-0017), public name of :mod:`brain._support.keystore`.

The code lives in ``_support`` because ``brain.auditing`` reads keys and
``brain.security`` already imports the audit chain (ADR-0016: no package cycle).
This is one module object under two names, so patching either reaches the code.
``status`` is attached here: its reader imports the store, never the reverse.
"""
import importlib
import sys

from .._support.keystore_status import status

_store = importlib.import_module("brain._support.keystore")
setattr(_store, "status", status)
sys.modules[__name__] = _store
