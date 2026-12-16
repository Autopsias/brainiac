"""Checks that must survive a wheel switch inside the hourly maintain process."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess


def _job_inputs(env: Path) -> dict[str, bytes]:
    """Only compare complete wheel layouts. A missing or ambiguous definition needs refresh."""
    roots = [*env.glob("lib/python*/site-packages/brain/_assets"),
             *env.glob("Lib/site-packages/brain/_assets")]
    if len(roots) != 1:
        return {}
    root = roots[0]
    files = [root / "routines/manifest.json", root / "scripts/register_tasks.py",
             root / "scripts/brain-brief.sh"]
    files.extend(f for f in (root / "scripts").iterdir()
                 if f.name.startswith(("install-brief-", "brain-brief-", "brain-synthesis", "brain_synthesis")))
    if not any(f.name.startswith("install-brief-") for f in files):
        return {}
    return {str(f.relative_to(env)): f.read_bytes() for f in files}


def same_job_inputs(snapshot: dict, home=None, jobs=None) -> bool:
    """Compare the kept wheel with the newly installed one before discarding the copy."""
    try:
        prior = _job_inputs(Path(snapshot["copy"]))
        current = _job_inputs(Path(snapshot["env_dir"]))
        if not prior or prior.keys() != current.keys():
            return False
        changed = [key for key in prior if prior[key] != current[key]]
        if not changed:
            return True
        # A registrar-only change cannot change a loaded command. Never
        # use hourly evidence to clear a pending weekly or template change.
        if len(changed) != 1 or not changed[0].endswith("/scripts/register_tasks.py") or not jobs:
            return False
        from .._support.launch_jobs import hourly_job_current
        vaults = jobs(home)
        return bool(vaults) and all(hourly_job_current(v, home) for v in vaults)
    except (OSError, KeyError, RuntimeError):
        return False


# The maintenance process keeps its locks. Run only the remaining steps in
# the selected installation, never a second maintain or another pip install.
_FINISH = """
import json, sys
from pathlib import Path
from brain import update
from brain._version import __version__
from brain.update.flow import _post_install
expected, source, home, claude_home, engine_only = json.load(sys.stdin)
if __version__ != expected:
    sys.exit("Unexpected installed engine version")
steps, report = _post_install(
    Path(source) if source else None, Path(home), Path(claude_home),
    update._default_runner, False, update, engine_only,
)
print(json.dumps([__version__, steps, report], default=str))
"""


def finish_in_installed_engine(refresh, engine_src, brainiac_home, claude_home, engine_only):
    """Use the interpreter that owns the verified wheel, even if the launcher differs."""
    expected = refresh["new_version"].split()[-1]
    args = [expected, engine_src, brainiac_home, claude_home, engine_only]
    try:
        proc = subprocess.run(
            [refresh["installed_python"], "-I", "-c", _FINISH],
            input=json.dumps(args, default=str), cwd=brainiac_home, check=True,
            text=True, capture_output=True, timeout=3600,
        )
        version, steps, report = json.loads(proc.stdout)
        if version == expected and isinstance(steps, dict) and "dist_rebuild" in steps:
            return steps, report
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        pass
    return {"dist_rebuild": {"ok": False, "detail": (
        "The installed engine could not finish staging and verification.")}}, None
