#!/usr/bin/env python3
"""Select pytest files affected by a git change set.

Implements the scoped commit-proof rule from AGENTS.md section 8 plus one level
of reverse imports. Falls back to the full default test set whenever the change
set is empty, deletes or renames a file, edits shared test config, leaves any
changed file unmapped, or selects more than half of all test files.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRE_HAND_IN_TESTS: tuple[str, ...] = (
    "tests/test_client_name_gate_splits_identifiers.py",
    "tests/test_export_cleanroom.py",
    "tests/test_cowork_skill_verbs.py",
    "tests/test_architecture_invariants.py",
    "tests/test_no_fixed_tmp_sibling.py",
    "tests/test_remediation_enforcement.py",
    "tests/test_publish_import_convention.py",
    "tests/test_windows_ast_guard.py",
    "tests/test_no_splitlines_in_parsers.py",
)
SHARED_CONFIG_PATHS: frozenset[str] = frozenset({
    "pyproject.toml",
    "tools/run_check.py",
})
_GENERIC_STEMS: frozenset[str] = frozenset({
    "__init__", "__main__", "cli", "core", "utils", "common", "config",
    "types", "models", "errors", "helpers", "index", "search", "notes",
    "status", "check", "main", "base", "api", "app", "db", "io",
})
_DEF_RE = re.compile(r"^[+-]\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_HUNK_DEF_RE = re.compile(r"^@@[^@]+@@\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_CONST_RE = re.compile(r"^[+-]([A-Z][A-Z0-9_]{2,})\s*[:=]")


@dataclass(frozen=True)
class Change:
    status: str
    path: str
    old_path: str | None = None


@dataclass(frozen=True)
class SelectionResult:
    selected: list[str]
    fallback: bool
    reason: str
    total_tests: int
    changed_files: list[str]


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
    )


def _parse_name_status(stdout: str) -> list[Change]:
    changes: list[Change] = []
    for raw in stdout.splitlines():
        if not raw.strip():
            continue
        parts = raw.split("\t")
        code = parts[0]
        kind = code[0]
        if kind in ("R", "C") and len(parts) >= 3:
            changes.append(Change(status=kind, path=parts[2], old_path=parts[1]))
        elif len(parts) >= 2:
            changes.append(Change(status=kind, path=parts[1]))
    return changes


def _merge_base(root: Path, base_ref: str) -> str | None:
    for ref in (base_ref, f"origin/{base_ref}"):
        proc = _git(root, "merge-base", ref, "HEAD")
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return None


def collect_changes(
    root: Path,
    rev_range: str | None = None,
    base_ref: str = "master",
) -> list[Change]:
    """Return changed files with their git status kind preserved."""
    if rev_range is not None:
        proc = _git(root, "diff", "--name-status", "-M", rev_range)
        if proc.returncode != 0:
            raise RuntimeError(f"git diff failed for {rev_range}: {proc.stderr.strip()}")
        return _parse_name_status(proc.stdout)

    raw_changes: list[Change] = []
    mb = _merge_base(root, base_ref)
    if mb:
        proc = _git(root, "diff", "--name-status", "-M", f"{mb}...HEAD")
        if proc.returncode == 0:
            raw_changes.extend(_parse_name_status(proc.stdout))
    for args in (
        ("diff", "--cached", "--name-status", "-M"),
        ("diff", "--name-status", "-M"),
    ):
        proc = _git(root, *args)
        if proc.returncode == 0:
            raw_changes.extend(_parse_name_status(proc.stdout))
    untracked = _git(root, "ls-files", "--others", "--exclude-standard")
    if untracked.returncode == 0:
        for ln in untracked.stdout.splitlines():
            if ln.strip():
                raw_changes.append(Change(status="?", path=ln.strip()))

    # Deduplicate while preserving D/R priority over A/M/?.
    by_path: dict[str, Change] = {}
    for ch in raw_changes:
        prev = by_path.get(ch.path)
        if prev is None or (ch.status in ("D", "R") and prev.status not in ("D", "R")):
            by_path[ch.path] = ch
    return sorted(by_path.values(), key=lambda c: c.path)


def discover_test_files(root: Path) -> set[str]:
    """Return all pytest test files under tests/ (tracked and untracked)."""
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return set()
    found: set[str] = set()
    for p in tests_dir.rglob("test_*.py"):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        found.add(rel.as_posix())
    return found


def _is_shared_config(path: str) -> bool:
    return path in SHARED_CONFIG_PATHS or Path(path).name == "conftest.py"


def _git_grep_files(
    root: Path,
    patterns: list[str],
    paths: list[str],
    *,
    fixed: bool = False,
    word: bool = False,
    extended: bool = False,
) -> set[str]:
    if not patterns:
        return set()
    cmd = ["grep", "-l"]
    if fixed:
        cmd.append("-F")
    if extended:
        cmd.append("-E")
    if word:
        cmd.append("-w")
    for pat in patterns:
        cmd.extend(["-e", pat])
    cmd.append("--")
    cmd.extend(paths)
    proc = _git(root, *cmd)
    if proc.returncode not in (0, 1):
        return set()
    return {ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}


def _module_info(path: str) -> tuple[str, str, str]:
    """Return (dotted_module, parent_package, leaf_name) for a Python path."""
    rel = path[4:] if path.startswith("src/") else path
    if rel.endswith("/__init__.py"):
        dotted = rel[:-12].replace("/", ".")
    elif rel.endswith(".py"):
        dotted = rel[:-3].replace("/", ".")
    else:
        dotted = rel.replace("/", ".")
    parts = dotted.split(".")
    leaf = parts[-1] if parts else ""
    parent = ".".join(parts[:-1]) if len(parts) > 1 else ""
    return dotted, parent, leaf


def _collect_path_diffs(
    root: Path,
    path: str,
    rev_range: str | None,
    base_ref: str,
) -> list[str]:
    """Collect unified-0 diff snippets for path across the active change scope."""
    if rev_range is not None:
        proc = _git(root, "diff", "-U0", rev_range, "--", path)
        return [proc.stdout] if proc.returncode == 0 else []

    cmds: list[tuple[str, ...]] = []
    mb = _merge_base(root, base_ref)
    if mb:
        cmds.append(("diff", "-U0", f"{mb}...HEAD", "--", path))
    cmds.append(("diff", "--cached", "-U0", "--", path))
    cmds.append(("diff", "-U0", "--", path))

    diffs: list[str] = []
    for args in cmds:
        proc = _git(root, *args)
        if proc.returncode == 0:
            diffs.append(proc.stdout)
    return diffs


def _extract_changed_symbols(
    root: Path,
    path: str,
    rev_range: str | None,
    base_ref: str,
) -> list[str]:
    """Extract function, class, and constant names touched in the diff for path."""
    symbols: set[str] = set()
    for text in _collect_path_diffs(root, path, rev_range, base_ref):
        for ln in text.splitlines():
            if ln.startswith(("+++", "---")):
                continue
            for rx in (_DEF_RE, _HUNK_DEF_RE, _CONST_RE):
                m = rx.match(ln)
                if m and len(m.group(1)) >= 4 and not m.group(1).startswith("__"):
                    symbols.add(m.group(1))
    return sorted(symbols)


def _tests_for_module(root: Path, path: str, test_files: set[str]) -> set[str]:
    """Find test files (and test helpers) referencing a Python module path."""
    dotted, parent, leaf = _module_info(path)
    fixed_pats = [path, dotted]
    if path.startswith(("tools/", "scripts/")):
        fixed_pats.append(Path(path).name)
        if leaf and leaf not in _GENERIC_STEMS:
            fixed_pats.append(leaf)
    elif path.startswith("tests/"):
        if leaf and leaf not in _GENERIC_STEMS:
            fixed_pats.append(leaf)

    hits = _git_grep_files(root, fixed_pats, ["tests"], fixed=True)

    # Also match `from parent import ... leaf` and word-level leaf references.
    regex_pats: list[str] = []
    if parent and leaf:
        regex_pats.append(
            rf"from[[:space:]]+{re.escape(parent)}[[:space:]]+import([[:space:]]|$).*[^A-Za-z0-9_]{re.escape(leaf)}([^A-Za-z0-9_]|$)"
        )
    if leaf and len(leaf) >= 4 and leaf not in _GENERIC_STEMS:
        hits |= _git_grep_files(root, [leaf], ["tests"], fixed=True, word=True)
    if regex_pats:
        hits |= _git_grep_files(root, regex_pats, ["tests"], extended=True)

    direct_tests = hits & test_files
    # If a non-test helper under tests/ matched, expand one hop to tests importing it.
    helper_hits = {h for h in hits if h.startswith("tests/") and h.endswith(".py") and h not in test_files}
    for helper in helper_hits:
        _, _, h_leaf = _module_info(helper)
        if h_leaf and h_leaf != "__init__":
            direct_tests |= _git_grep_files(root, [h_leaf], ["tests"], fixed=True, word=True) & test_files
    return direct_tests


def _parent_relative_patterns(dotted: str, leaf: str) -> list[str]:
    """Regex patterns for parent-relative imports like `from .._support.mod import ...`."""
    parts = dotted.split(".")
    if len(parts) < 3 or not leaf:
        return []
    pats: list[str] = []
    for idx in range(1, len(parts) - 1):
        sub_dotted = ".".join(parts[idx:])
        sub_parent = ".".join(parts[idx:-1])
        pats.append(rf"from[[:space:]]+\.+{re.escape(sub_dotted)}[[:space:]]+import([[:space:]]|$)")
        pats.append(
            rf"from[[:space:]]+\.+{re.escape(sub_parent)}[[:space:]]+import([[:space:]]|$).*[^A-Za-z0-9_]{re.escape(leaf)}([^A-Za-z0-9_]|$)"
        )
    return pats


def _reverse_importers(root: Path, path: str) -> set[str]:
    """Find Python files under src/ and tools/ that import module at path (1 level)."""
    dotted, parent, leaf = _module_info(path)
    search_dirs = [d for d in ("src", "tools", "scripts") if (root / d).is_dir()]
    if not search_dirs:
        return set()

    importers: set[str] = set()
    # Direct dotted import (`import brain.a.b` or `from brain.a.b import ...`).
    importers |= _git_grep_files(root, [dotted], search_dirs, fixed=True)

    # `from brain.a import b`, tools/scripts bare imports, and parent-relative imports (`from ..a.b import`).
    regex_pats: list[str] = _parent_relative_patterns(dotted, leaf)
    if parent and leaf:
        regex_pats.append(
            rf"from[[:space:]]+{re.escape(parent)}[[:space:]]+import([[:space:]]|$).*[^A-Za-z0-9_]{re.escape(leaf)}([^A-Za-z0-9_]|$)"
        )
    if path.startswith(("tools/", "scripts/")) and leaf:
        regex_pats.append(rf"(^|[[:space:]])(from|import)[[:space:]]+{re.escape(leaf)}([^A-Za-z0-9_]|$)")
    if regex_pats:
        importers |= _git_grep_files(root, regex_pats, search_dirs, extended=True)

    # Relative imports inside the same package directory (`from .leaf import` or `from . import leaf`).
    pkg_dir = Path(path).parent.as_posix()
    if leaf and pkg_dir not in ("", ".") and (root / pkg_dir).is_dir():
        rel_pats = [
            rf"from[[:space:]]+\.{re.escape(leaf)}[[:space:]]+import([[:space:]]|$)",
            rf"from[[:space:]]+\.[[:space:]]+import([[:space:]]|$).*[^A-Za-z0-9_]{re.escape(leaf)}([^A-Za-z0-9_]|$)",
        ]
        importers |= _git_grep_files(root, rel_pats, [pkg_dir], extended=True)

    return {p for p in importers if p.endswith(".py") and p != path}


def _tests_for_non_python(root: Path, path: str, test_files: set[str]) -> set[str]:
    """Find test files naming a non-Python file's path or filename."""
    basename = Path(path).name
    pats = [path] if basename == path else [path, basename]
    hits = _git_grep_files(root, pats, ["tests"], fixed=True)
    direct = hits & test_files
    helper_hits = {h for h in hits if h.startswith("tests/") and h.endswith(".py") and h not in test_files}
    for helper in helper_hits:
        _, _, h_leaf = _module_info(helper)
        if h_leaf and h_leaf != "__init__":
            direct |= _git_grep_files(root, [h_leaf], ["tests"], fixed=True, word=True) & test_files
    return direct


