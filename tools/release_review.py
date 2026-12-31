#!/usr/bin/env python3
"""No release tag before a security review of the changed code is recorded.

Owner decision 2026-12-29 (C1): 0.29.1 went public with faults that a review of its
changes found one day later. A record is a Git note on the reviewed commit, so every
worktree sees it and no export or push carries it. One record covers ``base..commit``;
a later, smaller review can start at an earlier reviewed commit.

    python3 tools/release_review.py check [<ref>]        # what still needs a review
    python3 tools/release_review.py record --base <ref> --commit <ref> --summary "..."

Record a review only when each confirmed finding is repaired. Then review the repairs too.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NOTES_REF = "release-review"
#: The rule starts here. Each later change needs a record, whatever tags lie between.
START = "v0.29.1"
MANIFEST = "src/brain/_assets/skills-manifest.json"
#: Not shipped, or text for people. Every other changed file needs a review.
NOT_REVIEWED = ("tests/", "docs/")
#: A Markdown file here tells an agent what to do, so it counts as code.
INSTRUCTIONS = (".agents/", ".claude/", "plugins/", "src/", "AGENTS.md", "CLAUDE.md")


class ReviewMissing(Exception):
    pass


def _git(cwd: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    # No newline translation and no decode error: two different files never look the same.
    raw = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)
    proc = subprocess.CompletedProcess(raw.args, raw.returncode, *(
        out.decode("utf-8", "surrogateescape") for out in (raw.stdout, raw.stderr)))
    if proc.returncode not in ok:
        raise ReviewMissing(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()}")
    return proc


def _commit(cwd: Path, ref: str) -> str:
    return _git(cwd, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()


def _is_ancestor(cwd: Path, old: str, new: str) -> bool:
    return _git(cwd, "merge-base", "--is-ancestor", old, new, ok=(0, 1)).returncode == 0


def _text(cwd: Path, commit: str, name: str, versions: list[str]) -> str:
    """The file without what ``release.py`` stamps: the version, and in MANIFEST the SHA-256
    values. A changed SHA-256 value in another file (a lock file) can be another download."""
    text = _git(cwd, "show", f"{commit}:{name}", ok=(0, 128)).stdout
    for version in versions:
        text = text.replace(version, "<version>")
    return re.sub(r"\b[0-9a-f]{64}\b", "<sha256>", text) if name == MANIFEST else text


def code_files(cwd: Path, base: str, commit: str) -> list[str]:
    raw = _git(cwd, "diff", "--raw", "--no-renames", "-z", base, commit).stdout.split("\0")
    versions = [found[1] for ref in (base, commit) if (found := re.search(
        r'(?m)^version\s*=\s*"([^"]+)"',
        _git(cwd, "show", f"{ref}:pyproject.toml", ok=(0, 128)).stdout))]
    files = []
    for modes, name in zip(raw[::2], raw[1::2]):
        old, new = modes[1:].split()[:2]
        if name.startswith(NOT_REVIEWED) or (
                name.endswith(".md") and not name.startswith(INSTRUCTIONS)):
            continue
        # A new file, a new mode or a submodule needs a review whatever its text is.
        if old != new or new == "160000" or (
                _text(cwd, base, name, versions) != _text(cwd, commit, name, versions)):
            files.append(name)
    return files


def _record_at(cwd: Path, commit: str) -> dict:
    row = json.loads(_git(cwd, "notes", f"--ref={NOTES_REF}", "show", commit).stdout)
    return row if isinstance(row, dict) else {}


def check(ref: str, *, cwd: Path = REPO_ROOT) -> str:
    """Raise ``ReviewMissing`` unless reviews cover all code from ``START`` to ``ref``."""
    target = _commit(cwd, ref)
    covered = start = _commit(cwd, START)
    if _is_ancestor(cwd, target, start):
        return f"{ref} is not newer than {START}, where this rule starts"
    noted = {line.split()[1] for line in
             _git(cwd, "notes", f"--ref={NOTES_REF}", "list").stdout.split("\n") if line}
    later = _git(cwd, "rev-list", "--reverse", "--topo-order", f"{start}..{target}").stdout.split()
    for commit in later:
        if commit not in noted:
            continue
        try:
            base = str(_record_at(cwd, commit)["base"])
        except (ValueError, KeyError) as exc:
            raise ReviewMissing(f"the review record on {commit[:12]} cannot be read") from exc
        # No gap: the review starts at or before `covered`, or only stamps lie between.
        joined = _is_ancestor(cwd, base, covered) or not code_files(cwd, covered, base)
        if joined and _is_ancestor(cwd, covered, commit):
            covered = commit
    left = code_files(cwd, covered, target)
    if left:
        shown = ", ".join(left[:5]) + (f" and {len(left) - 5} more" if len(left) > 5 else "")
        since = START if covered == start else covered[:12]
        raise ReviewMissing(
            f"no recorded security review for {len(left)} code file(s) changed since {since}: "
            f"{shown}. Review {since}..{ref}, repair what it confirms, then run "
            f"`python3 tools/release_review.py record --base {since} --commit <reviewed commit> "
            "--summary \"...\"`")
    return f"security review recorded for all code since {START}"


def record(base: str, commit: str, summary: str, *, cwd: Path = REPO_ROOT) -> str:
    first, last = _commit(cwd, base), _commit(cwd, commit)
    if not summary.strip():
        raise ReviewMissing("the summary is empty: name who reviewed and what was found")
    if first == last or not _is_ancestor(cwd, first, last):
        raise ReviewMissing(f"{base} is not an earlier commit of {commit}")
    files = code_files(cwd, first, last)
    row = {"base": first, "files": len(files), "summary": summary.strip(),
           "recorded": datetime.date.today().isoformat()}
    _git(cwd, "notes", f"--ref={NOTES_REF}", "add", "-m", json.dumps(row), last)
    return f"recorded: {len(files)} code file(s), {first[:12]}..{last[:12]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check").add_argument("ref", nargs="?", default="HEAD")
    rec = sub.add_parser("record")
    for name in ("--base", "--commit", "--summary"):
        rec.add_argument(name, required=True)
    args = parser.parse_args(argv)
    try:
        print(check(args.ref) if args.cmd == "check"
              else record(args.base, args.commit, args.summary))
    except ReviewMissing as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
