"""Orchestrate public release phases."""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from tools import publish_public as _source
from tools.publish_public import (
    assert_signing_configured,
    assert_pilot_approval,
    Evidence,
    GateDeclined,
    PHASES,
    PublishError,
    REPO_ROOT,
    _run,
    assert_dist_has_no_cos,
    gate,
    phase_build,
    phase_export,
    phase_known_vulnerabilities,
    phase_local_deploy,
    start_vm_elf_build,
    npm_pack_smoke,
    phase_post_verify,
    phase_preflight,
    phase_public_git,
    phase_release_asset,
    phase_testpypi,
    wait_for_pypi,
    phase_tests,
    phase_windows_ci,
    phase_worktree,
    read_pilot_approval_epoch,
    worktree_sha,
)

__doc__ = _source.__doc__


def _step(phase: str) -> str:
    """`[7/12]` for a phase, derived from PHASES.

    Hand-numbered before 2026-08-20, which is why dropping the npm phase would
    otherwise have silently misnumbered the six phases after it.
    """
    return f"[{PHASES.index(phase) + 1}/{len(PHASES)}]"


def _make_gate_fn(
    args: argparse.Namespace, version: str, ev: Evidence
) -> Callable[[str, str, str, list[str]], None]:
    def gate_fn(key: str, act: str, why: str, verified: list[str]) -> None:
        provenance = gate(version, act, why, verified, dry_run=args.dry_run,
                          confirmed=key in args.confirm,
                          consent_note=args.consent_note)
        ev.record(f"gate:{key}", "authorized", provenance)

    return gate_fn


def _check_skip_tests_allowed(
    args: argparse.Namespace, should_run: Callable[[str], bool]
) -> None:
    """Production pypi tag-pushes (public-git triggers pypi-publish.yml on
    the clean-room repo where private tests/ do not exist) must NEVER
    bypass the full private pytest suite."""
    if args.skip_tests and not args.dry_run and (
        should_run("public-git") or "pypi" in getattr(args, "confirm", ())
    ):
        raise PublishError(
            "--skip-tests is refused for production pypi tag-pushes "
            "(public-git triggers pypi-publish.yml); run the full private "
            "pytest suite instead"
        )


def _evaluate_acceptance(
    report_path: Path,
    receipts_dir: Path,
    *,
    shas: tuple[str, ...],
    require_package_sha256: str | None,
    package_file: Path | None,
    closure_path: Path,
    findings_register_path: Path,
    require_findings_register_sha256: str | None = None,
    review_history_paths: tuple[Path, ...] = (),
    aq_path: Path | None,
    worktree: Path | None,
) -> dict:
    """Evaluate strict acceptance against the tagged worktree when present."""
    if worktree is not None and (worktree / ".git").exists():
        checker = worktree / "tools" / "check_product_outcomes.py"
        if not checker.is_file():
            raise PublishError(
                f"tagged worktree {worktree} is missing tools/check_product_outcomes.py"
            )
        cmd = [
            sys.executable, "-B", str(checker), "--strict", "--json",
            "--report", str(report_path),
            "--receipts", str(receipts_dir),
            "--closure", str(closure_path),
            "--findings-register", str(findings_register_path),
            "--repo-root", str(worktree),
        ]
        for digest in shas:
            cmd += ["--sha256", digest]
        if require_package_sha256 is not None:
            cmd += ["--require-package-sha256", require_package_sha256]
        if package_file is not None:
            cmd += ["--package-file", str(package_file)]
        if require_findings_register_sha256 is not None:
            cmd += ["--require-findings-register-sha256", require_findings_register_sha256]
        for hist in review_history_paths:
            cmd += ["--review-history", str(hist)]
        if aq_path is not None:
            cmd += ["--answer-quality", str(aq_path)]
        proc = subprocess.run(cmd, cwd=worktree, capture_output=True, text=True)
        try:
            import json
            return json.loads(proc.stdout)
        except ValueError as exc:
            raise PublishError(
                f"tagged worktree acceptance checker failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[:300]}"
            ) from exc

    from tools import check_product_outcomes as cpo

    return cpo.evaluate(
        report_path,
        receipts_dir,
        strict=True,
        test_mode=False,
        sha256=shas,
        require_package_sha256=require_package_sha256,
        package_file=package_file,
        answer_quality_path=aq_path,
        closure_path=closure_path,
        findings_register_path=findings_register_path,
        require_findings_register_sha256=require_findings_register_sha256,
        review_history_paths=review_history_paths,
        pretrial=False,
        check_export=True,
        repo_root=worktree or REPO_ROOT,
    )


