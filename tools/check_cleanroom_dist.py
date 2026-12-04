#!/usr/bin/env python3
"""Verify clean-room exports and built dists carry zero private COS/runbook files.

Replaces the legacy COS-removal checker once ``src/brain/cos/`` was extracted
into the sibling ``brainiac-cos`` package. Stdlib-only so CI and release
pipelines can run it without installing extra test dependencies.
"""
from __future__ import annotations

import argparse
import ast
import sys
import tarfile
import zipfile
from pathlib import Path

FORBIDDEN_EXACT_OR_SUBSTRINGS = (
    "src/brain/cos/",
    "brain/cos/",
    "src/brain/_optional.py",
    "brain/_optional.py",
    "src/brain/core/_cos_facade.py",
    "brain/core/_cos_facade.py",
    "src/brain/folds/cos.py",
    "brain/folds/cos.py",
    "src/brain/cos_",
    "brain/cos_",
    "src/brain/cli_cmds/cos_",
    "brain/cli_cmds/cos_",
    "src/brain/spine.py",
    "brain/spine.py",
    "src/brain/spine_render.py",
    "brain/spine_render.py",
    "docs/operations/p2-step4-cutover-runbook.md",
    "docs/cos-extraction-manifest.json",
    "docs/adr/0013-public-export-excludes-cos.md",
    "docs/adr/0014-sheet-session-listener.md",
    "docs/adr/0015-cos-extraction-and-off-mount-state.md",
    "cos-extraction-manifest.json",
    "p2-step4-cutover-runbook.md",
    "0013-public-export-excludes-cos.md",
    "0015-cos-extraction-and-off-mount-state.md",
    "0016-core-package-desharding.md",
    "_evidence/",
    "docs/acceptance/",
    "SPEC.md",
)

FORBIDDEN_MODULES = ("brain.cos", "brain._optional", "brain.spine", "brainiac_cos")


def _ast_offenders(source: str, rel: str) -> list[str]:
    try:
        tree = ast.parse(source, filename=rel)
    except SyntaxError:
        return []
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if any(alias.name == m or alias.name.startswith(f"{m}.") for m in FORBIDDEN_MODULES):
                    hits.append(f"{rel}:{node.lineno}: forbidden import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names = {a.name for a in node.names}
            if any(mod == m or mod.startswith(f"{m}.") for m in FORBIDDEN_MODULES):
                hits.append(f"{rel}:{node.lineno}: forbidden import from {mod}")
            elif mod == "brain" and (names & {"cos", "_optional", "spine"}):
                hits.append(
                    f"{rel}:{node.lineno}: forbidden import from brain "
                    f"({', '.join(sorted(names & {'cos', '_optional', 'spine'}))})"
                )
            elif node.level and (mod in ("cos", "_optional", "spine") or names & {"cos", "_optional", "spine"}):
                hits.append(f"{rel}:{node.lineno}: forbidden relative import ({mod or '.'})")
    return hits


def _path_forbidden(member: str) -> str | None:
    norm = member.lstrip("./").replace("\\", "/")
    for needle in FORBIDDEN_EXACT_OR_SUBSTRINGS:
        if needle in norm:
            return f"forbidden path ({needle!r}): {norm}"
    return None


def check_static(root: Path) -> list[str]:
    offenders: list[str] = []
    src_brain = root / "src" / "brain"
    for py in sorted(src_brain.rglob("*.py")):
        rel = py.relative_to(root).as_posix()
        hit = _path_forbidden(rel)
        if hit:
            offenders.append(hit)
        if "_assets/" not in rel:
            offenders.extend(_ast_offenders(py.read_text(encoding="utf-8"), rel))
    return offenders


def check_export_dir(export_dir: Path) -> list[str]:
    offenders = check_static(export_dir)
    for path in sorted(export_dir.rglob("*")):
        rel = path.relative_to(export_dir).as_posix()
        if path.is_symlink():
            offenders.append(f"forbidden symlink in export: {rel}")
        hit = _path_forbidden(rel + ("/" if path.is_dir() else ""))
        if hit:
            offenders.append(hit)
    return sorted(set(offenders))


def check_dist(dist_path: Path) -> list[str]:
    offenders: list[str] = []
    if dist_path.suffix == ".whl":
        with zipfile.ZipFile(dist_path) as zf:
            for info in zf.infolist():
                norm = info.filename.lstrip("./").replace("\\", "/")
                hit = _path_forbidden(norm)
                if hit:
                    offenders.append(f"{dist_path.name}: {hit}")
                if norm.endswith(".py") and "_assets/" not in norm:
                    offenders.extend(
                        _ast_offenders(zf.read(info).decode("utf-8", errors="replace"), f"{dist_path.name}:{norm}")
                    )
    elif dist_path.name.endswith(".tar.gz"):
        with tarfile.open(dist_path, "r:gz") as tf:
            for member in tf.getmembers():
                raw = member.name.lstrip("./").replace("\\", "/")
                norm = raw.split("/", 1)[1] if "/" in raw else raw
                if member.issym() or member.islnk():
                    offenders.append(f"{dist_path.name}: forbidden link {norm} -> {member.linkname}")
                    continue
                hit = _path_forbidden(norm + ("/" if member.isdir() else ""))
                if hit:
                    offenders.append(f"{dist_path.name}: {hit}")
                if member.isfile() and norm.endswith(".py") and "_assets/" not in norm:
                    fh = tf.extractfile(member)
                    if fh is not None:
                        text = fh.read().decode("utf-8", errors="replace")
                        offenders.extend(_ast_offenders(text, f"{dist_path.name}:{norm}"))
    else:
        offenders.append(f"unknown distribution archive format: {dist_path}")
    return offenders


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--static", action="store_true", help="check src/brain in --repo-root")
    parser.add_argument("--export-dir", type=Path, help="verify clean-room export directory")
    parser.add_argument("--dist", nargs="+", type=Path, help="verify wheel/sdist archives")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args()

    offenders: list[str] = []
    if args.static:
        offenders.extend(check_static(args.repo_root.resolve()))
    if args.export_dir is not None:
        offenders.extend(check_export_dir(args.export_dir.resolve()))
    for dist_item in args.dist or ():
        offenders.extend(check_dist(dist_item.resolve()))

    if offenders:
        print("FAIL clean-room check:", file=sys.stderr)
        for line in offenders[:50]:
            print(f"  {line}", file=sys.stderr)
        return 1
    print("OK: clean-room export/dist check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
