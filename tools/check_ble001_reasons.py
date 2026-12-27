#!/usr/bin/env python3
"""BLE001 reason ratchet: a new broad-except suppression must say why.

Every comment in src/ and eval/ (excluding _assets/) that has `noqa` and BLE001
must read `# noqa: BLE001 — <reason>` (em-dash only). The bare sites that already
exist are capped per file by ALLOWED; lower an entry when you fix one, never
raise it.

Exit codes: 0 clean, 1 a file is over its cap, 2 a file could not be read.
"""

from __future__ import annotations

import argparse
import re
import sys
import tokenize
from pathlib import Path

LIMIT = 27
ALLOWED = {
    "src/brain/config_hostpaths.py": 1,
    "src/brain/core/_capture.py": 1,
    "src/brain/folds/golden.py": 1,
    "src/brain/golden/probe_cases.py": 1,
    "src/brain/index/_language_census.py": 1,
    "src/brain/interview.py": 2,
    "src/brain/mcp_tools/_events.py": 1,
    "src/brain/mcp_tools/_skill_guide.py": 1,
    "src/brain/mcp_tools/_tasks.py": 2,
    "src/brain/remediation/state.py": 1,
    "src/brain/reports/healthreport_sections.py": 1,
    "src/brain/retrieval/decision_support.py": 5,
    "src/brain/setup/connect.py": 2,
    "src/brain/update/transaction.py": 2,
}

SUPPRESSION = re.compile(r"(?i:\bnoqa\b).*BLE001")
WITH_REASON = re.compile(r"(?i:#\s*noqa):\s*(?:[A-Z]+\d+[,\s]+)*BLE001(?:[,\s]+[A-Z]+\d+)*\s*—\s*\w")


def bare_lines(path: Path) -> list[int]:
    """Lines whose comment suppresses BLE001 without a reason. Strings do not count."""
    if b"BLE001" not in path.read_bytes():  # tokenizing every file costs over 1 s
        return []
    with tokenize.open(path) as handle:
        return [
            tok.start[0]
            for tok in tokenize.generate_tokens(handle.readline)
            if tok.type == tokenize.COMMENT
            and SUPPRESSION.search(tok.string)
            and not WITH_REASON.search(tok.string)
        ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", default=str(Path(__file__).resolve().parents[1]))
    project = Path(ap.parse_args(argv).project).resolve()

    if sum(ALLOWED.values()) > LIMIT:
        print(f"BLOCK allowlist totals {sum(ALLOWED.values())}, limit {LIMIT}")
        return 1
    over = 0
    for top in ("src", "eval"):
        for path in sorted((project / top).rglob("*.py")):
            rel = path.relative_to(project)
            if "_assets" in rel.parts:
                continue
            try:
                lines = bare_lines(path)
            except (OSError, SyntaxError, UnicodeError, tokenize.TokenError) as exc:
                print(f"check_ble001_reasons: cannot read {rel.as_posix()}: {exc}", file=sys.stderr)
                return 2
            cap = ALLOWED.get(rel.as_posix(), 0)
            if len(lines) > cap:
                over += 1
                for line in lines:
                    print(f"BLOCK {rel.as_posix()}:{line}: BLE001 without `— <reason>` (file cap {cap})")
            elif len(lines) < cap:
                print(f"below cap {rel.as_posix()}: {cap} -> {len(lines)}; lower ALLOWED")
    return 1 if over else 0


if __name__ == "__main__":
    sys.exit(main())