def _resolve_publish_package_binding(
    extra_sha: Sequence[str],
    artifacts: list[Path] | None,
    *,
    phase_label: str,
    dry_run: bool,
) -> tuple[tuple[str, ...], str | None, Path | None]:
    """Bind publication acceptance strictly to the built wheel (never union unrelated digests)."""
    import hashlib

    built_wheels = [
        (art, hashlib.sha256(art.read_bytes()).hexdigest())
        for art in (artifacts or ())
        if art.is_file() and art.suffix == ".whl"
    ]
    if phase_label in ("acceptance-upload", "acceptance-resume") and not dry_run:
        if len(built_wheels) != 1:
            raise PublishError(
                f"{phase_label} requires exactly one built wheel artifact to bind acceptance evidence "
                f"(found {len(built_wheels)})"
            )
    if built_wheels:
        if len(built_wheels) != 1:
            raise PublishError(f"expected one built wheel, found {len(built_wheels)}")
        built_path, built_sha = built_wheels[0]
        mismatched = [s for s in extra_sha if s != built_sha]
        if mismatched:
            raise PublishError(
                f"--acceptance-sha256 {mismatched} does not match built wheel digest {built_sha}"
            )
        return (built_sha,), built_sha, built_path
    uniq = tuple(dict.fromkeys(str(s) for s in extra_sha))
    if len(uniq) > 1:
        raise PublishError(f"multiple --acceptance-sha256 digests are not permitted: {uniq}")
    return uniq, (uniq[0] if uniq else None), None


def _check_acceptance_gate(
    args: argparse.Namespace,
    ev: Evidence,
    verified: list[str],
    *,
    artifacts: list[Path] | None = None,
    phase_label: str = "acceptance",
    worktree: Path | None = None,
) -> None:
    """Require complete strict product acceptance (exit 0) on every non-dry-run publish path.

    Covers initial, skipped (`--skip-tests`), and resumed (`--from ...`) runs.
    Incomplete evidence (exit 1 or exit 3 external-open) raises PublishError.
    """
    report_raw = getattr(args, "acceptance_report", None)
    receipts_raw = getattr(args, "acceptance_receipts", None)
    closure_raw = getattr(args, "acceptance_closure", None)
    register_raw = getattr(args, "acceptance_findings_register", None)
    register_sha = getattr(args, "acceptance_findings_register_sha256", None)
    review_hist = tuple(Path(p).resolve() for p in (getattr(args, "acceptance_review_history", None) or ()))
    aq_raw = getattr(args, "acceptance_answer_quality", None)
    extra_sha: list[str] = [str(s) for s in (getattr(args, "acceptance_sha256", None) or ())]
    dry_run = bool(getattr(args, "dry_run", False))
    waiver = (getattr(args, "acceptance_waiver", None) or "").strip()

    if not report_raw and not receipts_raw and not closure_raw and not register_raw:
        if dry_run:
            note = "NOT_CHECKED (dry-run only — incomplete acceptance cannot publish)"
            ev.record(phase_label, "NOT_CHECKED", note)
            verified.append(f"acceptance: {note}")
            return
        if waiver:
            note = f"WAIVED by owner: {waiver}"
            ev.record(phase_label, "WAIVED", note)
            verified.append(f"acceptance: {note}")
            return
        raise PublishError(
            "public release requires complete product acceptance (--acceptance-report, "
            "--acceptance-receipts, --acceptance-closure, and --acceptance-findings-register); "
            "incomplete or unverified acceptance cannot publish"
        )
    if not report_raw or not receipts_raw or not closure_raw or not register_raw:
        raise PublishError(
            "--acceptance-report, --acceptance-receipts, --acceptance-closure, and "
            "--acceptance-findings-register must all be supplied together"
        )

    shas, req_pkg, built_wheel = _resolve_publish_package_binding(
        extra_sha, artifacts, phase_label=phase_label, dry_run=dry_run,
    )
    verdict = _evaluate_acceptance(
        Path(report_raw).resolve(),
        Path(receipts_raw).resolve(),
        shas=shas,
        require_package_sha256=req_pkg,
        package_file=built_wheel,
        closure_path=Path(closure_raw).resolve(),
        findings_register_path=Path(register_raw).resolve(),
        require_findings_register_sha256=register_sha,
        review_history_paths=review_hist,
        aq_path=Path(aq_raw).resolve() if aq_raw else None,
        worktree=worktree,
    )
    code = int(verdict["exit_code"])
    if code != 0:
        n_fail = len(verdict["problems"])
        n_ext = len(verdict["open_external"])
        detail = "; ".join((verdict["problems"] + verdict["open_external"])[:5])
        ev.record(phase_label, "FAILED", f"exit {code} ({n_fail} failures, {n_ext} external open): {detail}")
        raise PublishError(
            f"product acceptance is incomplete (exit {code}: {n_fail} failures, "
            f"{n_ext} external open): {detail}"
        )
    summary = f"exit 0 (0 failures, 0 external open, {verdict['counts']['required_total']} receipts)"
    ev.record(phase_label, "OK", summary)
    verified.append(f"acceptance: {summary}")


