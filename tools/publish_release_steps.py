"""Scan release artifacts for contamination."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from tools.publish_release import (
    PublishError,
    REPO_ROOT,
    _write_split_mirror,
)


def _clean_denylist(denylist: Path) -> Path:
    if not denylist.exists():
        raise PublishError(f"denylist not found: {denylist} (external, never committed — see runbook §5)")
    terms = [line for line in denylist.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if not terms:
        raise PublishError(f"denylist {denylist} has no usable terms after stripping comments/blanks")
    with tempfile.NamedTemporaryFile("w", suffix=".denylist", delete=False,
                                     encoding="utf-8") as handle:
        handle.write("\n".join(terms) + "\n")
        return Path(handle.name)


def _hits(proc: subprocess.CompletedProcess, strict: bool) -> list[str]:
    # rg and grep exit 0 on a match, 1 on none and 2 on an error (an unreadable file
    # included). Strict mode refuses the error; the release keeps the old behavior.
    if strict and proc.returncode not in (0, 1):
        raise PublishError(f"contamination scan incomplete: {proc.args[0]} exit {proc.returncode}")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _strict_env() -> dict:
    # No inherited RIPGREP_CONFIG_PATH or GREP_OPTIONS can narrow a strict scan.
    # The locale stays, so -i still folds non-ASCII terms.
    keep = ("PATH", "LANG", "LC_ALL", "LC_CTYPE")
    return {k: os.environ[k] for k in keep if k in os.environ}


def _rg_scan(target: Path, clean_denylist: Path, strict: bool = False) -> list[str]:
    proc = subprocess.run(
        ["rg", *(["--no-config"] if strict else []), "-Foiw", "--hidden", "--no-ignore",
         "-f", str(clean_denylist), str(target)],
        capture_output=True, text=True, env=_strict_env() if strict else None,
    )
    return _hits(proc, strict)


def _grep_scan(target: Path, clean_denylist: Path, strict: bool = False) -> list[str]:
    proc = subprocess.run(
        ["grep", "-rFoiI", "-f", str(clean_denylist), str(target)],
        capture_output=True, text=True, env=_strict_env() if strict else None,
    )
    return _hits(proc, strict)


def _scan_target(
    target: Path, clean_denylist: Path, scan: object, strict: bool = False
) -> tuple[int, int]:
    """Return direct and split-only contamination hits for one target."""
    scan_target = scan
    if not target.exists():
        if strict:
            raise PublishError(f"contamination scan target does not exist: {target}")
        return (0, 0)
    direct = len(scan_target(target, clean_denylist, strict))
    with tempfile.TemporaryDirectory(prefix="contamination-split-") as tmp:
        mirror = _write_split_mirror(target, Path(tmp), strict)
        split_total = len(scan_target(mirror, clean_denylist, strict))
    return (direct, max(0, split_total - direct))


def step_contamination_scan(export_dir: Path, denylist: Path, strict: bool = False) -> dict:
    """Runbook §5 — HARD GATE on the export tree (no override); the companion
    ``_evidence/`` pass is informational-only (`_evidence` never ships) and is
    NOT gated — it carries known-benign synthetic-fixture/eval-golden-set
    terms that a hard gate would trip on every release. Redacted counts only,
    never the matched term or line (same posture as the runbook's own scan
    command). ``strict`` (windows_check.py) makes a failed rg/grep, an unreadable
    file and a missing export folder raise PublishError instead of counting 0."""
    clean_denylist = _clean_denylist(denylist)
    one_pass = _rg_scan if shutil.which("rg") else _grep_scan
    try:
        export_direct, export_split = _scan_target(
            export_dir, clean_denylist, one_pass, strict
        )
        evidence_direct, evidence_split = _scan_target(
            REPO_ROOT / "_evidence", clean_denylist, one_pass
        )
    finally:
        clean_denylist.unlink(missing_ok=True)
    return {
        "export_hit_count": export_direct + export_split,   # the hard gate
        "export_direct_hits": export_direct,
        "export_split_hits": export_split,
        "evidence_hit_count": evidence_direct + evidence_split,
    }
