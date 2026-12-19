"""Checks that must survive a wheel switch inside the hourly maintain process."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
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


def _hash_env_files(files: dict[str, bytes], extra: dict[str, bytes] | None = None) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        data = files[rel]
        h.update(f"file\0{rel}\0{len(data)}\0".encode("utf-8") + data)
    if extra:
        for key in sorted(extra):
            data = extra[key]
            h.update(f"meta\0{key}\0{len(data)}\0".encode("utf-8") + data)
    return h.hexdigest()


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _read_regular_nofollow(path: Path) -> bytes | None:
    """Open ``path`` non-blocking with O_NOFOLLOW, require a regular file, and return its bytes."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read()
    except OSError:
        return None
    finally:
        os.close(fd)


def _scandir_sorted(directory: Path) -> list[os.DirEntry[str]]:
    """List directory entries sorted by name; return [] only on FileNotFoundError."""
    try:
        with os.scandir(directory) as it:
            return sorted(it, key=lambda e: e.name)
    except FileNotFoundError:
        return []


def _filter_walk_dirs(dp: Path, dirnames: list[str], *, reject_symlinks: bool) -> list[str] | None:
    kept: list[str] = []
    for d in sorted(dirnames):
        if d == "__pycache__":
            continue
        dinfo = os.lstat(dp / d)
        if stat.S_ISLNK(dinfo.st_mode):
            if reject_symlinks:
                return None
            continue
        if not stat.S_ISDIR(dinfo.st_mode):
            return None
        kept.append(d)
    return kept


def _read_walk_file(p: Path, *, reject_symlinks: bool) -> tuple[bool, bytes | None]:
    """Return ``(ok, bytes_or_none_if_skipped)``; ``ok=False`` fails the whole walk closed."""
    info = os.lstat(p)
    if stat.S_ISLNK(info.st_mode):
        return (not reject_symlinks), None
    if not stat.S_ISREG(info.st_mode):
        return False, None
    data = _read_regular_nofollow(p)
    return (data is not None), data


def _walk_regular_files(
    base: Path, subtree: Path, *, reject_symlinks: bool = False,
) -> dict[str, bytes] | None:
    """Collect regular non-cache files under ``subtree``; fail closed on any scan/read error."""
    files: dict[str, bytes] = {}
    if subtree.is_symlink():
        return None if reject_symlinks else {}
    for dirpath, dirnames, filenames in os.walk(subtree, followlinks=False, onerror=_raise_walk_error):
        dp = Path(dirpath)
        kept = _filter_walk_dirs(dp, dirnames, reject_symlinks=reject_symlinks)
        if kept is None:
            return None
        dirnames[:] = kept
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")) or name == ".DS_Store":
                continue
            p = dp / name
            ok, data = _read_walk_file(p, reject_symlinks=reject_symlinks)
            if not ok:
                return None
            if data is not None:
                files[p.relative_to(base).as_posix()] = data
    return files