def _run_initial_phases(
    args: argparse.Namespace,
    tag: str,
    denylist: Path,
    ev: Evidence,
    should_run: Callable[[str], bool],
    verified: list[str],
    scratch: Path,
) -> tuple[Path, Path, list[Path]]:
    _check_skip_tests_allowed(args, should_run)
    _check_acceptance_gate(args, ev, verified, phase_label="acceptance-preflight")
    # PyPI is published by the tag push now, so "has this version already been
    # published?" is keyed on the phase that PUSHES the tag, not on an upload
    # phase this script no longer owns. Resuming at or after `public-git` means
    # the tag may already be out and the version may already be live.
    if not should_run("public-git"):
        pypi_expectation: bool | None = True
    elif args.from_phase in ("testpypi", "public-git"):
        pypi_expectation = None
    else:
        pypi_expectation = False
    # Signing first: it costs milliseconds and it is the one preflight failure
    # that the operator must fix OUTSIDE this repo, so surface it before the
    # 11-minute suite rather than after.
    signing = assert_signing_configured()
    summary = f"{phase_preflight(tag, expect_published=pypi_expectation)}; {signing}"
    ev.record("preflight", "OK", summary)
    verified.append(summary)
    print(f"{_step('preflight')} preflight: {summary}")

    worktree = phase_worktree(tag, scratch)
    ev.record("worktree", "OK", str(worktree))
    verified.append(f"clean worktree at {tag}")
    print(f"{_step('worktree')} worktree: clean at {tag}")
    if should_run("public-git"):  # past the push there is nothing left to stop
        summary = phase_known_vulnerabilities(worktree / "requirements.lock", getattr(args, "accept_known_vulnerability", None))
        ev.record("known-vulnerabilities", "OK", summary)
        verified.append(f"known vulnerabilities: {summary}")
        print(f"{_step('worktree')} known vulnerabilities: {summary}")
    _check_acceptance_gate(args, ev, verified, phase_label="acceptance-worktree", worktree=worktree)

    if args.skip_tests:
        ev.record("tests", "SKIPPED",
                  "--skip-tests passed; operator asserts the suite ran for this tag")
        verified.append("tests: SKIPPED by operator flag")
        print(f"{_step('tests')} tests: SKIPPED (--skip-tests)")
    else:
        # On a resume the suite may already have passed at this exact commit
        # earlier in the same release; phase_tests reuses that only when the
        # sha matches, so a re-cut tag still re-runs.
        reuse = worktree_sha(worktree) if args.from_phase else None
        summary = phase_tests(worktree, reuse_pass_for_sha=reuse)
        ev.record("tests", "OK", summary)
        verified.append(f"suite: {summary}")
        print(f"{_step('tests')} tests: {summary}")

    export_dir = phase_export(worktree, scratch, denylist)
    ev.record("export", "OK", "0 hits; scanner self-test passed")
    verified.append("export contamination scan: 0 hits (scanner self-test passed)")
    print(f"{_step('export')} export + contamination gate: 0 hits (self-test passed)")

    approval_epoch = read_pilot_approval_epoch(export_dir, _optional_path(getattr(args, "pilot_approval", None)))
    artifacts = phase_build(
        export_dir, tag.removeprefix("v"), denylist, source_date_epoch=approval_epoch,
    )
    names = ", ".join(path.name for path in artifacts)
    ev.record("build", "OK", names)
    verified.append(f"built from export: {names}")
    print(f"{_step('build')} build from export: {names} (sdist re-scanned: 0 hits)")

    summary = phase_windows_ci(args.accept_windows_ci)
    ev.record("windows-ci", "OK", summary)
    verified.append(f"windows CI: {summary}")
    print(f"{_step('windows-ci')} windows CI signal: {summary}")
    return worktree, export_dir, artifacts


