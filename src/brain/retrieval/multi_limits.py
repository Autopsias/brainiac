"""Outer pooling limits for multi-variant search (RET-05).

They sit here, below ``brain.core``, so the CLI parser can read them without
loading the core facade. ``brain.core`` re-exports them.
"""
from __future__ import annotations

MULTI_RRF_K = 60
MULTI_MAX_VARIANTS = 4
MULTI_GUARD_STRONG_RANK = 3
