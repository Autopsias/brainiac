#!/usr/bin/env python3
"""Deterministic candidate tree hashing and archive canonicalization (RELEASE-10).

Stdlib-only so clean-room CI workflows (pypi-publish.yml, npm-publish.yml) can
verify exact pilot-approved export, wheel, sdist, workspace-release, and npm
digests without installing any unpinned packages.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from tools.release_withdrawal import PromotionError, parse_strict_json, sha256_file

PILOT_APPROVAL_REL = "packaging/release/pilot-approval.json"
WITHDRAWAL_DECISION_REL = "packaging/release/withdrawal-decision.json"
WORKSPACE_RELEASE_REL = "src/brain/_assets/workspace-release.json"
NPM_PACKAGE_REL = "packaging/npm/brainiac-install"

_EXPORT_IGNORED_TOP = frozenset({
    ".git", "dist", "build", ".pytest_cache", ".ruff_cache", "manifest.json",
})
_EXPORT_IGNORED_FILES = frozenset({
    PILOT_APPROVAL_REL,
    WITHDRAWAL_DECISION_REL,
})


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _skip_export_dir(rel_dir: str, name: str) -> bool:
    if name == "__pycache__" or name.endswith(".egg-info"):
        return True
    if not rel_dir and name in _EXPORT_IGNORED_TOP:
        return True
    return False


def _collect_export_candidates(root: Path) -> tuple[list[str], bool]:
    rels: list[str] = []
    has_gitignore = False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        dp = Path(dirpath)
        rel_dir = "" if dp == root else dp.relative_to(root).as_posix()
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if _skip_export_dir(rel_dir, d):
                continue
            cand = dp / d
            if cand.is_symlink():
                raise PromotionError(f"symlink forbidden in candidate export: {cand.relative_to(root).as_posix()}")
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name in (".DS_Store",) or name.endswith((".pyc", ".pyo")):
                continue
            fp = dp / name
            rel = fp.relative_to(root).as_posix()
            if (not rel_dir and name in _EXPORT_IGNORED_TOP) or rel in _EXPORT_IGNORED_FILES:
                continue
            if fp.is_symlink() or not stat.S_ISREG(fp.lstat().st_mode):
                raise PromotionError(f"non-regular entry forbidden in candidate export: {rel}")
            if name == ".gitignore":
                has_gitignore = True
            rels.append(rel)
    return sorted(rels), has_gitignore


def _git_ignored_paths(root: Path, rels: list[str]) -> set[str]:
    """Return paths ignored by the export tree's own .gitignore rules (independent of global gitignore)."""
    if not rels:
        return set()
    with tempfile.TemporaryDirectory(prefix="export-gitignore-") as tmp:
        gdir = Path(tmp) / "bare.git"
        init = subprocess.run(
            ["git", "init", "-q", "--bare", str(gdir)],
            capture_output=True, text=True, timeout=30,
        )
        if init.returncode != 0:
            raise PromotionError(f"git init failed while evaluating .gitignore: {init.stderr.strip()}")
        proc = subprocess.run(
            [
                "git", "-c", "core.excludesFile=/dev/null",
                f"--git-dir={gdir}", f"--work-tree={root}",
                "check-ignore", "--no-index", "-z", "--stdin",
            ],
            input="\0".join(rels) + "\0",
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode not in (0, 1):
            raise PromotionError(f"git check-ignore failed (exit {proc.returncode}): {proc.stderr.strip()}")
        return {item for item in proc.stdout.split("\0") if item}


def list_gitignored_export_paths(export_dir: Path) -> set[str]:
    """Return regular file paths in export_dir ignored by its own .gitignore rules."""
    root = export_dir.resolve()
    if not root.is_dir():
        raise PromotionError(f"export directory does not exist: {export_dir}")
    rels, has_gitignore = _collect_export_candidates(root)
    return _git_ignored_paths(root, rels) if has_gitignore else set()


def _hash_export_files(root: Path, rels: list[str]) -> str:
    if not rels:
        raise PromotionError(f"candidate export tree is empty: {root}")
    h = hashlib.sha256()
    for rel in sorted(rels):
        fp = root / rel
        if fp.is_symlink() or not stat.S_ISREG(fp.lstat().st_mode):
            raise PromotionError(f"non-regular entry forbidden in candidate export: {rel}")
        data = fp.read_bytes()
        h.update(f"file\0{rel}\0{len(data)}\0".encode("utf-8") + data)
    return h.hexdigest()


def compute_export_sha256(export_dir: Path) -> str:
    """Deterministic SHA-256 over the exact git-publishable files in a clean-room export tree."""
    root = export_dir.resolve()
    if not root.is_dir():
        raise PromotionError(f"export directory does not exist: {export_dir}")
    rels, has_gitignore = _collect_export_candidates(root)
    if has_gitignore:
        ignored = _git_ignored_paths(root, rels)
        rels = [rel for rel in rels if rel not in ignored]
    return _hash_export_files(root, rels)


def compute_staged_git_export_sha256(clone_dir: Path) -> str:
    """Hash the exact staged git index tree in a public release clone (excluding approval/manifest metadata)."""
    root = clone_dir.resolve()
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--cached", "-z"],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0:
        raise PromotionError(f"git ls-files --cached failed: {proc.stderr.strip()}")
    rels = [
        rel for rel in proc.stdout.split("\0")
        if rel
        and rel not in _EXPORT_IGNORED_FILES
        and rel.split("/", 1)[0] not in _EXPORT_IGNORED_TOP
    ]
    return _hash_export_files(root, rels)


def compute_npm_package_sha256(pkg_dir: Path) -> str:
    """Deterministic SHA-256 over the npm package directory."""
    root = pkg_dir.resolve()
    if not (root / "package.json").is_file():
        raise PromotionError(f"npm package.json missing in {pkg_dir}")
    h = hashlib.sha256()
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        dp = Path(dirpath)
        kept = []
        for d in sorted(dirnames):
            if d == "node_modules":
                continue
            if (dp / d).is_symlink():
                raise PromotionError(f"symlink forbidden in npm package: {(dp / d).relative_to(root).as_posix()}")
            kept.append(d)
        dirnames[:] = kept
        for name in sorted(filenames):
            if name == ".DS_Store":
                continue
            fp = dp / name
            rel = fp.relative_to(root).as_posix()
            if fp.is_symlink() or not stat.S_ISREG(fp.lstat().st_mode):
                raise PromotionError(f"non-regular entry forbidden in npm package: {rel}")
            data = fp.read_bytes()
            h.update(f"npm\0{rel}\0{len(data)}\0".encode("utf-8") + data)
            count += 1
    if count == 0:
        raise PromotionError(f"npm package directory is empty: {pkg_dir}")
    return h.hexdigest()


def compute_archive_content_sha256(archive_path: Path) -> str:
    """Deterministic SHA-256 over sorted member names and exact uncompressed payloads."""
    if not archive_path.is_file():
        raise PromotionError(f"archive not found: {archive_path}")
    members: dict[str, bytes] = {}
    if archive_path.suffix in (".whl", ".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if not info.is_dir():
                    members[info.filename] = zf.read(info.filename)
    elif archive_path.name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive_path, "r:gz") as tf:
            for m in tf.getmembers():
                if not m.isfile():
                    continue
                fh = tf.extractfile(m)
                if fh is None:
                    continue
                members[m.name] = fh.read()
    else:
        raise PromotionError(f"unsupported archive format: {archive_path.name}")
    if not members:
        raise PromotionError(f"archive has no files: {archive_path.name}")
    h = hashlib.sha256()
    for name in sorted(members):
        body = members[name]
        h.update(f"member\0{name}\0{len(body)}\0".encode("utf-8") + body)
    return h.hexdigest()


def _zip_date_time(epoch: int) -> tuple[int, int, int, int, int, int]:
    # ZIP DOS timestamps have 2-second precision; round down so odd epochs verify consistently.
    clamped = max(315532800, int(epoch)) & ~1  # ZIP minimum 1980-01-01
    tm = time.gmtime(clamped)
    return (tm.tm_year, tm.tm_mon, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec)


def canonicalize_wheel(wheel_path: Path, source_date_epoch: int) -> str:
    """Rewrite zip metadata deterministically without changing any member bytes or RECORD."""
    dt = _zip_date_time(source_date_epoch)
    entries: list[tuple[str, bytes, int]] = []
    with zipfile.ZipFile(wheel_path, "r") as zin:
        for info in zin.infolist():
            if info.is_dir():
                continue
            mode = (info.external_attr >> 16) & 0o777
            norm_mode = 0o755 if (mode & 0o111) else 0o644
            entries.append((info.filename, zin.read(info.filename), norm_mode))
    entries.sort(key=lambda item: (item[0].endswith(".dist-info/RECORD"), item[0]))
    fd, tmp_name = tempfile.mkstemp(dir=wheel_path.parent, prefix=f".{wheel_path.name}.", suffix=".canon.tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zout:
            for name, data, norm_mode in entries:
                zi = zipfile.ZipInfo(name, date_time=dt)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = (stat.S_IFREG | norm_mode) << 16
                zout.writestr(zi, data)
        os.replace(tmp, wheel_path)
    finally:
        tmp.unlink(missing_ok=True)
    return sha256_file(wheel_path)


def canonicalize_tar_gz(tar_gz_path: Path, source_date_epoch: int) -> str:
    """Rewrite tar.gz/tgz metadata deterministically while preserving all file payloads."""
    epoch = max(0, int(source_date_epoch))
    entries: list[tuple[str, bytes, int]] = []
    with tarfile.open(tar_gz_path, "r:gz") as tin:
        for member in tin.getmembers():
            if not member.isfile():
                continue
            fh = tin.extractfile(member)
            if fh is None:
                continue
            norm_mode = 0o755 if (member.mode & 0o111) else 0o644
            entries.append((member.name, fh.read(), norm_mode))
    entries.sort(key=lambda item: item[0])
    fd, tmp_name = tempfile.mkstemp(dir=tar_gz_path.parent, prefix=f".{tar_gz_path.name}.", suffix=".canon.tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        with tmp.open("wb") as raw_fh:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=epoch, compresslevel=9) as gz:
                with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tout:
                    for name, data, norm_mode in entries:
                        ti = tarfile.TarInfo(name=name)
                        ti.size = len(data)
                        ti.mtime = epoch
                        ti.mode = norm_mode
                        ti.uid = 0
                        ti.gid = 0
                        ti.uname = ""
                        ti.gname = ""
                        tout.addfile(ti, io.BytesIO(data))
        os.replace(tmp, tar_gz_path)
    finally:
        tmp.unlink(missing_ok=True)
    return sha256_file(tar_gz_path)


def read_pyproject_version(repo_root: Path) -> str:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        raise PromotionError(f"pyproject.toml missing in {repo_root}")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"))
    if not match:
        raise PromotionError(f"version missing in {pyproject}")
    return match.group(1).strip()


def read_npm_package_version(repo_root: Path) -> str:
    pkg_json = repo_root / NPM_PACKAGE_REL / "package.json"
    if not pkg_json.is_file():
        raise PromotionError(f"npm package.json missing at {pkg_json}")
    data = parse_strict_json(pkg_json.read_bytes())
    ver = data.get("version")
    if not isinstance(ver, str) or not ver.strip():
        raise PromotionError(f"version missing in {pkg_json}")
    return ver.strip()


def read_workspace_release_digests(repo_root: Path, expected_version: str) -> tuple[str, str]:
    """Return (workspace_release_json_sha256, workspace_archive_sha256) verified for expected_version."""
    rel_path = repo_root / WORKSPACE_RELEASE_REL
    if not rel_path.is_file():
        raise PromotionError(f"workspace release receipt missing: {WORKSPACE_RELEASE_REL}")
    raw = rel_path.read_bytes()
    data = parse_strict_json(raw)
    manifest = data.get("manifest")
    if not isinstance(manifest, dict):
        raise PromotionError("workspace-release.json missing manifest object")
    if manifest.get("version") != expected_version:
        raise PromotionError(
            f"workspace-release.json version {manifest.get('version')!r} != expected {expected_version!r}"
        )
    archive_sha = str(manifest.get("sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", archive_sha):
        raise PromotionError("workspace-release.json missing valid manifest.sha256")
    pub_hex = str(data.get("public_key") or "")
    sig_hex = str(data.get("signature") or "")
    from tools.release_withdrawal import verify_ed25519
    canonical_manifest = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")
    verify_ed25519(pub_hex, canonical_manifest, sig_hex)
    return hashlib.sha256(raw).hexdigest(), archive_sha


def collect_candidate_artifacts(
    export_dir: Path,
    version: str,
    *,
    wheel_path: Path,
    sdist_path: Path,
    npm_tarball_path: Path | None = None,
    source_date_epoch: int | None = None,
) -> dict[str, Any]:
    """Compute exact candidate digests for export, wheel, sdist, workspace-release, and npm."""
    if source_date_epoch is not None:
        canonicalize_wheel(wheel_path, source_date_epoch)
        canonicalize_tar_gz(sdist_path, source_date_epoch)
        if npm_tarball_path is not None:
            canonicalize_tar_gz(npm_tarball_path, source_date_epoch)
    ws_rel_sha, ws_arch_sha = read_workspace_release_digests(export_dir, version)
    artifacts: dict[str, Any] = {
        "export_sha256": compute_export_sha256(export_dir),
        "wheel_filename": wheel_path.name,
        "wheel_sha256": sha256_file(wheel_path),
        "wheel_content_sha256": compute_archive_content_sha256(wheel_path),
        "sdist_filename": sdist_path.name,
        "sdist_sha256": sha256_file(sdist_path),
        "sdist_content_sha256": compute_archive_content_sha256(sdist_path),
        "workspace_release_sha256": ws_rel_sha,
        "workspace_archive_sha256": ws_arch_sha,
        "npm_package_sha256": compute_npm_package_sha256(export_dir / NPM_PACKAGE_REL),
    }
    if npm_tarball_path is not None:
        artifacts["npm_tarball_filename"] = npm_tarball_path.name
        artifacts["npm_tarball_sha256"] = sha256_file(npm_tarball_path)
        artifacts["npm_tarball_content_sha256"] = compute_archive_content_sha256(npm_tarball_path)
    return artifacts