def _optional_path(raw: str | None) -> Path | None:
    return Path(raw).expanduser() if raw else None


def _approval_summary(verified_approval: dict, version: str) -> str:
    return (
        f"verified ed25519 approval for v{version} "
        f"(export={verified_approval['artifacts']['export_sha256'][:12]}, "
        f"wheel={verified_approval['artifacts']['wheel_sha256'][:12]})"
    )


def _run_upload_phases(
    args: argparse.Namespace,
    version: str,
    scratch: Path,
    ev: Evidence,
    should_run: Callable[[str], bool],
    verified: list[str],
    gate_fn: Callable[[str, str, str, list[str]], None],
    export_dir: Path,
    artifacts: list[Path],
    denylist: Path,
    *,
    worktree: Path | None = None,
) -> dict:
    # ADR 0013: re-judge the artifacts right before anything leaves this Mac, so
    # a resumed run (`--from`) can never upload a wheel the checker never saw.
    assert_dist_has_no_cos(export_dir, artifacts)
    if any(should_run(p) for p in ("testpypi", "public-git", "release-asset")):
        _check_acceptance_gate(
            args, ev, verified, artifacts=artifacts, phase_label="acceptance-upload", worktree=worktree
        )

    approval_path = _optional_path(getattr(args, "pilot_approval", None))
    approval_pubkey = getattr(args, "pilot_approval_pubkey", None)
    withdrawal_pubkey = getattr(args, "withdrawal_pubkey", None)
    withdrawal_path = _optional_path(getattr(args, "withdrawal_decision", None))
    approval_epoch = read_pilot_approval_epoch(export_dir, approval_path)

    npm_tarball: Path | None = None
    if should_run("public-git"):
        # Prove and canonicalize the npm tarball BEFORE pilot approval and BEFORE
        # any upload phase: the push fires npm-publish.yml, and npm versions are permanent.
        smoke = npm_pack_smoke(export_dir, version, scratch, source_date_epoch=approval_epoch)
        ev.record("npm-smoke", "OK", smoke)
        verified.append(f"npm bootstrap: {smoke}")
        print(f"{_step('public-git')} npm bootstrap (pack + smoke, not published): {smoke}")
        cand_tgz = scratch / "npm-pack" / f"brainiac-install-{version}.tgz"
        npm_tarball = cand_tgz if cand_tgz.is_file() else None

    def _verify_approval(*, check_export: bool = True) -> dict:
        return assert_pilot_approval(
            export_dir,
            version,
            artifacts=artifacts,
            npm_tarball=npm_tarball,
            approval_path=approval_path,
            approval_pubkey=approval_pubkey,
            withdrawal_pubkey=withdrawal_pubkey,
            withdrawal_path=withdrawal_path,
            check_export=check_export,
        )

    # Enforce authenticated pilot approval and tag-independent withdrawal BEFORE
    # EVERY upload or resumed verification phase, and re-verify immediately
    # after each gate/wait so a late withdrawal cannot be bypassed by a cached dict.
    verified_approval = _verify_approval()
    approval_line = _approval_summary(verified_approval, version)
    ev.record("pilot-approval", "OK", approval_line)
    verified.append(f"pilot approval: {approval_line}")
    if should_run("testpypi"):
        gate_fn("testpypi", "upload to TestPyPI",
                "uploads are permanent per version — a bad artifact burns the number "
                "even on the test index", verified)
        verified_approval = _verify_approval()
        summary = phase_testpypi(artifacts, version, scratch)
        ev.record("testpypi", "OK", summary)
        verified.append(f"testpypi: {summary}")
        print(f"{_step('testpypi')} testpypi: {summary}")
    else:
        print(f"{_step('testpypi')} testpypi: skipped (--from {args.from_phase})")

    if should_run("public-git"):
        summary = phase_public_git(
            export_dir,
            version,
            scratch,
            denylist,
            gate_fn,
            pilot_approval=approval_path,
            pilot_approval_pubkey=approval_pubkey,
            withdrawal_pubkey=withdrawal_pubkey,
            withdrawal_decision=withdrawal_path,
            artifacts=artifacts,
            npm_tarball=npm_tarball,
        )
        ev.record("public-git", "OK", summary)
        verified.append(summary)
        print(f"{_step('public-git')} public git: {summary} "
              f"— this push also fires pypi-publish.yml and npm-publish.yml")

        # Wait here, not later. `release-asset` immediately below installs
        # brainiac-cli[mcp] from PyPI for its handshake gate, and PyPI is now
        # published BY the push above rather than before it.
        served = wait_for_pypi(version, scratch)
        ev.record("pypi-wait", "OK", served)
        verified.append(served)
        print(f"{_step('public-git')} {served}")
    else:
        print(f"{_step('public-git')} public git: skipped (--from {args.from_phase})")

    if should_run("release-asset"):
        # Re-verify after TestPyPI, public-git, and wait_for_pypi; then re-check
        # again inside phase_release_asset after build_mcpb and gate_fn
        # (check_export=False after build_mcpb because build.sh stamps manifest.json
        # and writes dist/brainiac.mcpb inside export_dir).
        verified_approval = _verify_approval()
        ev.record("pilot-approval:release-asset", "OK", _approval_summary(verified_approval, version))
        summary = phase_release_asset(
            export_dir,
            version,
            scratch,
            gate_fn,
            pilot_approval=verified_approval,
            recheck_approval=lambda: _verify_approval(check_export=False),
        )
        ev.record("release-asset", "OK", summary)
        verified.append(summary)
        print(f"{_step('release-asset')} release asset: {summary}")
    else:
        print(f"{_step('release-asset')} release asset: skipped (--from {args.from_phase})")
    return verified_approval


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tag", help="the LOCAL release tag to publish, e.g. v0.19.18")
    parser.add_argument("--denylist", required=True,
                        help="external ground-truth denylist (never committed)")
    parser.add_argument("--dry-run", action="store_true",
                        help="run every verification, stop at the first gate")
    parser.add_argument("--from", dest="from_phase", choices=PHASES, default=None,
                        help="resume from this phase (verification phases before it re-run "
                             "cheaply; upload phases are skipped only if BEFORE this one)")
    parser.add_argument("--skip-tests", action="store_true",
                        help="skip the full suite (recorded in evidence — only when the "
                             "same tag's suite already ran this session)")
    parser.add_argument("--skip-local-deploy", action="store_true",
                        help="skip the local deploy phase (and background VM ELF build) "
                             "after post-verify succeeds; recorded in the evidence transcript")
    parser.add_argument("--accept-known-vulnerability", metavar="REASON", default=None,
                        help="proceed although a pinned dependency has a known CVE with a fix (owner's yes)")
    parser.add_argument("--accept-windows-ci", metavar="REASON", default=None,
                        help="proceed despite a missing/red distribution-matrix signal; "
                             "the reason is recorded in the evidence transcript")
    parser.add_argument("--confirm", action="append", default=[], metavar="ACT",
                        choices=["testpypi", "pypi", "public-git", "release-asset"],
                        help="pre-authorize ONE irreversible act (repeatable). For "
                             "harness-driven runs where the owner approved that "
                             "specific act in-session; requires --consent-note")
    parser.add_argument("--consent-note", default=None,
                        help="who authorized the --confirm'd acts and how (e.g. "
                             "'owner via AskUserQuestion, session 2026-07-30'); "
                             "recorded verbatim in the evidence transcript")
    parser.add_argument("--pilot-approval", default=None,
                        help="path to signed release-pilot-approval/1 JSON bound to exact candidate digests")
    parser.add_argument("--pilot-approval-pubkey", default=None,
                        help="trusted Ed25519 public key (hex or file path) for pilot approval verification")
    parser.add_argument("--withdrawal-pubkey", default=None,
                        help="trusted Ed25519 public key (hex or file path) for release withdrawal verification")
    parser.add_argument("--withdrawal-decision", default=None,
                        help="path to signed release-eligibility-decision/1 or release-withdrawal-state/1 JSON "
                             "(required unless $BRAINIAC_RELEASE_WITHDRAWAL_DECISION is set)")
    parser.add_argument("--acceptance-report", default=None,
                        help="path to second-brain/1 acceptance report JSON (required for public release)")
    parser.add_argument("--acceptance-receipts", default=None,
                        help="path to folder of real acceptance receipts (required for public release)")
    parser.add_argument("--acceptance-closure", default=None,
                        help="path to closure disposition JSON (inputs/closure.md; required for public release)")
    parser.add_argument("--acceptance-findings-register", default=None,
                        help="path to append-only JSONL findings register (required for public release)")
    parser.add_argument("--acceptance-findings-register-sha256", default=None,
                        help="trusted SHA-256 digest of the audited findings register")
    parser.add_argument("--acceptance-review-history", action="append", default=[],
                        help="independent review-history JSONL/NDJSON/JSON file verified against the findings register")
    parser.add_argument("--acceptance-answer-quality", default=None,
                        help="optional path to answer-quality/1 JSON report")
    parser.add_argument("--acceptance-sha256", action="append", default=[],
                        help="optional tested candidate package sha256 accepted by the outcome checker")
    parser.add_argument("--acceptance-waiver", default=None,
                        help="explicit owner-approved waiver reason when releasing without a full 55-receipt PROOF-16 bundle")
    return parser


