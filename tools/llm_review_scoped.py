#!/usr/bin/env python3
"""Run plan-execute's `llm_review_gate.py` and hand over its verdict unchanged.

USED BY `.claude/eval-gates.json` (`llm-review-medium`, `llm-review-high`), which is not in Git:
a search of the repository finds no caller.

Until 2026-12-30 this file read the review text again and passed a refused review when it saw
only medium and low findings. The gate has that floor itself since 2026-08-22
(`llm_review_ledger.BLOCKING_SEVERITY`), so a second reader could only pass what the gate had
refused. Do not add one here.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

INDETERMINATE = 2
GATE = Path.home() / ".claude" / "skills" / "plan-execute" / "scripts" / "llm_review_gate.py"


def main(argv: list[str]) -> int:
    if not GATE.is_file():
        print(f"llm-review: no verdict, {GATE} is missing", file=sys.stderr)
        return INDETERMINATE
    # exec, not a child: a signal then reaches the gate, and its exit code is ours
    os.execv(sys.executable, [sys.executable, str(GATE), *argv])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
