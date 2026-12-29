#!/usr/bin/env python3
"""S09 (D-4/ADR-0001) — deterministic clean-room export.

ADR 0001 ("Publish via clean-room export, not history rewrite") requires the
public release to be produced from a single, explicit include/exclude policy
rather than a working-tree grep. This script IS that policy:

1. Enumerate every **git-tracked** file at HEAD (`git ls-files`) — this
   already excludes `.git` history and everything gitignored.
2. Drop any path under an explicit exclude prefix (`_archive/`, `_plans/`,
   `_evidence/`, `_workspace/`) as defense-in-depth, in case one is ever
   accidentally tracked.
3. Copy the survivors into ``--output``.
4. Write ``manifest.json`` listing every exported file.

NOTHING gitignored is exported. Until 0.19.10 this script also regenerated
``dist/cowork-skills/*.skill`` and copied them in as a deliberate "release
contract" exception — but they never actually reached the public repo, whose
own ``.gitignore`` carries ``dist/``, so ``git add -A`` dropped them silently
on all twelve releases. Nobody missed them: ``tools/cowork_workspace_install.sh``
rebuilds the bundles from source on every stage (deliberately, not
only-if-absent), and both the packager and the SKILL.md sources ship. Shipping
prebuilt zips would only reintroduce the stale-bundle class of bug that
v0.10.5 had to fix.

Usage:
    python3 tools/export_cleanroom.py --output /path/to/export-dir
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_public_copies import write_public_copies  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent

EXCLUDE_PREFIXES = (
    "_archive/", "_plans/", "_evidence/", "_workspace/",
    # `docs/worth-adopting/` (2026-09-25) holds /worth-adopting reports: this
    # machine's judgement of outside sources against the private repo, with
    # local paths and account details. Internal record, not public docs.
    "docs/worth-adopting/",
    # Two closed-stacks s07 WALK RECORDS (2026-09-26): an owner-run protocol for
    # one plan session and the relayed transcript of that walk. Plan evidence
    # without the `-evidence.md` suffix, so the suffix rule below missed them.
    # The sibling `closed-stacks-s07-cutover-and-reversal.md` is a runbook that
    # `brain doctor` names in a remediation, so it stays public.
    "docs/operations/closed-stacks-s07-cowork-walk-protocol.md",
    "docs/operations/closed-stacks-s07-walk-record.md",
    # `_decisions/` joins its siblings above (2026-08-14, found by the 0.20.8
    # contamination gate). It is owner RULING material of exactly the same
    # class as `_plans/` and `_evidence/` — written about the owner's live
    # corpus, citing real parties by name — and it was the only one of the four
    # never excluded. Eleven files were shipping; three carried direct hits (a
    # counterparty name, and the owner's own name twice). The omission was an
    # oversight, not a decision: nothing in ADR-0001 argues these belong in a
    # clean-room export.
    "_decisions/",
    # Internal-only, corpus-derived (excluded 2026-07-12): the test suite and
    # the eval golden set were built USING the owner's real vault as example
    # data, so they carry vault-shaped content that is not needed publicly and
    # is a standing contamination risk. Tests aren't needed to run the package;
    # the golden set is the owner's private vault. The generic eval harness
    # (harness/gate/stats/capture_run/path_normalize) stays — it's clean.
    "tests/",
    # Private CI runs pytest over tests/ (which is excluded above); never
    # export tests.yml to the public Autopsias/brainiac repo.
    ".github/workflows/tests.yml",
    # The AWS run of the private tests goes only through the private test copy.
    ".github/workflows/cirun.yml",
    ".claude/cirun-targets.json",
    "docs/aws-tests.md",
    "tools/sync_aws_tests.py",
    # Private merge gate and release-outcome / Windows-check tooling (require private tests or release only).
    "tools/merge_gate.py",
    "tools/check_product_outcomes.py",
    "tools/check_autonomous_care.py",
    "tools/rehearse_autonomous_care.py",
    "tools/windows_check",
    "tools/rehearse_second_brain.py",
    "tools/release_pilot.py",
    "eval/build_golden_set.py",
    # Same class again, found 2026-08-10 by the operator-home-path guard below
    # (it caught a session script) and then by scanning the tracked
    # tree for the real client directory name, which that guard cannot see.
    # `eval/s<NN>_*.py` is the per-session one-off convention prior plans use:
    # each script is written against the owner's live vault for ONE plan
    # session, and several of them (s05_merge_split and since-removed scripts) hardcode the vault path including
    # the owner's real client directory. They are plan evidence, not the
    # generic harness beside them, and have no public value. The prefix covers
    # future ones too, which is the point — the previous three leaks of this
    # exact shape were each found one file at a time, after the fact.
    "eval/s0",
    # Off-by-one repair (2026-08-12, found by the ENF-03 scan): the prefix above
    # stops at s09, so every session script from s10 on escaped it — and
    # a since-removed session script was already carrying the real client name. This
    # prefix covers s10-s19. Deliberately NOT collapsed to "eval/s": that would
    # also swallow eval/stats.py, which is generic harness meant to ship.
    "eval/s1",
    # The same corpus-derived class, one level up from the per-session scripts
    # (2026-08-14, 0.20.8 gate). These two are GENERIC-LOOKING — a control
    # harness and the eval ledger — which is exactly why the file-by-file
    # excludes above kept missing them, and why they are named here rather
    # than trusted to a prefix:
    #   bulk_link_control.py — its docstring quotes this corpus's three
    #     highest-degree note ids WITH their degree counts, i.e. real note ids
    #     and two real party names, as the worked example of the probe shape.
    #   FOLLOWUPS.md — the eval ledger. AGENTS.md cites it heavily and it reads
    #     as framework documentation, but its findings are written ABOUT the
    #     live corpus: it carries a codename mapping and a real note id. Every
    #     future entry is written the same way, so redacting today's two lines
    #     would only defer the next leak.
    # Second-brain acceptance benchmark: internal proof tooling with synthetic data,
    # worded with denylisted ordinary words. Never exported.
    "eval/SECOND-BRAIN.md",
    "eval/second_brain.py",
    "eval/product_acceptance.py",
    "eval/_acceptance_",
    "eval/recovery_matrix.py",
    "eval/_recovery_",
    "eval/fixtures/second-brain",
    "eval/bulk_link_control.py",
    "eval/FOLLOWUPS.md",
    # Same 2026-08-10 scan: a COS lane-rehearsal note carrying the real client
    # vault path. Internal operational record, never public.
    "tools/cos_lane_rehearsal_iab.md",
    # One-time, owner-specific corpus-migration scripts + doc (excluded
    # 2026-07-12, owner decision): they map the owner's real Obsidian vault
    # taxonomy and are not general-purpose. Not useful
    # publicly, and they carry vault-shaped content.
    "docs/corpus-migration.md",
    "tools/migrate_corpus.py",
    "tools/apply_live_migration.py",
    # Owner-cutover artifacts carrying real vault provenance (excluded
    # 2026-07-12, owner decision): a corpus-cutover checklist and an ADR whose
    # provenance table lists real vault file paths + content hashes. Kept in
    # the private repo as the internal record; not shipped publicly.
    "docs/dependency-inventory.md",
    "docs/adr/0003-parity-architecture.md",
    # Private architecture & extraction docs (excluded from public export,
    # 2026-11-26): internal multi-plan specification and live vault paths.
    "SPEC.md",
    # Private plan acceptance reports (excluded 2026-11-28): record internal
    # multi-repo SHAs, private COS verification, and owner release checklists.
    "docs/acceptance/",
    # Private Plan 2 Step 4 live cutover runbook (references private COS paths,
    # launchd jobs, rollback-export, and host-private cos-state.sqlite).
    "docs/operations/p2-step4-cutover-runbook.md",
    # Private COS extraction manifest and ADRs (moved from retired COS_EXCLUDES
    # in cos-06 once COS code was stripped from profile-a-brain).
    "docs/cos-",
    "docs/cos-extraction-manifest.json",
    "docs/adr/0013-public-export-excludes-cos.md",
    "docs/adr/0015-cos-extraction-and-off-mount-state.md",
    # Plan 3 de-sharding ADR (2026-11-28): records private brainiac-cos SHAs,
    # its live import census and local checkout paths.
    "docs/adr/0016-core-package-desharding.md",
    # Plan 4 key-store ADR (2026-11-30): quotes owner decisions A1, B1, C1.
    "docs/adr/0017-os-independent-key-store.md",
)

# Suffix excludes (fixed 2026-07-12): session evidence artifacts carry raw
# operational content (real names/counterparties) and are internal-only — the
# `_evidence/` dir is already prefix-excluded, but sibling `*-evidence.md`
# files landed under `docs/operations/` (tracked by build sessions) and leaked
# real terms into the export tree. Any `-evidence.md` is an internal artifact;
# never ship it. (Root-cause fix accompanies scrubbing the tracked files.)
EXCLUDE_SUFFIXES = ("-evidence.md",)


# Brainiac key file names and the key store's staging prefix
# (src/brain/_support/keystore.py FILE_NAMES, STAGING_PREFIX). Copied, not
# imported: this tool runs on a bare checkout. A test pins the two copies equal.
KEY_FILE_NAMES = ("audit-signing-key.pem", "encryption-key.b64")
KEY_STAGING_PREFIX = ".keystore-staging-"


def _refuse_key_material(repo_root: Path, paths: list[str]) -> None:
    """Stop on a tracked key file, or a tracked path whose real location leaves
    the repository: copy2 follows a symlink, so it could ship key bytes under an
    ordinary name (ADR-0017 §4.12)."""
    root = os.path.realpath(repo_root)
    for rel in paths:
        real = os.path.realpath(os.path.join(root, rel))
        for name in (os.path.basename(rel), os.path.basename(real)):  # the link and its target
            if name in KEY_FILE_NAMES or name.startswith(KEY_STAGING_PREFIX):
                raise SystemExit(f"FAIL: tracked key file {rel}; untrack it before exporting")
        if os.path.commonpath([root, real]) != root:
            raise SystemExit(f"FAIL: tracked {rel} resolves outside the repository ({real})")


def tracked_files(repo_root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        check=True,
        capture_output=True,
    ).stdout
    paths = [p for p in out.decode("utf-8").split("\0") if p]
    _refuse_key_material(repo_root, paths)
    return [p for p in paths
            if not p.startswith(EXCLUDE_PREFIXES)
            and not p.endswith(EXCLUDE_SUFFIXES)]


def dry_run_check(repo_root: Path) -> list[str]:
    """Enumerate clean-room paths without writing and verify zero excluded files."""
    from check_cleanroom_dist import _path_forbidden, check_static

    files = tracked_files(repo_root)
    leaked = [
        p for p in files
        if p.startswith(EXCLUDE_PREFIXES) or p.endswith(EXCLUDE_SUFFIXES) or _path_forbidden(p)
    ]
    if leaked:
        raise SystemExit(f"FAIL: excluded path(s) in tracked export list: {leaked[:10]}")
    static_hits = check_static(repo_root)
    if static_hits:
        raise SystemExit(f"FAIL: static clean-room check found issues: {static_hits[:10]}")
    return files


def export(repo_root: Path, output_dir: Path) -> list[str]:
    # Refuse a folder that already holds files: the copy below never deletes,
    # so an old export's files (or any file dropped since) would survive
    # into this one and ship.
    if output_dir.exists() and (not output_dir.is_dir() or any(output_dir.iterdir())):
        raise SystemExit(f"FAIL: --output {output_dir} is not empty; export into a new or empty folder")
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[str] = []

    for rel in tracked_files(repo_root):
        src = repo_root / rel
        dst = output_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        manifest.append(rel)

    write_public_copies(repo_root, output_dir, set(manifest))
    assert_exported_version_stamp(output_dir)

    manifest.sort()
    (output_dir / "manifest.json").write_text(
        json.dumps({"files": manifest, "count": len(manifest)}, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def assert_exported_version_stamp(output_dir: Path) -> str:
    """ADR-0005 Ruling 1 export gate: the EXPORTED tree must carry a committed
    src/brain/_version.py whose stamp equals the exported pyproject version.
    Checked against the export, never only the working tree — a stamp that
    exists only dev-side (untracked) or went stale must stop the release here,
    otherwise the shipped zero-install VM reports 0.0.0+unknown (or worse, a
    confidently wrong version)."""
    pyproject = output_dir / "pyproject.toml"
    stamp = output_dir / "src" / "brain" / "_version.py"
    pv = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"))
    if not pv:
        raise SystemExit(f'FAIL: exported {pyproject} has no version = "..."')
    if not stamp.exists():
        raise SystemExit(
            "FAIL: exported tree is missing src/brain/_version.py — the version stamp "
            "is not git-tracked, so the shipped VM would report 0.0.0+unknown (ADR-0005 Ruling 1)"
        )
    sv = re.search(r'(?m)^__version__ = "([^"]+)"$', stamp.read_text(encoding="utf-8"))
    if not sv or sv.group(1) != pv.group(1):
        raise SystemExit(
            f"FAIL: exported version stamp {sv.group(1) if sv else None!r} != exported "
            f"pyproject version {pv.group(1)!r} — stale committed stamp (ADR-0005 Ruling 1)"
        )
    return pv.group(1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", help="destination directory for the export tree")
    parser.add_argument("--dry-run", action="store_true", help="check export policy without writing files")
    parser.add_argument("--repo-root", default=str(REPO_ROOT), help="repo root to export from (default: this repo)")
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve()
    if args.dry_run:
        files = dry_run_check(repo_root)
        print(f"Dry run OK: {len(files)} clean-room files selected, 0 excluded leaks")
        return 0
    if not args.output:
        parser.error("--output is required unless --dry-run is specified")
    manifest = export(repo_root, Path(args.output).resolve())
    print(f"Exported {len(manifest)} files to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