def _run_deploy_phase(
    args: argparse.Namespace,
    version: str,
    elf_build: subprocess.Popen | None,
    ev: Evidence,
) -> None:
    if args.skip_local_deploy:
        ev.record("deploy", "SKIPPED", "skipped (--skip-local-deploy)")
        print(f"{_step('deploy')} deploy: skipped (--skip-local-deploy)")
        return
    # Publishing is not deploying: without this, the release is live on
    # every public channel while THIS host keeps staging the previous
    # engine into Cowork (measured: 0.20.19 survived two releases).
    summary = phase_local_deploy(version, elf_build)
    ev.record("deploy", "OK", summary)
    print(f"{_step('deploy')} deploy:\n{summary}")


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    if args.confirm and not args.consent_note:
        parser.error("--confirm requires --consent-note '<who authorized it and how>'")

    tag = args.tag
    version = tag[1:] if tag.startswith("v") else tag
    tag = f"v{version}"
    denylist = Path(args.denylist).expanduser()
    ev = Evidence(version)
    start_idx = PHASES.index(args.from_phase) if args.from_phase else 0

    verified: list[str] = []
    scratch = Path(tempfile.mkdtemp(prefix=f"publish-{version}-"))
    worktree = None
    gate_fn = _make_gate_fn(args, version, ev)
    def should_run(phase: str) -> bool:
        return PHASES.index(phase) >= start_idx
    elf_build = None
    try:
        _check_skip_tests_allowed(args, should_run)
        print(f"publish_public: {tag} — scratch at {scratch}")
        # ~12 min under qemu, sharing nothing with anything below. Started here
        # it overlaps the whole pipeline; the deploy phase waits for it and
        # still hard-fails on stale stamps.
        if not args.dry_run and not args.skip_local_deploy:
            elf_build = start_vm_elf_build(version)
            if elf_build is not None:
                print("  (VM ELF build started in the background — the deploy "
                      "phase waits for it)")
        worktree, export_dir, artifacts = _run_initial_phases(
            args, tag, denylist, ev, should_run, verified, scratch
        )
        verified_approval = _run_upload_phases(
            args, version, scratch, ev, should_run, verified, gate_fn,
            export_dir, artifacts, denylist, worktree=worktree
        )
        if args.from_phase in ("post-verify", "deploy"):
            _check_acceptance_gate(
                args, ev, verified, artifacts=artifacts, phase_label="acceptance-resume", worktree=worktree
            )
        if args.dry_run:
            raise GateDeclined("dry-run stop before post-verify/deploy (incomplete acceptance cannot finish)")

        # BOTH indexes are published by the tag push, not by this script, so
        # this waits on them; it reports the gap rather than failing when the
        # tag itself was never pushed. `artifacts` goes in because proving PyPI
        # serves OUR code is now part of this phase — the upload it used to be
        # compared against happened in CI.
        if verified_approval is not None:
            summary = phase_post_verify(version, scratch, artifacts, pilot_approval=verified_approval)
        else:
            summary = phase_post_verify(version, scratch, artifacts)
        ev.record("post-verify", "OK", summary)
        print(f"{_step('post-verify')} post-verify:\n{summary}")

        _run_deploy_phase(args, version, elf_build, ev)

        ev.record("DONE", "OK", f"v{version} fully published and verified")
        print(f"\nDONE — transcript: {ev.path}")
        return 0

    except GateDeclined as exc:
        ev.record("ABORTED", "operator", str(exc))
        print(f"\nStopped: {exc}\nNothing after this point was uploaded or pushed. "
              f"Transcript: {ev.path}")
        return 2
    except PublishError as exc:
        ev.record("FAILED", "gate", str(exc))
        print(f"\nFAILED: {exc}\nTranscript: {ev.path}", file=sys.stderr)
        return 1
    finally:
        if elf_build is not None and callable(getattr(elf_build, "poll", None)) and elf_build.poll() is None:
            elf_build.terminate()
        if worktree is not None:
            _run(["git", "worktree", "remove", "--force", str(worktree)], cwd=REPO_ROOT)
        shutil.rmtree(scratch, ignore_errors=True)
