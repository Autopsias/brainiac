"""Clean-room post-export verification/regeneration helpers.

Once ``src/brain/cos/`` was stripped from ``profile-a-brain`` into
``brainiac-cos`` (ADR-0015 Step 5), shared config files no longer carry COS
lines to rewrite. This helper retains the survey/type-baseline regeneration
hooks so clean-room exports stay self-consistent with CI ratchets.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SURVEY = "docs/operations/cowork-skill-verb-survey.json"
SURVEY_DERIVATION = "tests/test_cowork_skill_verbs.py"
TYPE_BASELINE = ".type-exceptions"
RATCHET_WORKFLOW = ".github/workflows/quality-ratchet.yml"

# Runs in a child with the EXPORT's src/ first on the path, so the parser, the
# broker tools and the packager's skill list match the exported tree.
_REGEN = r"""
import importlib.util, json, sys
from pathlib import Path
out, derivation, survey_path = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
spec = importlib.util.spec_from_file_location("_verb_survey", derivation)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.REPO, m.CANONICAL_SKILLS_DIR = out, out / ".claude" / "skills"
from brain.cli import VM_ALLOWED
s = json.loads(survey_path.read_text(encoding="utf-8"))
d = m.derive()
s.update(d)
s["bundles"] = m.derive_bundles()
verbs = d["verbs"]
s["present_on_broker"] = sorted(v["verb"] for v in verbs if v["on_broker"])
s["missing_from_broker"] = sorted(v["verb"] for v in verbs if not v["on_broker"])
s["disposition_counts"] = {k: sum(1 for v in verbs if v["disposition"] == k)
                           for k in sorted({v["disposition"] for v in verbs})}
s["vm_allowed_dispositions"] = {v: m._disposition(v) for v in sorted(VM_ALLOWED)}
s["vm_allowed_verbs_no_bundle_uses"] = sorted(set(VM_ALLOWED) - {v["verb"] for v in verbs})
dirs = m._skill_dirs()
s["direct_vault_note_reads"] = sorted(
    f"{p.name}:{' '.join(h.split())}" for p in dirs for f in m._scanned_files(p)
    for h in m.direct_reads(f.read_text(encoding="utf-8", errors="replace")))
s["authority"]["cli_subcommand_count"] = d["cli_parser_choices"]
old_raw, old, _b, _f = m.scan(dirs, m._SUPERSEDED_INVOCATION)
new_raw, new, _b, _f = m.scan(dirs)
s["superseded_pattern_reconciliation"].update({
    "superseded_raw": old_raw, "superseded_distinct": len(old),
    "current_raw": new_raw, "current_distinct": len(new), "net": new_raw - old_raw,
    "delta": {t: [old.get(t, 0), new.get(t, 0)] for t in sorted(set(old) | set(new))
              if old.get(t, 0) != new.get(t, 0)}})
survey_path.write_text(json.dumps(s, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
"""


def regenerate_survey(repo_root: Path, output_dir: Path) -> None:
    derivation = repo_root / SURVEY_DERIVATION
    if not derivation.is_file():
        raise SystemExit(f"FAIL: cannot regenerate {SURVEY} for the export: {derivation} is missing")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BRAIN", "PYTHON"))}
    env.update({
        "PYTHONPATH": str(output_dir / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "BRAINIAC_DISABLE_HOOKS": "1",
    })
    p = subprocess.run([sys.executable, "-c", _REGEN, str(output_dir), str(derivation),
                        str(output_dir / SURVEY)], cwd=output_dir, env=env,
                       capture_output=True, text=True, timeout=300)
    if p.returncode != 0:
        raise SystemExit(f"FAIL: regenerating {SURVEY} for the export failed:\n"
                         f"{(p.stderr or p.stdout).strip()[-1500:]}")


def regenerate_type_baseline(output_dir: Path) -> None:
    """Re-record .type-exceptions in the clean-room CI environment."""
    pin = re.search(r"\bty==[\w.]+", (output_dir / RATCHET_WORKFLOW).read_text(encoding="utf-8"))
    uv = shutil.which("uv")
    if not pin or not uv:
        raise SystemExit(f"FAIL: cannot re-record {TYPE_BASELINE} for the export: "
                         f"{'uv is not on PATH' if pin else f'no ty pin in {RATCHET_WORKFLOW}'}")
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV" and not k.startswith(("BRAIN", "PYTHON"))}
    env["BRAINIAC_DISABLE_HOOKS"] = "1"
    p = subprocess.run([uv, "run", "-q", "--isolated", "--frozen", "--python", "3.12",
                        "--extra", "mcp", "--extra", "eval",
                        "--with", pin.group(0), "python", "tools/check_types.py", "--generate-baseline"],
                       cwd=output_dir, env=env, capture_output=True, text=True, timeout=300)
    if p.returncode != 0:
        raise SystemExit(f"FAIL: re-recording {TYPE_BASELINE} for the export failed:\n"
                         f"{(p.stderr or p.stdout).strip()[-1500:]}")


def write_public_copies(repo_root: Path, output_dir: Path, exported: set[str]) -> list[str]:
    """Verify/regenerate derived metadata files in the exported clean-room tree."""
    done: list[str] = []
    if SURVEY in exported:
        regenerate_survey(repo_root, output_dir)
        done.append(SURVEY)
    if TYPE_BASELINE in exported:
        regenerate_type_baseline(output_dir)
        done.append(TYPE_BASELINE)
    return done