def _lstat_optional(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _optional_real_dir(path: Path) -> tuple[bool, bool]:
    """Return ``(ok, exists)`` for a non-symlink directory; ``ok=False`` on symlink or non-dir."""
    info = _lstat_optional(path)
    if info is None:
        return True, False
    return (not stat.S_ISLNK(info.st_mode) and stat.S_ISDIR(info.st_mode)), True


def _candidate_site_packages(root: Path) -> list[Path] | None:
    sp_dirs: list[Path] = []
    ok_lib, has_lib = _optional_real_dir(root / "lib")
    if not ok_lib:
        return None
    if has_lib:
        for entry in _scandir_sorted(root / "lib"):
            if not entry.name.startswith("python"):
                continue
            if entry.is_symlink():
                return None
            if entry.is_dir(follow_symlinks=False):
                sp_dirs.append(Path(entry.path) / "site-packages")
    ok_win, has_win = _optional_real_dir(root / "Lib")
    if not ok_win:
        return None
    if has_win:
        sp_dirs.append(root / "Lib" / "site-packages")
    return sp_dirs


def _find_brain_packages(root: Path) -> list[Path] | None:
    """Locate ``brain`` packages under ``lib/python*/site-packages`` or ``Lib/site-packages`` fail-closed."""
    sp_dirs = _candidate_site_packages(root)
    if sp_dirs is None:
        return None
    pkg_roots: list[Path] = []
    for sp in sp_dirs:
        ok_sp, has_sp = _optional_real_dir(sp)
        if not ok_sp:
            return None
        if not has_sp:
            continue
        pkg = sp / "brain"
        ok_pkg, has_pkg = _optional_real_dir(pkg)
        if not ok_pkg:
            return None
        if has_pkg:
            pkg_roots.append(pkg)
    return pkg_roots


def _installed_engine_files(env: Path) -> dict[str, bytes] | None:
    """Collect installed ``brain`` package code, scheduling assets, dist-info, and launcher."""
    root = env.resolve()
    pkg_roots = _find_brain_packages(root)
    if pkg_roots is None or len(pkg_roots) > 1:
        return None
    if len(pkg_roots) == 1:
        pkg = pkg_roots[0]
        files = _walk_regular_files(root, pkg, reject_symlinks=True)
        if not files:
            return None
        for entry in _scandir_sorted(pkg.parent):
            if not (entry.name.startswith("brainiac_cli-") and entry.name.endswith(".dist-info")):
                continue
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                return None
            meta = _walk_regular_files(root, Path(entry.path), reject_symlinks=True)
            if meta is None:
                return None
            files.update(meta)
        for rel_bin in ("bin/brain", "Scripts/brain.exe"):
            launcher = root / rel_bin
            linfo = _lstat_optional(launcher)
            if linfo is None:
                continue
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                return None
            data = _read_regular_nofollow(launcher)
            if data is None:
                return None
            files[rel_bin] = data
        return files
    return _walk_regular_files(root, root, reject_symlinks=False)


def _launcher_binding(files: dict[str, bytes], env_root: Path, brain_bin: Path) -> dict[str, bytes] | None:
    """Bind ``brain_bin`` kind, scope, canonical target, and bytes under dedicated metadata keys."""
    binfo = _lstat_optional(brain_bin)
    if binfo is None:
        return None
    if stat.S_ISLNK(binfo.st_mode):
        target = brain_bin.resolve()
        try:
            rel = target.relative_to(env_root).as_posix()
        except ValueError:
            return None
        data = _read_regular_nofollow(target)
        if data is None or (rel in files and files[rel] != data):
            return None
        return {
            "brain_bin_kind": b"symlink",
            "brain_bin_scope": b"inside",
            "brain_bin_target": rel.encode("utf-8"),
            "brain_bin_bytes": data,
        }
    if not stat.S_ISREG(binfo.st_mode):
        return None
    data = _read_regular_nofollow(brain_bin)
    if data is None:
        return None
    try:
        rel = brain_bin.resolve().relative_to(env_root).as_posix()
    except ValueError:
        return {"brain_bin_kind": b"regular", "brain_bin_scope": b"outside", "brain_bin_bytes": data}
    if rel in files and files[rel] != data:
        return None
    return {
        "brain_bin_kind": b"regular",
        "brain_bin_scope": b"inside",
        "brain_bin_target": rel.encode("utf-8"),
        "brain_bin_bytes": data,
    }


def engine_release_digest(env_dir: Path | None, brain_bin: Path | None = None) -> str | None:
    """Compute a deterministic SHA-256 over the full installed engine package and launcher."""
    try:
        if env_dir is not None:
            ok_env, has_env = _optional_real_dir(env_dir)
            if not ok_env or not has_env:
                return None
            files = _installed_engine_files(env_dir)
            if not files:
                return None
            extra: dict[str, bytes] | None = None
            if brain_bin is not None:
                extra = _launcher_binding(files, env_dir.resolve(), brain_bin)
                if extra is None:
                    return None
            return _hash_env_files(files, extra)
        if brain_bin is not None:
            data = _read_regular_nofollow(brain_bin)
            return hashlib.sha256(data).hexdigest() if data is not None else None
    except OSError:
        return None
    return None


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
