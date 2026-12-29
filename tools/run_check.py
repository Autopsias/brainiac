#!/usr/bin/env python3
"""One proof command: ruff, the vault validator, then the fast test tier.

Stops at the first failure and names the step. Exit 75 means govrun reported
"machine busy" before admitting pytest (tests did not run); call this script
directly, not through make, to see 75 (GNU Make turns it into 2). Exit 2 with
"check: setup:" means no interpreter or ruff was found; nothing ran.

Settings (argument, then environment, then default):
  --python / CHECK_PY      interpreter  (this tree's .venv, else the primary
                           checkout's .venv, found through git's common dir)
  --ruff / CHECK_RUFF      ruff binary  (beside the interpreter, else PATH)
  --wait / CHECK_GOVRUN_WAIT  govrun --max-wait  (0 = wait forever)
  CHECK_SERIAL_LIMIT       seconds the serial fallback may run (3600)
Without govrun (~/.claude/scripts/govrun, or CHECK_GOVRUN) the tests run
serially in one process, bounded by CHECK_SERIAL_LIMIT; a run that hits the
limit fails with exit 124. A CHECK_GOVRUN that names a missing file is a setup
error, not a fallback.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GOVRUN = "~/.claude/scripts/govrun"
BUSY = 75
NO_TESTS = 5  # pytest: the selection is empty
SETUP = 2
TIMED_OUT = 124
BOOTSTRAP = ("python3 -m venv .venv && .venv/bin/pip install -e '.[dev,mcp,ocr,eval,embed]'"
             " (python3 must be 3.10 or later; macOS's /usr/bin/python3 is 3.9)")
# Staged paths that make the validator worth running.
VALIDATE_PREFIXES = ("vault/", "templates/", "tools/validate")
# Explicit guard controls in tests/test_egress_guard_paths.py that sit behind
# pytestmark = pytest.mark.slow and would otherwise be omitted by `-m "not slow"`.
GUARD_TESTS: tuple[str, ...] = (
    "tests/test_egress_guard_paths.py::test_a_command_naming_the_guards_own_control_files_is_refused[engine_pin]",
    "tests/test_egress_guard_paths.py::test_a_command_naming_the_guards_own_control_files_is_refused[session_dir]",
    "tests/test_egress_guard_paths.py::test_a_command_naming_the_guards_own_control_files_is_refused[registry]",
    "tests/test_egress_guard_paths.py::test_a_file_write_that_only_mentions_the_guards_directory_passes",
)


def _run(label: str, cmd: list[str], env: dict[str, str] | None = None) -> int:
    print(f"check: step {label}: {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=ROOT, env=env).returncode


class SetupError(Exception):
    """A tool the check needs is missing; nothing was run."""


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _explicit(kind: str, name: str) -> str:
    """A tool path given by the caller; a relative path is read from ROOT, where steps run."""
    path = ROOT / name  # an absolute name stays absolute
    if _executable(path):
        return str(path)
    if os.sep not in name and shutil.which(name):
        return name
    raise SetupError(f"{kind} {name} does not exist or is not executable")


def find_python(explicit: str | None) -> str:
    """The given interpreter, else this tree's .venv, else the primary checkout's."""
    if explicit:
        return _explicit("interpreter", explicit)
    candidates = [ROOT / ".venv" / "bin" / "python"]
    # A worktree shares one .git with its primary checkout; the .venv lives beside it.
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            cwd=ROOT, capture_output=True, text=True)
    if common.returncode == 0 and common.stdout.strip():
        primary = Path(common.stdout.strip()).parent / ".venv" / "bin" / "python"
        if primary != candidates[0]:
            candidates.append(primary)
    for c in candidates:
        if _executable(c):
            return str(c)
    raise SetupError("no development interpreter at " + " or ".join(map(str, candidates))
                     + f". Create one: {BOOTSTRAP}  (or pass PY=<python>)")


def find_ruff(explicit: str | None, py: str) -> str:
    if explicit:
        return _explicit("ruff", explicit)
    beside = Path(py).parent / "ruff"  # unresolved: a venv's python is a symlink out of it
    found = str(beside) if _executable(beside) else shutil.which("ruff")
    if not found:
        raise SetupError(f"no ruff beside {py} or on PATH. Install the dev extra: {BOOTSTRAP}")
    return found


def find_govrun() -> str | None:
    explicit = os.environ.get("CHECK_GOVRUN")
    path = Path(os.path.expanduser(explicit or GOVRUN))
    if _executable(path):
        return str(path)
    if explicit:
        raise SetupError(f"CHECK_GOVRUN={explicit} does not exist or is not executable")
    return None


def serial_limit() -> int:
    raw = os.environ.get("CHECK_SERIAL_LIMIT", "3600")
    if not raw.isdigit() or int(raw) == 0:
        raise SetupError(f"CHECK_SERIAL_LIMIT={raw!r} is not a whole number of seconds above 0")
    return int(raw)


def _resolve_test_targets(select: bool) -> list[str]:
    if not select:
        return ["tests"]
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import select_tests
    res = select_tests.select_tests(ROOT)
    if res.fallback:
        print(f"check: select fallback ({res.reason}); running full default test set", flush=True)
        return ["tests"]
    print(f"check: select {res.reason}", flush=True)
    return res.selected


def _tests(py: str, wait: str, select: bool = False) -> int:
    targets = _resolve_test_targets(select)
    govrun = find_govrun()
    if govrun is None:
        return _serial(py, serial_limit(), targets)
    with tempfile.TemporaryDirectory(prefix="check-govrun-") as d:
        return _govrun(govrun, py, wait, Path(d) / "acquired", targets)


def _serial_cmd(cmd: list[str], remaining: float, limit: int) -> int:
    print(f"check: step tests: {' '.join(cmd)}", flush=True)
    # Own process group, so the limit also stops pytest's children.
    proc = subprocess.Popen(cmd, cwd=ROOT, start_new_session=True)
    try:
        rc = proc.wait(timeout=max(0.001, remaining))
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        print(f"check: tests hit the {limit} s serial limit and were stopped")
        return TIMED_OUT
    except BaseException:  # Ctrl-C: the new session does not get it, so stop the group here
        os.killpg(proc.pid, signal.SIGKILL)
        raise
    return 1 if rc == BUSY else rc  # 75 here came from pytest: a failure, never "busy"


def _serial(py: str, limit: int, targets: list[str] | None = None) -> int:
    print(f"check: no govrun at {GOVRUN}; running tests serially, limit {limit} s", flush=True)
    deadline = time.monotonic() + limit
    test_targets = targets if targets is not None else ["tests"]
    commands = (
        [py, "-B", "-m", "pytest", "-m", "not slow", "--timeout", "300", "-q", *test_targets],
        [py, "-B", "-m", "pytest", "--timeout", "300", "-q", *GUARD_TESTS],
    )
    for cmd in commands:
        rc = _serial_cmd(cmd, deadline - time.monotonic(), limit)
        if rc:
            return rc
    return 0


def _govrun_cmd(govrun: str, py: str, wait: str, marker: Path, pytest_args: list[str]) -> int:
    marker.unlink(missing_ok=True)
    env = {**os.environ, "GOVRUN_ACQUIRED_FILE": str(marker)}
    # 3600: a busy Mac needs over 30 min, and govrun ends a job at 1200 s by default
    cmd = [govrun, "--max-wait", wait, "--max-run", "3600", "--", py, "-B", "-m", "pytest", *pytest_args]
    rc = _run("tests", cmd, env)
    if rc == BUSY:
        if marker.exists() and marker.stat().st_size:
            return 1  # admitted, so 75 came from pytest: a failure
        print("check: machine busy (govrun exit 75), tests did not run")
        return BUSY
    return rc


def _mac_files(targets: list[str]) -> list[str]:
    """The test files that name the mark: pytest needs 40 s to look through all of them."""
    names = targets if targets != ["tests"] else sorted(p.relative_to(ROOT).as_posix() for p in ROOT.glob("tests/test_*.py"))
    return [n for n in names if re.search(r"mark\.macos_host|mac_only", (ROOT / n).read_text(encoding="utf-8"))]


def _govrun(govrun: str, py: str, wait: str, marker: Path, targets: list[str] | None = None) -> int:
    test_targets = targets if targets is not None else ["tests"]
    calls = [
        # govrun may send this call to AWS, where Linux skips every macos_host test; they get a call that stays here
        ["-m", "not slow and not macos_host", "-n", "auto", "--dist", "loadfile", "--timeout", "300", "-q", *test_targets],
        ["--timeout", "300", "-q", *GUARD_TESTS],
    ]
    if mac_files := _mac_files(test_targets):
        calls.append(["-m", "macos_host and not slow", "--timeout", "300", "-q", *mac_files])
    for pytest_args in calls:
        rc = _govrun_cmd(govrun, py, wait, marker, pytest_args)
        if rc == NO_TESTS and test_targets != ["tests"]:
            continue  # a chosen file can hold only the tests of another call
        if rc:
            return rc
    return 0


def staged_validate(py: str) -> int:
    out = subprocess.run(["git", "diff", "--cached", "--no-renames", "--name-only", "-z"],
                         cwd=ROOT, capture_output=True, check=True).stdout
    paths = [p.decode() for p in out.split(b"\0") if p]
    if not any(p.startswith(VALIDATE_PREFIXES) for p in paths):
        print("check: validate skipped (no vault, template or validator path staged)")
        return 0
    return _run("validate", [py, "tools/validate.py", "vault"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--python", default=os.environ.get("CHECK_PY") or None)
    ap.add_argument("--ruff", default=os.environ.get("CHECK_RUFF") or None)
    ap.add_argument("--wait", default=os.environ.get("CHECK_GOVRUN_WAIT", "0"))
    ap.add_argument("--staged-validate", action="store_true",
                    help="pre-commit mode: validate only if a staged path needs it")
    ap.add_argument("--select", action="store_true",
                    help="opt-in commit-proof mode: run only tests affected by the change set")
    a = ap.parse_args(argv)
    try:
        a.python = find_python(a.python)
        if not a.staged_validate:
            a.ruff = find_ruff(a.ruff, a.python)
            if find_govrun() is None:  # bad settings fail before ruff runs, not after
                serial_limit()
    except SetupError as exc:
        print(f"check: setup: {exc}")
        return SETUP
    if a.staged_validate:
        return staged_validate(a.python)
    steps = (
        ("ruff", lambda: _run("ruff", [a.ruff, "check", "."])),
        ("validate", lambda: _run("validate", [a.python, "tools/validate.py", "vault"])),
        ("tests", lambda: _tests(a.python, a.wait, select=a.select)),
    )
    for name, fn in steps:
        rc = fn()
        if rc == BUSY and name == "tests":
            return BUSY  # _tests() returns BUSY only when govrun never admitted pytest
        if rc:
            print(f"check: FAILED at step {name} (exit {rc})")
            return 1 if rc == BUSY else rc
    print("check: all steps passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
