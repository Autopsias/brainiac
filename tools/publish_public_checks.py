"""The pre-publish phase family of `publish_public` — tag preflight, worktree tests, clean-room export, build, Windows CI (batch-2 drain).

Moved verbatim out of `publish_public`; every parent-surface collaborator
(`_run`, `_need`, `PublishError`, …) resolves through the parent module at CALL
time, so a test that monkeypatches one on `publish_public` keeps governing this
code exactly as before.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]  # ty: ignore[unresolved-import]
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools import publish_public as _pp  # noqa: E402


def pytest_failure_summary(stdout: str, *, max_names: int = 40) -> str:
    """Every FAILED name plus the count line. The old version printed the last 3
    lines, which on a 4-failure run named only 2 of them -- the hidden pair sent
    the operator diagnosing the wrong test. Names first, count last.

    Pass stdout AND stderr. pytest writes a startup failure -- an unrecognised
    argument, a collection error, a missing plugin -- to STDERR, so a summary
    built from stdout alone came back EMPTY and the phase reported "test suite
    failed in the tag worktree:" with nothing after the colon (measured on the
    v0.20.23 dry run). An empty failure report is a report that cannot inform.
    """
    lines = stdout.strip().splitlines()
    failed = [ln for ln in lines if ln.startswith("FAILED ")]
    counts = [ln for ln in lines if re.search(r"\d+ (failed|passed|error)", ln)]
    out = failed[:max_names]
    if len(failed) > max_names:
        out.append(f"... and {len(failed) - max_names} more FAILED lines")
    if counts:
        out.append(counts[-1])
    return ("\n".join(out) or "\n".join(lines[-3:])
            or "(pytest produced no output at all -- it did not start; "
               "check the invocation and the interpreter's plugins)")


#: `quant-tools` is the ONE group a release interpreter may lack. It carries
#: `onnx`, a model-conversion tool nothing in the suite imports — and the
#: reference environment that produces a green suite (this repo's `.venv`)
#: does not have it. Demanding it would refuse the very interpreter that
#: works. Every other group is required: a release is the one run where you
#: want the complete declared environment.
_RELEASE_ENV_EXEMPT_GROUPS = frozenset({"quant-tools"})


def assert_interpreter_can_run_the_suite(python: str) -> str:
    """Refuse an interpreter that cannot pass the suite, in about a second.

    Measured 2026-09-08: `python3 tools/publish_public.py` on the release
    host resolves to a bare Homebrew interpreter with 12 of the project's
    declared distributions missing. The suite ran for 26m43s and reported
    38 failed / 94 errors — every one of them a missing `mcp`, `pytesseract`
    or `onnxruntime`, none of them a defect in the code being released. The
    runbook and this file's own docstring both spell that command, so the
    trap is written down twice and costs half an hour each time.

    `suite_parallel_args` already probes this interpreter, but only for the
    two test ACCELERATORS, and it deliberately degrades rather than fails —
    correct for speed, wrong for an environment that cannot pass at all.

    Distributions are checked by NAME through `importlib.metadata`, never by
    importing them: a requirement name IS a distribution name, so nothing
    here needs a second table mapping `pytest-xdist` to `xdist` or `Pillow`
    to `PIL`. The list comes from pyproject, so it cannot drift.
    """
    groups = _release_env_groups()
    probe = (
        "import sys\n"
        "from importlib.metadata import PackageNotFoundError, distribution\n"
        "missing = []\n"
        "for name in sys.argv[1:]:\n"
        "    try:\n"
        "        distribution(name)\n"
        "    except PackageNotFoundError:\n"
        "        missing.append(name)\n"
        "print(' '.join(missing))\n")
    wanted = sorted({name for names in groups.values() for name in names})
    proc = _pp._run([python, "-c", probe, *wanted])
    if proc.returncode != 0:
        # The interpreter cannot even run the probe. Do not guess why.
        raise _pp.PublishError(
            f"{python} could not run the environment probe: "
            f"{(proc.stderr or proc.stdout).strip()[:300]}")
    missing = proc.stdout.split()
    if not missing:
        return f"release interpreter {python}: every declared distribution present"
    where = {name: group for group, names in groups.items() for name in names}
    # `.get`, not `[]`: the probe's stdout is whatever that interpreter
    # printed, and a name we did not ask about must be REPORTED, never a
    # KeyError inside the code whose whole job is to explain a bad
    # interpreter.
    listed = ", ".join(f"{n} ({where.get(n, 'unrecognised output')})"
                       for n in missing)
    raise _pp.PublishError(
        f"the interpreter running this pipeline cannot pass the suite — "
        f"{python} is missing {len(missing)} declared distribution(s): {listed}\n"
        f"  The test phase would run for ~27 minutes and fail on imports, not "
        f"on the code being released.\n"
        f"  Fix: re-run this pipeline with the project's own environment, e.g. "
        f"`.venv/bin/python tools/publish_public.py ...`, or install into this "
        f"one with `{python} -m pip install -e '.[{','.join(sorted(groups))}]'`.")


def _release_env_groups() -> dict[str, list[str]]:
    """`{extra: [distribution names]}` from pyproject, exempt groups dropped.

    The requirement name is everything before the first version specifier,
    marker or extras bracket — parsed here rather than with `packaging`,
    which a release interpreter is not guaranteed to carry (and this guard
    exists precisely to run on an interpreter that carries little).
    """
    with open(_pp.REPO_ROOT / "pyproject.toml", "rb") as fh:
        data = tomllib.load(fh)
    out: dict[str, list[str]] = {}
    optional = data.get("project", {}).get("optional-dependencies", {})
    for group, reqs in optional.items():
        if group in _RELEASE_ENV_EXEMPT_GROUPS:
            continue
        names = []
        for raw in reqs:
            name = re.split(r"[\s<>=!~;\[]", raw.strip(), maxsplit=1)[0]
            if name:
                names.append(name)
        if names:
            out[group] = names
    return out


def suite_parallel_args(python: str) -> tuple[list[str], str]:
    """The parallel flags for THIS interpreter, or none plus the reason.

    AGENTS.md §8's parallel form needs pytest-xdist and pytest-timeout, which
    live in the `dev` extra. The pipeline runs under whichever interpreter has
    pytest+build+twine, and on this host that is `~/.brainiac/venv` -- which
    carries bare pytest. So the parallel invocation added in ae6efb1 aborted
    the phase in 3 seconds with `unrecognized arguments: -n --dist --timeout`,
    and had been broken in the SHIPPING context since it landed, because no
    release ran in between to exercise it.

    Degrade, never hard-fail: a missing test accelerator must not block a
    release. But say so in the phase summary -- silently running sequentially
    is a 12-minute regression wearing a pass.
    """
    if _pp._run([python, "-c", "import xdist, pytest_timeout"]).returncode != 0:
        return [], (f"SEQUENTIALLY -- {python} has no pytest-xdist/pytest-timeout; "
                    f"`{python} -m pip install -e '.[dev]'` halves this phase")
    return (["-n", "8", "--dist", "loadfile", "--timeout", "300"],
            "in parallel (-n 8 --dist loadfile, AGENTS.md §8)")


# The canonical parallel suite invocation (AGENTS.md §8). `--dist loadfile`
# keeps every test in one FILE on one worker, which is what makes the parallel
# run stable — the fcntl lock tests, the autouse env isolation and the node
# suite all assume file-local ordering. Empty now that COS corpus tests live in
# `brainiac-cos`.
SUITE_DESELECT: str = ""


SUITE_CACHE = Path(__file__).resolve().parents[1] / "_evidence" / "releases" / ".suite-pass.json"


def _suite_cache_read(sha: str) -> str | None:
    try:
        return json.loads(SUITE_CACHE.read_text(encoding="utf-8")).get(sha)
    except (OSError, ValueError, AttributeError):
        return None


def _suite_cache_write(sha: str, summary: str) -> None:
    try:
        data = json.loads(SUITE_CACHE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[sha] = summary
    # Keep the file small; a release only ever reads its own sha.
    for old in list(data)[:-20]:
        data.pop(old)
    SUITE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    SUITE_CACHE.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


def worktree_sha(worktree: Path) -> str | None:
    """The commit the throwaway worktree is checked out at."""
    proc = _pp._run(["git", "rev-parse", "HEAD"], cwd=worktree)
    return proc.stdout.strip() if proc.returncode == 0 else None


def phase_tests(worktree: Path, *, reuse_pass_for_sha: str | None = None) -> str:
    """Run the suite in the tag worktree.

    ``reuse_pass_for_sha`` is set ONLY on a resume: an identical commit has an
    identical suite result, so re-running it costs 3-18 minutes to learn what a
    prior phase of the SAME release already proved. Keyed on the commit sha and
    never the tag name — a tag that moved (a fix cut after a failed run) has a
    different sha and re-runs, which is exactly the v0.20.22 case.
    """
    if reuse_pass_for_sha:
        cached = _suite_cache_read(reuse_pass_for_sha)
        if cached:
            return f"{cached} [reused: same commit {reuse_pass_for_sha[:9]} passed earlier this release]"
    parallel_args, mode = _pp.suite_parallel_args(sys.executable)
    deselect_args = ["--deselect", SUITE_DESELECT] if SUITE_DESELECT else []
    proc = _pp._run(
        [sys.executable, "-m", "pytest", "-q", *parallel_args, *deselect_args],
        cwd=worktree, timeout=3600)
    # stdout AND stderr: pytest reports a startup failure on stderr, and a
    # summary built from stdout alone came back blank (v0.20.23 dry run).
    summary = _pp.pytest_failure_summary(f"{proc.stdout}\n{proc.stderr}")
    if proc.returncode != 0:
        raise _pp.PublishError(
            f"test suite failed in the tag worktree (ran {mode}):\n{summary}")
    line = f"{summary.splitlines()[-1] if summary else 'passed'} — ran {mode}"
    sha = worktree_sha(worktree)
    if sha:
        _suite_cache_write(sha, line)
    return line


def _load_denylist_terms(denylist: Path) -> list[str]:
    terms = [ln for ln in denylist.read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    if not terms:
        raise _pp.PublishError(f"denylist {denylist} has no usable terms after stripping comments/blanks")
    return terms


def _scan_once(target: Path, pat: str) -> int:
    """One whole-word, case-insensitive fixed-string pass; returns hit count.
    Ripgrep preferred: BSD grep effectively hangs on multi-MB single-line
    JSON."""
    if shutil.which("rg"):
        proc = _pp._run(["rg", "-Foiw", "--hidden", "--no-ignore", "-f", pat, str(target)])
    else:
        proc = _pp._run(["grep", "-rFoiwI", "-f", pat, str(target)])
    return len([ln for ln in (proc.stdout or "").splitlines() if ln.strip()])


def _scan_tree(target: Path, terms: list[str]) -> int:
    """Direct hits PLUS hits that only appear once identifiers are split.

    Whole-word matching is the owner's ruling (2026-08-17) and it stays: ordinary
    English words like "artificial" and "tender" were firing as substrings and
    drowning the gate, and 267 terms remain precisely because that was fixed.

    But a word character INCLUDES the underscore, so `-w` treats
    `sensitive_project` as one word and never matches `sensitive` inside it
    (2026-08-25 Codex round). Slugs, filenames and generated symbols are exactly
    where a client name leaks, so a gate blind to them is not a gate. The second
    pass runs the SAME whole-word matcher over a boundary-split mirror of the
    tree, which is what `tools/publish_release.py` has done since 2026-08-21 —
    reused here rather than reimplemented, so the two scanners cannot disagree
    about what "contaminated" means. That is the whole reason this gap existed:
    the fix landed in one scanner and this pipeline calls the other.

    Ordinary English is unaffected — splitting on identifier boundaries does not
    make `tender` appear inside `tenderness`.
    """
    from tools.publish_release import _write_split_mirror

    with tempfile.NamedTemporaryFile("w", suffix=".denylist", delete=False,
                                     encoding="utf-8") as tf:
        tf.write("\n".join(terms) + "\n")
        pat = tf.name
    try:
        direct = _scan_once(target, pat)
        with tempfile.TemporaryDirectory(prefix="contamination-split-") as tmp:
            mirror = _write_split_mirror(target, Path(tmp))
            split_total = _scan_once(mirror, pat)
        return direct + max(0, split_total - direct)
    finally:
        Path(pat).unlink(missing_ok=True)


def scanner_self_test(terms: list[str], scan=_scan_tree) -> None:
    """Prove the scanner CAN fail before trusting any all-clear it produces.
    Plants a real denylist term in a scratch tree; the scan must find it.
    (The 0.16.0 contamination gate returned 0 for every release for months —
    a gate that cannot fail is indistinguishable from a gate that passes.)"""
    for shape, text in (
        ("bare word", f"planted {terms[0]} canary\n"),
        # The identifier canary is the second half, and it is the one that was
        # missing (2026-08-25). A canary that is only ever a bare word proves
        # the whole-word pass works and says NOTHING about the split pass — so
        # the split pass could have been broken, or absent, and this self-test
        # would still have gone green.
        ("inside an identifier", f"planted_{terms[0]}_canary = 1\n"),
    ):
        with tempfile.TemporaryDirectory(prefix="canary-") as d:
            (Path(d) / "canary.txt").write_text(text, encoding="utf-8")
            found = scan(Path(d), terms)
        if found < 1:
            raise _pp.PublishError(
                f"contamination scanner FAILED ITS SELF-TEST ({shape}): a "
                "planted denylist term was not detected — every all-clear it "
                "has produced is untrustworthy; fix the scanner before "
                "releasing anything")


def _no_cos_gate(checker: Path, args: list[str], cwd: Path, what: str) -> None:
    """Clean-room release gate: public exports/dists carry zero private/COS files.
    `check_cleanroom_dist.py` is the one judge; a missing checker fails too."""
    proc = _pp._run([sys.executable, str(checker), *args], cwd=cwd)
    if proc.returncode != 0:
        tail = "\n".join(f"{proc.stdout or ''}\n{proc.stderr or ''}".strip().splitlines()[-40:])
        raise _pp.PublishError(f"{what} failed clean-room check (exit {proc.returncode}) — "
                               f"hard gate, no override:\n{tail}")


def assert_dist_has_no_cos(export_dir: Path, artifacts: list[Path]) -> None:
    """The built wheel and sdist: no private COS path, import or runbook. Runs after
    the build AND again before the first upload, so a resumed run re-checks too."""
    _no_cos_gate(export_dir / "tools" / "check_cleanroom_dist.py",
                 ["--dist", *map(str, artifacts)], export_dir, "the built wheel/sdist")


def phase_export(worktree: Path, scratch: Path, denylist: Path) -> Path:
    """Clean-room export FROM THE TAG WORKTREE + contamination hard gate,
    with the scanner self-test run first."""
    export_dir = scratch / "export"
    _pp._need(_pp._run([sys.executable, str(worktree / "tools" / "export_cleanroom.py"),
                "--output", str(export_dir), "--repo-root", str(worktree)],
               cwd=worktree), "export_cleanroom.py")
    terms = _pp._load_denylist_terms(denylist)
    _pp.scanner_self_test(terms)
    hits = _pp._scan_tree(export_dir, terms)
    if hits:
        raise _pp.PublishError(
            f"contamination scan found {hits} hit(s) in the export tree — "
            f"hard gate, no override; scrub the tracked files and re-tag")
    _no_cos_gate(worktree / "tools" / "check_cleanroom_dist.py",
                 ["--export-dir", str(export_dir)], worktree, "the export tree")
    from tools.workspace_package import prepare
    try:
        prepare(export_dir, _pp.REPO_ROOT / "dist/workspace-releases")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise _pp.PublishError(f"Signed workspace release build failed: {exc}") from exc
    return export_dir


def phase_build(
    export_dir: Path,
    version: str,
    denylist: Path,
    *,
    source_date_epoch: int | None = None,
) -> list[Path]:
    """Build sdist+wheel FROM THE EXPORT (never the dev tree), then extract
    and scan the sdist — gate the artifact that ships, not its inputs.

    Prefer `uv build` (self-contained, and immune to the trap below); fall
    back to `python -m build`. NOTE the probe must not run from the repo
    root: this repo's `build/` OUTPUT DIRECTORY shadows the pypa `build`
    module there ("'build' is a package and cannot be directly executed"),
    which reads as build-not-installed when it is."""
    build_env = (
        {**os.environ, "SOURCE_DATE_EPOCH": str(source_date_epoch)}
        if source_date_epoch is not None else None
    )
    if shutil.which("uv"):
        _pp._need(_pp._run(["uv", "build"], cwd=export_dir, timeout=1200, env=build_env), "uv build")
    else:
        with tempfile.TemporaryDirectory(prefix="probe-") as neutral:
            if _pp._run([sys.executable, "-m", "build", "--version"],
                    cwd=Path(neutral)).returncode != 0:
                raise _pp.PublishError(
                    "neither uv nor the 'build' package is available — install one "
                    "in YOUR env (python3 -m pip install --upgrade build twine), "
                    "never this repo's")
        _pp._need(_pp._run([sys.executable, "-m", "build"], cwd=export_dir, timeout=1200, env=build_env),
              "python -m build")
    dist = export_dir / "dist"
    artifacts = sorted(dist.glob(f"brainiac_cli-{version}*"))
    wheels = [p for p in artifacts if p.suffix == ".whl"]
    sdists = [p for p in artifacts if p.name.endswith(".tar.gz")]
    if not wheels or not sdists:
        built = [p.name for p in dist.glob("*")]
        raise _pp.PublishError(
            f"expected brainiac_cli-{version} wheel + sdist, found: {built} — "
            f"version skew between tag and build")
    if source_date_epoch is not None:
        from tools.release_artifacts import canonicalize_tar_gz, canonicalize_wheel
        for wheel in wheels:
            canonicalize_wheel(wheel, source_date_epoch)
        for sdist in sdists:
            canonicalize_tar_gz(sdist, source_date_epoch)
    terms = _pp._load_denylist_terms(denylist)
    with tempfile.TemporaryDirectory(prefix="sdist-scan-") as d:
        with tarfile.open(sdists[0]) as tar:
            tar.extractall(d, filter="data")
        hits = _pp._scan_tree(Path(d), terms)
    if hits:
        raise _pp.PublishError(
            f"contamination scan found {hits} hit(s) INSIDE the built sdist — "
            f"the tree scan missed something the artifact carries; hard gate")
    _pp.assert_dist_has_no_cos(export_dir, artifacts)
    if (export_dir / "src/brain/_support/workspace_release.py").is_file():
        from tools.workspace_package import verify_wheel
        try:
            for wheel in wheels:
                verify_wheel(wheel, export_dir, version)
        except (KeyError, ValueError, OSError) as exc:
            raise _pp.PublishError(f"Wheel failed workspace verification: {exc}") from exc
    return artifacts


def phase_windows_ci(accept_reason: str | None) -> str:
    """The only automated Windows signal lives on the public repo's
    distribution-matrix workflow — and its failures land on dependabot
    branches where they read as noise (that is how the fcntl blocker sat red
    for six days while 0.19.11 shipped). Read the latest run on ANY branch.

    Caveat the gate cannot close: GitHub runners use pwsh 7, so the
    PowerShell-5.1 encoding class never reproduces there — that class is
    guarded by tests/test_windows_portability.py instead."""
    proc = _pp._run(["gh", "api",
                 f"repos/{_pp.PUBLIC_REPO}/actions/workflows/{_pp.DIST_MATRIX_WORKFLOW}/runs?per_page=1"])
    if proc.returncode != 0:
        if accept_reason:
            return f"UNREACHABLE, explicitly accepted: {accept_reason}"
        raise _pp.PublishError(
            "cannot read the distribution-matrix workflow (gh api failed) — "
            "pass --accept-windows-ci '<reason>' to proceed without the signal")
    runs = json.loads(proc.stdout).get("workflow_runs", [])
    if not runs:
        if accept_reason:
            return f"NO RUNS, explicitly accepted: {accept_reason}"
        raise _pp.PublishError("distribution-matrix has no runs — pass --accept-windows-ci '<reason>'")
    latest = runs[0]
    # Any GitHub user can pick a fork-PR branch name; it lands in the consent
    # gate's "Verified so far" list and the evidence transcript, so keep it one
    # short line of plain path characters.
    branch = re.sub(r"[^A-Za-z0-9._/-]", "?", str(latest["head_branch"]))[:60]
    line = (f"{latest['conclusion']} on {branch} at {latest['created_at']}"
            f" ({latest['html_url']})")
    if latest["conclusion"] != "success":
        if accept_reason:
            return f"latest run {line} — explicitly accepted: {accept_reason}"
        raise _pp.PublishError(
            f"latest distribution-matrix run is {line}.\n"
            f"A red run on a dependabot branch is STILL a real Windows failure "
            f"(2026-07-23 lesson). Read the log; pass --accept-windows-ci "
            f"'<reason>' only if the failure is genuinely unrelated")
    return line


def public_alerts() -> str:
    """Open critical and high GitHub alerts of the public repo, for the approval card.

    Information, never a stop: `phase_known_vulnerabilities` reads what an install gets
    (`requirements.lock`), GitHub reads `uv.lock` too. v0.28.3 was approved without a
    word about a critical orjson alert that only GitHub showed."""
    proc = _pp._run(["gh", "api", "--paginate",
                     f"repos/{_pp.PUBLIC_REPO}/dependabot/alerts?state=open&severity=critical,high&per_page=100",
                     "-q", '.[] | [.dependency.package.name, .security_advisory.severity, '
                           '(.security_advisory.cve_id // .security_advisory.ghsa_id), '
                           '(.security_vulnerability.first_patched_version.identifier // "no fix")] | @tsv'])
    if proc.returncode != 0:
        return "could not read them, say so in the card"
    rows = sorted({line for line in proc.stdout.split("\n") if line.strip()})
    return "name them in the card: " + "; ".join(r.replace("\t", " ") for r in rows) if rows else "none"


def phase_known_vulnerabilities(lock: Path, accept_reason: str | None) -> str:
    """Stop when a pinned dependency has a known CVE that a newer version fixes.

    0.28.1 went public with a pypdf CVE the public `supply-chain` check had
    shown since 0.28.0, and needed a second release the same morning. A CVE
    with no fix cannot be acted on, so it is named for the card, not a stop."""
    # Fixed version, 7-day wait, no credentials in the environment: this runs
    # third-party code on the machine that holds the release keys.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
    proc = _pp._run(["uvx", "--no-config", "--exclude-newer", "7 days", "pip-audit==2.10.1", "--strict",
                     "-r", str(lock), "--no-deps", "--disable-pip", "-f", "json"], env=env)
    pins = {re.sub(r"[-_.]+", "-", n).lower() for n in re.findall(r"(?m)^([A-Za-z0-9._-]+)==", lock.read_text())}
    try:
        deps = json.loads(proc.stdout)["dependencies"]
        audited = {re.sub(r"[-_.]+", "-", d["name"]).lower() for d in deps if "skip_reason" not in d}
        found = [(f"{d['name']} {d['version']} {v['id']}", v.get("fix_versions") or [])
                 for d in deps for v in d["vulns"]]
    except (ValueError, KeyError, TypeError) as exc:
        raise _pp.PublishError(
            f"pip-audit gave no readable result for {lock.name}: {(proc.stderr or '').strip()[-300:]}") from exc
    if proc.returncode not in (0, 1) or not pins or pins - audited:
        raise _pp.PublishError(f"pip-audit did not check every package of {lock.name} (exit {proc.returncode}); "
                               f"missing: {', '.join(sorted(pins - audited)[:5]) or 'none'}")
    fixable = [f"{what} (fixed in {', '.join(fixes)})" for what, fixes in found if fixes]
    no_fix = "; ".join(what for what, fixes in found if not fixes)
    if fixable and not accept_reason:
        raise _pp.PublishError(
            "known vulnerabilities with a fix: " + "; ".join(fixable) + " — update the lock and re-tag, or pass "
            "--accept-known-vulnerability '<reason>' with the owner's yes")
    line = f"accepted: {'; '.join(fixable)} — {accept_reason}" if fixable else "none with a fix"
    return line + (f"; no fix exists yet, name it in the card: {no_fix}" if no_fix else "")
