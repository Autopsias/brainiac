#!/usr/bin/env python3
"""Guarded end-to-end public release pipeline (runbook §7.6-§8 in one command).

    .venv/bin/python tools/publish_public.py v0.19.18 --denylist ~/brainiac-release-groundtruth.txt
    .venv/bin/python tools/publish_public.py v0.19.18 --denylist <path> --dry-run       # verify only, no gates
    .venv/bin/python tools/publish_public.py v0.19.18 --denylist <path> --from public-git  # resume after a partial run

Owner decision 2026-07-29 (amending the runbook's earlier "publishing is
never scripted" rule): the pipeline ORCHESTRATES the release, but every
irreversible act — TestPyPI upload, PyPI upload, public git push — stops at
an interactive gate that states what has been verified, what is about to
happen and why it cannot be undone, and proceeds only when the operator
types the exact version string. Automation composes the steps; the human
still performs each act.

npm is NOT one of those acts, and has not needed to be since v0.20.11: the
public repo's `npm-publish.yml` publishes `brainiac-install` over OIDC
trusted publishing when the tag lands, in ~25s, with no credential and with
a SLSA provenance attestation attached. This pipeline used to publish it by
hand FIRST — the phase ran before the tag push, so it always won the race
and the workflow found nothing to do. That cost an npm login that expires
every two hours (it broke the v0.20.22 run), and it shipped three releases
without provenance (0.20.19/0.20.21/0.20.22 read `publisher=autopsias,
provenance=none`; 0.20.11 reads `GitHub Actions` + slsa.dev/provenance/v1).
So the push publishes npm now, and `phase_post_verify` waits for it.
PyPI joined that path on 2026-08-25 for the same reason plus one more:
SLSA calls a laptop build Build L0, and PyPI only accepts a PEP 740
attestation from a Trusted Publisher, so a local twine upload could
never carry provenance at all.

Why this exists (measured, 2026-07-29): the manual chain shipped v0.19.17 to
PyPI WITHOUT the Windows fixes that were already committed — the tag was cut
one commit too early and nothing cross-checked tag content against intent.
The same day's post-mortem found two more latent classes: the clean-room
export copies file BODIES from the working tree (so a concurrent session's
uncommitted work would have shipped), and the only Windows CI signal had been
red for six days on dependabot branches where nobody read it.

Structural guarantees (not gate-dependent):
- Everything is built from a THROWAWAY WORKTREE at the tag. The dev repo's
  working tree — including any concurrent session's uncommitted work — cannot
  reach the artifact.
- The contamination scanner must first find a PLANTED canary (a real term
  from the operator's denylist injected into a scratch copy). A scanner that
  cannot fail is not allowed to pass anything (the 0.16.0 lesson: a blank
  denylist line silently zeroed every scan for twelve releases).
- The built sdist is extracted and scanned again — the artifact that ships,
  not just the tree it was built from.
- The public push happens from a FRESH CLONE of the public repo in a temp
  dir. This repo's `disabled-public-DO-NOT-PUSH` remote is never touched,
  never re-enabled, never pushed (ADR-0001 unchanged).
- No credential is ever read, written, or probed: twine/npm/git run in the
  operator's own authenticated sessions and prompt on their own.

Every phase appends to `_evidence/releases/publish-<version>.md` as it
completes, so an aborted run leaves a truthful partial transcript.

Wall clock (measured on v0.20.22, then addressed 2026-08-20 — ~90 min -> ~20):
- the suite runs PARALLEL here (`-n 8 --dist loadfile`, AGENTS.md §8): 12-18
  min sequential vs ~3:15 for an identical pass set;
- a RESUME does not re-run a suite that already passed at the same COMMIT
  (never the same tag name — v0.20.22's tag moved after a test-only fix);
- the Cowork VM ELF build (~12 min under qemu) starts in the BACKGROUND at
  phase 1 and is collected by the deploy phase, instead of blocking the
  version bump before the pipeline even began.
No gate was weakened to get there: the uploads still stop for consent, the
scanner still proves it can fail, and the deploy phase still hard-fails on a
stale stamp. Those cost seconds; the three above cost the hour.
"""
from __future__ import annotations