def _tests_for_python_change(
    root: Path,
    path: str,
    test_files: set[str],
    rev_range: str | None,
    base_ref: str,
) -> set[str]:
    """Map a changed non-test Python file to affected tests (direct + symbols + 1-level reverse imports)."""
    matched = _tests_for_module(root, path, test_files)
    symbols = _extract_changed_symbols(root, path, rev_range, base_ref)
    if symbols:
        matched |= _git_grep_files(root, symbols, ["tests"], fixed=True, word=True) & test_files
    for importer in _reverse_importers(root, path):
        matched |= _tests_for_module(root, importer, test_files)
    return matched


def select_tests(
    root: Path = ROOT,
    *,
    rev_range: str | None = None,
    base_ref: str = "master",
) -> SelectionResult:
    """Compute the scoped pytest file list or a fallback decision."""
    test_files = discover_test_files(root)
    total = len(test_files)
    changes = collect_changes(root, rev_range=rev_range, base_ref=base_ref)
    changed_paths = [c.path for c in changes]

    if not changes:
        return SelectionResult([], True, "empty change set", total, changed_paths)

    for ch in changes:
        if ch.status in ("D", "R"):
            return SelectionResult([], True, f"deleted or renamed file: {ch.path}", total, changed_paths)
        if _is_shared_config(ch.path):
            return SelectionResult([], True, f"shared test config changed: {ch.path}", total, changed_paths)

    selected: set[str] = set()
    for ch in changes:
        if ch.path in test_files:
            mapped = {ch.path}
        elif ch.path.endswith(".py"):
            mapped = _tests_for_python_change(root, ch.path, test_files, rev_range, base_ref)
        else:
            mapped = _tests_for_non_python(root, ch.path, test_files)

        if not mapped:
            return SelectionResult([], True, f"changed file maps to no test: {ch.path}", total, changed_paths)
        selected |= mapped

    # Always include the pre-hand-in files and the static invariant guards when they exist in this tree.
    for core_test in PRE_HAND_IN_TESTS:
        if core_test in test_files:
            selected.add(core_test)

    ordered = sorted(selected)
    if total > 0 and len(ordered) * 2 > total:
        return SelectionResult(
            [],
            True,
            f"selection ({len(ordered)}/{total}) exceeds half of test files",
            total,
            changed_paths,
        )

    return SelectionResult(
        ordered,
        False,
        f"selected {len(ordered)}/{total} test files for {len(changed_paths)} changed file(s)",
        total,
        changed_paths,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--range", dest="rev_range", default=None,
                    help="explicit git diff range (e.g. <commit>^..<commit>)")
    ap.add_argument("--base", default="master",
                    help="base branch for committed changes (default: master)")
    ap.add_argument("--json", action="store_true", help="print result as JSON")
    args = ap.parse_args(argv)

    res = select_tests(ROOT, rev_range=args.rev_range, base_ref=args.base)
    if args.json:
        print(json.dumps({
            "selected": res.selected,
            "fallback": res.fallback,
            "reason": res.reason,
            "total_tests": res.total_tests,
            "changed_files": res.changed_files,
        }, indent=2))
        return 0

    if res.fallback:
        print(f"FALLBACK: {res.reason}")
        return 0
    print(f"SELECTED ({len(res.selected)}/{res.total_tests}): {res.reason}")
    for path in res.selected:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