import datetime as _dt
import hashlib as hashlib
import json
import importlib
import os as os
import re
import shutil as shutil
import subprocess
import sys
import tarfile as tarfile
import tempfile as tempfile
import time as time
import urllib.parse  # noqa: F401
import zipfile as zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLIC_REMOTE_NAME = "disabled-public-DO-NOT-PUSH"  # fetch URL is the public repo; push URL is disabled and stays so
PUBLIC_REPO = "Autopsias/brainiac"                  # the gh-api slug; the push URL is read from the remote above
DIST_MATRIX_WORKFLOW = "distribution-matrix.yml"

PHASES = [
    "preflight", "worktree", "tests", "export", "build", "windows-ci",
    "testpypi", "public-git", "release-asset", "post-verify",
    "deploy",
]

# How long `phase_post_verify` waits for npm-publish.yml to put the bootstrap
# on the registry after the tag push. The workflow itself runs in ~25s; the
# rest is the registry's read-after-write lag and any queueing for a runner.
# Named, not inlined, so a test can shrink it — `_poll` sleeps on a wall-clock
# deadline, so a no-op sleep against an inlined 600 busy-spins for ten real
# minutes.
NPM_PUBLISH_WAIT_SECONDS = 600

# Same shape for PyPI, which joined the tag-push publish path on 2026-08-25 (the
# `pypi` phase was removed from PHASES above). Longer than npm's because this
# workflow BUILDS before it uploads -- two jobs and an artifact handoff, not a
# 25-second publish -- and PyPI's own read-after-write lag sits on top.
PYPI_PUBLISH_WAIT_SECONDS = 900


class PublishError(Exception):
    pass


class GateDeclined(Exception):
    pass


def _run(cmd: list[str], *, cwd: Path | None = None, interactive: bool = False,
         timeout: int | None = 1800,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Interactive=True hands the terminal to the child (twine/npm prompting
    for the operator's own credentials — this script never sees them)."""
    if interactive:
        return subprocess.run(cmd, cwd=cwd, timeout=timeout, env=env)
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout, env=env)


# `_run_pty` + `AUTH_URL_RE` lived here until 2026-08-20. They existed for ONE
# caller: npm's browser-authorization flow, which only appears on a TTY. The
# pipeline no longer publishes npm (the tag push does, from CI), so both went
# with the phase rather than sitting here looking load-bearing. If the workflow
# is ever broken, fix it and re-fire via `gh workflow run` so the §10
# pilot-approval and withdrawal gates still run — never bypass with a local
# `npm publish` (see docs/release-runbook.md §7.9).


def _need(proc: subprocess.CompletedProcess, what: str) -> subprocess.CompletedProcess:
    if proc.returncode != 0:
        out = getattr(proc, "stdout", "") or ""
        err = getattr(proc, "stderr", "") or ""
        raise PublishError(f"{what} failed (exit {proc.returncode})\n{out}\n{err}")
    return proc


# --------------------------------------------------------------------------
# evidence transcript — appended per phase so a crash leaves a partial record
# --------------------------------------------------------------------------

class Evidence:
    def __init__(self, version: str):
        self.path = REPO_ROOT / "_evidence" / "releases" / f"publish-{version}.md"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text(
                f"# Publish transcript — {version}\n\n"
                f"Started {_dt.datetime.now().astimezone().isoformat(timespec='seconds')} "
                f"by tools/publish_public.py. Appended per phase; an aborted run\n"
                f"leaves this record truthful and partial.\n\n", encoding="utf-8")

    def record(self, phase: str, status: str, detail: str = "") -> None:
        stamp = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
        body = f"## {phase} — {status}\n{stamp}\n"
        if detail:
            body += f"\n{detail.rstrip()}\n"
        with self.path.open("a", encoding="utf-8") as f:
            f.write(body + "\n")


# --------------------------------------------------------------------------
# the human gate
# --------------------------------------------------------------------------

def gate(version: str, act: str, why: str, verified: list[str], *,
         input_fn=input, dry_run: bool = False,
         confirmed: bool = False, consent_note: str | None = None) -> str:
    """Stop before an irreversible act. Two consent shapes, both deliberate:

    - Terminal run: the operator types the exact version string — a
      keystroke naming what ships, not a 'y'.
    - Harness run (`--confirm <act> --consent-note "..."`): the act was
      pre-authorized by the owner IN THE SAME SESSION (e.g. answering an
      AskUserQuestion decision card after reading the verified summary);
      the note recording who/how goes into the evidence transcript. A
      pre-authorization names ONE act — there is no --confirm-everything.

    Returns a one-line provenance string for the evidence transcript."""
    print(f"\n{'─' * 62}")
    print(f"GATE: {act}")
    print(f"  Why this gate exists: {why}")
    print("  Verified so far:")
    for item in verified:
        print(f"    - {item}")
    if dry_run:
        print("  (--dry-run: stopping here, nothing uploaded or pushed)")
        raise GateDeclined(f"dry-run stop before: {act}")
    if confirmed:
        print(f"  pre-authorized: {consent_note}")
        return f"pre-authorized — {consent_note}"
    if not sys.stdin.isatty():
        raise PublishError(
            f"gate '{act}' needs consent but there is no terminal to ask on — "
            f"either run interactively, or pass --confirm <act> with "
            f"--consent-note '<who authorized it and how>' after the owner "
            f"approved this specific act in-session")
    answer = input_fn(f"  Type the version to proceed [{version}], anything else aborts: ").strip()
    if answer != version:
        raise GateDeclined(f"operator declined at gate: {act} (typed {answer!r})")
    return "operator typed the version at the interactive gate"


# --------------------------------------------------------------------------
# phases
# --------------------------------------------------------------------------

def assert_signing_configured() -> str:
    """Refuse the run NOW if git cannot sign, instead of at the push.

    The push is ~20 minutes in and is the point of no return; a signing failure
    there leaves a built, tested, tagged release that cannot be published. This
    reads the same configuration git itself will use, so it cannot pass while
    the real signing fails.
    """
    key = _run(["git", "config", "--get", "user.signingkey"]).stdout.strip()
    if not key:
        raise PublishError(
            "release commits and tags are signed, and no signing key is "
            "configured. With a squashed export the tag is the only claim "
            "about a release's origin.\n"
            "  git config --global gpg.format ssh\n"
            "  git config --global user.signingkey ~/.ssh/<your-key>.pub\n"
            "then register that SAME public key at "
            "https://github.com/settings/keys as a SIGNING key (not an "
            "authentication key) — GitHub needs it listed separately, and "
            "that is the step that makes the tag show as Verified.")
    fmt = _run(["git", "config", "--get", "gpg.format"]).stdout.strip() or "openpgp"
    return f"signing configured ({fmt})"


def phase_preflight(tag: str, *, expect_published: bool | None = False) -> str:
    """Tag exists; tag name matches the pyproject version AT THE TAG; and the
    PyPI state matches what the run's starting phase implies.

    `expect_published` is deliberately tri-state, because "is this version
    supposed to be on PyPI already?" has three honest answers:

    * ``False`` — a fresh run. Publishing a version PyPI already serves would
      mean the tag's contents and the published artifact can differ silently.
    * ``None`` — a resume INTO the upload phases (`--from testpypi` / `pypi`).
      The upload may or may not have gone through before the run died; twine
      runs with ``--skip-existing``, so either state is fine and neither is
      evidence of a problem.
    * ``True`` — a resume PAST the push (`--from release-asset` /
      `post-verify`). Here the version being absent is the anomaly: the tag is
      already out, so both indexes should have been published by it.

    A single boolean got this wrong in both directions: it dead-ended every
    post-upload resume on the already-published guard, and then dead-ended a
    resume into the uploads for the opposite reason.

    The pivot moved on 2026-08-25. It used to be the `pypi` phase, which this
    script owned; now the tag push publishes, so the pivot is `public-git` —
    resuming AT it means the push may or may not have happened already, and
    either PyPI state is fine.
    """
    # FIRST, because it costs ~1s and the phase it protects costs ~27
    # minutes. `phase_tests` runs the suite under THIS interpreter
    # (`sys.executable`), so an interpreter without the project's declared
    # environment fails on imports long after anything could be learned.
    assert_interpreter_can_run_the_suite(sys.executable)
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise PublishError(f"tag must look like vX.Y.Z, got {tag!r}")
    version = tag[1:]
    _need(_run(["git", "rev-parse", "--verify", f"refs/tags/{tag}"], cwd=REPO_ROOT),
          f"tag {tag} not found locally")
    show = _need(_run(["git", "show", f"{tag}:pyproject.toml"], cwd=REPO_ROOT),
                 f"pyproject.toml missing at {tag}")
    m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', show.stdout)
    tagged_version = m.group(1) if m else None
    if tagged_version != version:
        # THE 0.19.17 failure class: the tag and the code it points at disagree.
        raise PublishError(
            f"tag {tag} points at a commit whose pyproject version is "
            f"{tagged_version!r} — the tag was cut on the wrong commit")
    # PyPI monotonicity — query the public JSON API (read-only, no auth).
    proc = _run(["curl", "-fsS", "--max-time", "30",
                 "https://pypi.org/pypi/brainiac-cli/json"])
    if proc.returncode == 0:
        data = json.loads(proc.stdout)
        released = set(data.get("releases", {}))
        latest = data["info"]["version"]
        if expect_published is None:
            state = "already serves" if version in released else "does not yet serve"
            return (f"tag/version consistent; PyPI {state} {version} "
                    f"(resume into the upload phases — either state is fine)")
        if expect_published:
            if version not in released:
                raise PublishError(
                    f"resuming past the pypi phase, but PyPI does not serve {version} — "
                    f"do not skip an upload that never happened")
            return f"tag/version consistent; PyPI already serves {version} (resume past upload)"
        if version in released:
            raise PublishError(
                f"{version} is already on PyPI — uploads are permanent per "
                f"version; cut a new patch instead of re-publishing")
        def _key(v: str) -> tuple[int, ...]:
            return tuple(int(x) for x in v.split(".")[:3] if x.isdigit())
        if _key(version) <= _key(latest):
            raise PublishError(
                f"{version} is not above PyPI's current latest {latest} — "
                f"publishing it would not become the default install")
        return f"tag/version consistent; PyPI latest {latest}, {version} is new and above it"
    return "tag/version consistent; PyPI unreachable (offline?) — monotonicity NOT verified"


def _elf_stamp_versions() -> dict[str, str]:
    """`{arch: version}` for every `dist/brain-linux-*.version` sidecar."""
    out: dict[str, str] = {}
    for stamp in sorted((REPO_ROOT / "dist").glob("brain-linux-*.version")):
        try:
            out[stamp.stem] = stamp.read_text(encoding="utf-8").strip()
        except OSError:
            out[stamp.stem] = "(unreadable)"
    return out


def start_vm_elf_build(version: str) -> "subprocess.Popen | None":
    """Start the Cowork VM ELF build in the BACKGROUND, or None if not needed.

    The emulated x86_64 arch takes ~12 minutes and shares nothing with the
    tests, the export, the scans or the uploads — run serially it was a pure
    12-minute addition to every release. Started here, it overlaps the whole
    pipeline and is usually finished before `phase_local_deploy` asks for it.

    Returns None when the stamps already match: a rebuild that would produce
    the bytes already on disk is the one case worth skipping outright.
    """
    stamps = _elf_stamp_versions()
    if stamps and all(v == version for v in stamps.values()):
        return None
    try:
        return subprocess.Popen(
            ["bash", str(REPO_ROOT / "tools" / "build_brain_binary_linux.sh")],
            cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True)
    except OSError:
        # Docker missing entirely — deploy's stamp check is the hard gate, so
        # fail there with the real diagnosis rather than guessing here.
        return None


def _marketplace_checkout() -> "Path | None":  # the tree `brain update`'s closing doctor scores
    try:
        from brain.doctor.context import marketplace_install_location
    except ImportError:  # an installed engine with the flat layout (0.22.1 and older)
        marketplace_install_location = importlib.import_module("brain.doctor_context").marketplace_install_location
    return marketplace_install_location(Path.home() / ".claude")


def phase_local_deploy(version: str, elf_build: "subprocess.Popen | None" = None) -> str:
    """Publishing is not deploying — this phase closes the gap between them.

    v0.20.20 and v0.20.21 both shipped while this host kept staging 0.20.19
    into every Cowork workspace: the pipeline ended at "published", the Linux
    ELF rebuild was a separate script whose failure `release.py` downgrades to
    a warning, and `brain update` was a third step nobody owns. Three manual
    steps, two of them silently skippable, is how a release leaves the
    operator's own machine behind.

    So the LAST phase of a release is the local deploy:

      1. the VM ELF stamps must match the released version — rebuilt here if
         they lag (the emulated arch takes 10-15 min; that is the cost of not
         shipping a stale engine to the sandbox), and a build that still does
         not produce matching stamps FAILS the phase instead of warning;
      2. `brain update` re-stages every registered workspace (engine venv,
         plugin stores, skill bundles, ELFs) and verifies with its own doctor;
      3. whatever `brain update` cannot reach (the Desktop/Cowork plugin
         store has no external CLI) is REPORTED as the residual human step,
         never dropped.

    Skippable like every phase (`--from`/resume semantics unchanged); the
    session-start `staging:stale` alert (src/brain/alerts/__init__.py) is the backstop
    for a run that stops before reaching it.
    """
    if elf_build is not None:
        # Started back at the pipeline's first phase; by now it has usually
        # finished. Its failure is not the verdict — the stamp check below is —
        # but its output is the only diagnosis if the stamps are wrong.
        out, _ = elf_build.communicate(timeout=3600)
        if elf_build.returncode != 0:
            raise PublishError(
                "the background VM ELF build failed (exit "
                f"{elf_build.returncode}); a Cowork session bootstrapped from "
                f"these would silently run the old engine:\n{(out or '')[-1500:]}")
    stamps = _elf_stamp_versions()
    if not stamps or any(v != version for v in stamps.values()):
        _need(_run(["bash", str(REPO_ROOT / "tools" / "build_brain_binary_linux.sh")],
                   cwd=REPO_ROOT, timeout=3600),
              "VM ELF rebuild (tools/build_brain_binary_linux.sh)")
        stamps = _elf_stamp_versions()
        wrong = {k: v for k, v in stamps.items() if v != version}
        if not stamps or wrong:
            raise PublishError(
                f"VM ELF stamps still disagree with {version} after a rebuild: "
                f"{wrong or 'no stamps found'} — a Cowork session bootstrapped "
                f"from these would silently run the old engine")
    # The exit code is NOT the verdict: `brain update` exits 1 whenever its
    # closing doctor has ANY stale row, including vault-health findings
    # (audit drift, invariants watchdog) that no deploy can or should fix —
    # the v0.20.22 run deployed every surface and still exited 1 on two such
    # rows. The verdict is the staging-surface check on the JSON below.
    # Name the release tree: `brain update` otherwise resolves the checkout its
    # interpreter imports from, and a release run from a worktree then staged
    # the main checkout's stale dist/ ELFs (v0.20.50 deployed 0.20.49).
    # The closing doctor reads the MARKETPLACE checkout's dist/COMPAT: package it too (v0.20.51).
    market = _marketplace_checkout()
    packager = market / "tools" / "package_clients.py" if market else None
    if packager and packager.is_file() and market.resolve() != REPO_ROOT.resolve():
        _need(_run([sys.executable, str(packager)], cwd=market, timeout=600), f"packaging {market}")
    # 3600: `brain update` first waits (up to 30 min) for an hourly auto-update.
    proc = _run([sys.executable, "-m", "brain", "update", "--json"],
                cwd=REPO_ROOT, timeout=3600,
                env={**os.environ, "BRAINIAC_ENGINE_SRC": str(REPO_ROOT)})
    tail = proc.stdout[proc.stdout.index("{"):] if "{" in proc.stdout else ""
    try:
        report = json.loads(tail) if tail else None
    except ValueError:
        report = None
    if not isinstance(report, dict):
        # No JSON is not clean — an update that crashed before reporting must
        # never pass on empty input.
        raise PublishError(
            f"brain update produced no parseable JSON (exit {proc.returncode}):\n"
            f"{(proc.stdout or '')[-800:]}\n{(proc.stderr or '')[-400:]}")
    if "before_after_rendered" not in report:
        # An update that stops early (e.g. a failed plugin step) never
        # re-stages the workspaces and writes no table — so the stale-line
        # scan below found nothing and v0.20.39 "deployed" 0.20.38.
        raise PublishError(
            "brain update stopped before re-staging the workspaces: "
            f"{str(report.get('notes') or 'no before/after table')[:800]}")
    residual = [str(s) for s in report.get("residual_human_steps") or []]
    # `ok: False` with ONLY residual human steps is the expected end state —
    # the Desktop store always needs the owner. Any OTHER stale surface means
    # the deploy did not take.
    rendered = str(report.get("before_after_rendered") or "")
    stale = [ln.strip() for ln in rendered.splitlines()
             if "!= SSOT" in ln.split("->")[-1]
             and "plugin store" not in ln.lower()]
    if stale:
        raise PublishError(
            "brain update left non-plugin-store surfaces stale:\n  "
            + "\n  ".join(s[:160] for s in stale))
    lines = [f"ELF stamps {', '.join(f'{k}={v}' for k, v in sorted(stamps.items()))}",
             "brain update: workspaces, skills and binaries staged at "
             f"{version}"]
    lines += [f"RESIDUAL (owner): {s}" for s in residual]
    return "\n".join(lines)


def phase_worktree(tag: str, scratch: Path) -> Path:
    """A throwaway worktree at the tag: the ONLY tree anything downstream
    reads. Structurally excludes the dev repo's (possibly dirty) working tree."""
    wt = scratch / "worktree"
    _need(_run(["git", "worktree", "add", "--detach", str(wt), tag], cwd=REPO_ROOT),
          "worktree add")
    status = _need(_run(["git", "status", "--porcelain"], cwd=wt), "worktree status")
    if status.stdout.strip():
        raise PublishError(f"fresh worktree at {tag} is not clean:\n{status.stdout}")
    return wt


def read_pilot_approval_epoch(export_dir: Path, approval_path: Path | None = None) -> int | None:
    """Read source_date_epoch from the pilot approval JSON before build so canonicalization runs before signing."""
    from tools.release_withdrawal import PromotionError, parse_strict_json

    resolved = approval_path or (export_dir / PILOT_APPROVAL_REL)
    if not resolved.is_file():
        return None
    try:
        doc = parse_strict_json(resolved.read_bytes())
    except (OSError, PromotionError):
        return None
    epoch = doc.get("source_date_epoch")
    return epoch if type(epoch) is int and epoch >= 315532800 else None


def _require_regular_file(path: Path, message: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise PublishError(message)


def _verify_existing_dependency_binding(export_dir: Path, version: str, artifacts: list[Path] | None) -> None:
    """Confirm canonicalization never drifted from an already-signed dependency release binding."""
    wheels = [item for item in (artifacts or ()) if item.suffix == ".whl"]
    if not wheels:
        return
    from tools.check_dependency_updates import (
        BINDING_FILENAME,
        BINDING_PUBKEY_FILENAME,
        MANIFEST_FILENAME,
        ManifestError,
        verify_release_binding,
    )

    binding_path = export_dir.parent / BINDING_FILENAME
    if not binding_path.exists() and not binding_path.is_symlink():
        return
    _require_regular_file(binding_path, f"dependency release binding is not a regular file: {binding_path}")
    dep_manifest = export_dir / "src" / "brain" / "_assets" / MANIFEST_FILENAME
    _require_regular_file(dep_manifest, f"dependency release binding exists without regular manifest: {dep_manifest}")
    pub_path = export_dir.parent / BINDING_PUBKEY_FILENAME
    _require_regular_file(
        pub_path,
        f"missing trusted dependency release binding public key ({BINDING_PUBKEY_FILENAME}); "
        "refusing to self-verify using the key embedded in the binding",
    )
    try:
        binding = json.loads(binding_path.read_text(encoding="utf-8"))
        dep_record = json.loads(dep_manifest.read_text(encoding="utf-8"))
        trusted_pub = pub_path.read_text(encoding="utf-8").strip()
        if not trusted_pub:
            raise PublishError(f"empty trusted dependency release binding public key: {pub_path}")
        verify_release_binding(
            binding, wheels[0], dep_record, version, trusted_public_key=trusted_pub,
        )
    except (OSError, ValueError, ManifestError) as exc:
        raise PublishError(f"wheel dependency release binding mismatch: {exc}") from exc


def _collect_publish_withdrawals(export_dir: Path, withdrawal_path: Path | None) -> tuple[list[dict], list[dict]]:
    from tools.release_artifacts import WITHDRAWAL_DECISION_REL
    from tools.release_withdrawal import (
        PromotionError, parse_json_env_or_path, parse_strict_json, resolve_env_or_arg,
    )

    exp_real = export_dir.resolve()
    repo_real = Path(__file__).resolve().parent.parent
    independent: list[dict] = []
    if withdrawal_path is not None:
        w_real = withdrawal_path.resolve()
        if w_real.is_relative_to(exp_real) or w_real.is_relative_to(repo_real):
            raise PromotionError("withdrawal decision must live outside candidate export_dir and repository")
        if not withdrawal_path.is_file():
            raise PromotionError(f"withdrawal decision file missing: {withdrawal_path}")
        independent.append(parse_strict_json(withdrawal_path.read_bytes()))
    env_wdr = resolve_env_or_arg(None, RELEASE_WITHDRAWAL_DECISION_ENV)
    if env_wdr:
        if not env_wdr.startswith("{"):
            e_real = Path(env_wdr).expanduser().resolve()
            if e_real.is_relative_to(exp_real) or e_real.is_relative_to(repo_real):
                raise PromotionError(f"${RELEASE_WITHDRAWAL_DECISION_ENV} must live outside candidate export_dir and repository")
        independent.append(parse_json_env_or_path(env_wdr))
    deny_only: list[dict] = []
    embedded = export_dir / WITHDRAWAL_DECISION_REL
    if embedded.is_file():
        deny_only.append(parse_strict_json(embedded.read_bytes()))
    return independent, deny_only


def assert_pilot_approval(
    export_dir: Path,
    version: str,
    *,
    artifacts: list[Path] | None = None,
    npm_tarball: Path | None = None,
    approval_path: Path | None = None,
    approval_pubkey: str | None = None,
    withdrawal_pubkey: str | None = None,
    withdrawal_path: Path | None = None,
    check_export: bool = True,
) -> dict:
    """Read-only enforcement of authenticated, non-rehearsal pilot approval and tag-independent withdrawal."""
    from tools.release_artifacts import read_workspace_release_digests
    from tools.release_withdrawal import PromotionError, parse_strict_json, resolve_env_or_arg

    tag = f"v{version}"
    pub = resolve_env_or_arg(approval_pubkey, PILOT_APPROVAL_PUBKEY_ENV)
    if not pub:
        raise PublishError(
            f"pilot approval public key missing (pass --pilot-approval-pubkey or set ${PILOT_APPROVAL_PUBKEY_ENV})"
        )
    wdr_pub = resolve_env_or_arg(withdrawal_pubkey, RELEASE_WITHDRAWAL_PUBKEY_ENV)
    if not wdr_pub:
        raise PublishError(
            f"release withdrawal public key missing (pass --withdrawal-pubkey or set ${RELEASE_WITHDRAWAL_PUBKEY_ENV})"
        )
    resolved_approval = approval_path or (export_dir / PILOT_APPROVAL_REL)
    if not resolved_approval.is_file():
        raise PublishError(f"pilot approval file missing: {resolved_approval}")
    try:
        approval_doc = parse_strict_json(resolved_approval.read_bytes())
        dist_dir = artifacts[0].parent if artifacts else None
        independent_wdr, deny_only_wdr = _collect_publish_withdrawals(export_dir, withdrawal_path)
        verified = verify_pilot_approval(
            approval_doc,
            expected_tag=tag,
            trusted_approval_public_key=pub,
            repo_root=export_dir if check_export else None,
            dist_dir=dist_dir,
            npm_tarball=npm_tarball,
            withdrawal_public_key=wdr_pub,
            withdrawal_decisions=independent_wdr,
            deny_only_withdrawals=None if check_export else deny_only_wdr,
            require_withdrawal_check=True,
            allow_rehearsal=False,
            strict_dist_dir=check_export,
        )
        if not check_export:
            ws_rel_sha, ws_arch_sha = read_workspace_release_digests(export_dir, version)
            arts = verified["artifacts"]
            if ws_rel_sha != arts["workspace_release_sha256"] or ws_arch_sha != arts["workspace_archive_sha256"]:
                raise PromotionError("workspace release metadata differs from pilot-approved digests")
    except PromotionError as exc:
        raise PublishError(f"pilot approval gate failed: {exc}") from exc
    _verify_existing_dependency_binding(export_dir, version, artifacts)
    return verified


# --------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------



sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.modules.setdefault("tools.publish_public", sys.modules[__name__])
sys.modules.setdefault("publish_public", sys.modules[__name__])
# batch-2 drain: the phase families moved to siblings; every name below is
# re-imported so its `publish_public` module path is unchanged, and each
# sibling resolves its collaborators through THIS module at call time — a
# monkeypatch on publish_public._run (etc.) keeps governing them.
from tools.publish_public_checks import (  # noqa: E402,F401
    _RELEASE_ENV_EXEMPT_GROUPS, _load_denylist_terms, _release_env_groups,
    _scan_tree, assert_dist_has_no_cos, assert_interpreter_can_run_the_suite, phase_build,
    phase_export, phase_known_vulnerabilities, phase_tests, phase_windows_ci, pytest_failure_summary,
    scanner_self_test, suite_parallel_args, worktree_sha)
from tools.publish_public_uploads import (  # noqa: E402,F401
    _clean_venv_check,
    _non_pypi_index, _poll, _throwaway_venv, build_mcpb, npm_pack_smoke,
    phase_post_verify, phase_public_git, phase_release_asset,
    phase_testpypi, sync_export_into_clone)
from tools.publish_public_verify import (  # noqa: E402
    _archive_content_diff as _archive_content_diff, _archive_members as _archive_members, verify_served_artifacts as verify_served_artifacts,
    wait_for_pypi as wait_for_pypi)
from tools.release_promotion import (  # noqa: E402,F401
    PILOT_APPROVAL_PUBKEY_ENV, PILOT_APPROVAL_REL, RELEASE_WITHDRAWAL_DECISION_ENV,
    RELEASE_WITHDRAWAL_PUBKEY_ENV, verify_pilot_approval)
from tools.publish_steps import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
