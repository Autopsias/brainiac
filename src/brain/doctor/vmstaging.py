"""What ``brain doctor`` says about the files staged into a Cowork workspace.

Integrity is not freshness: any staged artifact needs a version marker that the host
can read WITHOUT executing it, or it cannot be checked at all.
"""
from __future__ import annotations

import io
import re
import os
import stat
import zipfile
import zlib
from pathlib import Path

from .._support import retired_vm_program
from ..atomic_temp import (
    put_file_nofollow as put_file_nofollow,
)
from ._common import CURRENT, NOT_DETECTABLE, STALE, UNKNOWN, WARN, _read_shared_text, _row


def check_retired_vm_program(registry_entries: list[dict]) -> list[dict]:
    """One row for each workspace that still holds the compiled program of 0.28.3 and
    older. An update deletes it, so a row means that the deletion failed."""
    rows = []
    for entry in registry_entries:
        root = None if entry.get("target") == "host" else _cowork_staging_root(entry)
        if root and (found := retired_vm_program.leftovers(root)):
            rows.append(_row(
                f"Retired VM program ({_cowork_vault_dir(entry)})", STALE,
                f"{len(found)} old file(s) in {root / 'bin'}; Brainiac does not use them",
                remediation="delete these files, or run /brainiac-update again"))
    return rows


# ---------------------------------------------------------------------------
# Staged Cowork WORKSPACES (moved out of doctor.py 2026-08-17)
#
# These live beside `check_retired_vm_program` because they answer the same
# question about the same tree: does what we staged into a workspace match
# SSOT. They were moved here when doctor.py grew past its size ratchet —
# splitting on the seam the module already had, rather than re-recording a
# baseline to absorb the growth.
# ---------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Surface 8 — staged Cowork workspaces (tools/workspace_registry.py entries)
# --------------------------------------------------------------------------

def _cowork_vault_dir(entry: dict) -> str:
    """The dir a cowork-vm entry's `.brain` actually lives under: the
    registry's ``vault_path`` — the same field ``cowork_workspace_install.sh``
    treats as ``$VAULT`` and the Cowork VM reads. ``workspace_path`` is the
    PARENT checkout dir; its own `.brain` (if any) is the unrelated host
    stage — reading it here is exactly the false-green bug (a stale
    cowork-vm engine at `vault_path/.brain` hid behind a current
    `workspace_path/.brain`). Falls back to ``workspace_path`` only if
    ``vault_path`` is absent (malformed/legacy entry)."""
    return entry.get("vault_path") or entry.get("workspace_path", "")


def _cowork_staging_root(entry: dict) -> Path:
    """The ``.brain`` this entry's VM actually executes, relocation included.

    Byte-identical to ``Path(_cowork_vault_dir(entry)) / ".brain"`` for every
    vault that still sits inside its workspace --- which is every vault today.
    It differs the moment one moves off the mount (VULN-3385): the notes go to a
    host-only location, the engine staging STAYS on the attached folder, and
    these three doctor surfaces were still looking under the vault. All three
    would have gone STALE --- a GATING status --- on the day the cutover
    completed, failing ``brain doctor`` and ``brain update`` while verifying the
    wrong side of the split (peer review, 2026-08-29).

    :func:`brain.cowork_staging.staging_root` is the ONE resolver; this is the
    registry-entry adapter for it, not a second copy of the rule.
    """
    from ..cowork_staging import staging_root

    return staging_root(_cowork_vault_dir(entry), entry.get("workspace_path") or None)


def _release_rows(entries):
    from .._support import workspace_release

    try:
        manifest = workspace_release.installed()
    except (OSError, RuntimeError, ValueError) as exc:
        return [_row("Workspace release files", UNKNOWN, str(exc))]
    if not manifest:
        return []
    rows = []
    roots = {_cowork_staging_root(e) for e in entries if e.get("target") == "cowork-vm"
             and Path(_cowork_vault_dir(e)).is_dir()}
    for root in sorted(roots):
        bad = workspace_release.mismatch(root, manifest)
        rows.append(_row(f"Workspace release files ({root})", STALE if bad else CURRENT,
                         f"missing or different: {bad}" if bad else "all signed files verified"))
    return rows


def check_staged_workspaces(registry_entries: list[dict], ssot: str) -> list[dict]:
    rows = _release_rows(registry_entries)
    for entry in registry_entries:
        if entry.get("target") == "host":
            continue  # host entries ARE the checkout; surfaces 1-4 already cover it
        vault_dir = _cowork_vault_dir(entry)
        surface = f"Staged workspace ({vault_dir})"
        stamp_path = _cowork_staging_root(entry) / "engine" / "brain" / "_version.py"
        # Pinned: the vault folder, .brain, engine and brain.
        state, text = _read_shared_text(stamp_path, 4)
        if state == "refused":
            rows.append(_row(surface, WARN, f"{stamp_path} was not read: {text}",
                             remediation="remove the planted entry, then run /brainiac-update"))
            continue
        if state == "missing":
            # "I cannot see it" vs "I looked, and it is not there": merging
            # them hid a real defect (2026-08-17) — the registry
            # claimed a Cowork workspace with no engine in it, so Cowork got
            # `brain: command not found` while host doctor said not-detectable.
            exists = Path(vault_dir).is_dir()
            rows.append(_row(
                surface, STALE if exists else NOT_DETECTABLE,
                (f"registry claims a Cowork workspace but NO engine is staged "
                 f"there ({stamp_path} missing)" if exists
                 else f"{vault_dir} not found — workspace may be gone"),
                remediation="/brainiac-cowork-setup"))
            continue
        m = re.search(r'(?m)^__version__ = "([^"]+)"$', text)
        if not m:
            rows.append(_row(surface, UNKNOWN, f"{stamp_path}: no __version__ line"))
            continue
        staged = m.group(1)
        if staged == ssot:
            rows.append(_row(surface, CURRENT, f"staged {staged} == SSOT {ssot}",
                             raw={"staged": staged}))
        else:
            rows.append(_row(surface, STALE, f"staged {staged} != SSOT {ssot}",
                             remediation="/brainiac-update", raw={"staged": staged}))
    return rows


# --------------------------------------------------------------------------
# Inspect each expected bundle for the installed release. Older engines may
# use another roster, so still check every marker when their version differs.
# The staged zips sit on the mount the untrusted VM writes and every doctor run
# reads one (F101), so each read is capped. Sized from the real bundles
# `build_cowork_zips` makes (14 skills, measured 2026-11-23): biggest zip 271 KB,
# 3 entries at most, VERSION is `x.y.z\n` (8 bytes), worst member ratio 2.7:1.
_SKILL_ZIP_MAX_BYTES = 2 * 1024 * 1024  # the bundle file, read into memory whole
_SKILL_MAX_ENTRIES = 64                 # entries per bundle (real: 3)
_SKILL_VERSION_MAX_BYTES = 64           # VERSION is echoed into the row: a version string, no more
_SKILL_MAX_RATIO = 100                  # uncompressed:compressed (real: 2.7; a deflate bomb: ~1000)


def _staged_skill_version(sample: Path) -> str | None:
    """The VERSION text of one staged bundle, or None when it has no VERSION
    member. Raises (the caller turns it into an UNKNOWN row) on a bundle over a
    cap or one zipfile cannot read. The header is judged first, so a bomb is
    refused unread; the read is bounded too, because a header can lie. Only
    stored/deflated members are read: lzma/bz2 streams can demand huge memory."""
    # O_NONBLOCK: opening a FIFO named *.skill must not wait for a writer. The type check, on the
    # open descriptor, keeps a directory or a planted link to a pipe or tty (/dev/stdin) from being
    # read: only a regular file is. The finally closes the descriptor on every exit, a refused type
    # included; fdopen does not own it (closefd=False).
    fd = os.open(sample, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("bundle is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            raw = fh.read(_SKILL_ZIP_MAX_BYTES + 1)
    finally:
        os.close(fd)
    # Every central-directory entry starts with this signature, so the count bounds
    # the entries before ZipFile() builds one ZipInfo per entry.
    if len(raw) > _SKILL_ZIP_MAX_BYTES or raw.count(b"PK\x01\x02") > _SKILL_MAX_ENTRIES:
        raise ValueError("bundle over the size or entry cap")
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        try:
            info = zf.getinfo(f"{sample.stem}/VERSION")
        except KeyError:
            return None
        if (info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or info.file_size > _SKILL_VERSION_MAX_BYTES
                or info.file_size > _SKILL_MAX_RATIO * info.compress_size):
            raise ValueError("VERSION member over the size or ratio cap, or not stored/deflated")
        with zf.open(info) as member:
            data = member.read(_SKILL_VERSION_MAX_BYTES + 1)
    if len(data) > _SKILL_VERSION_MAX_BYTES:
        raise ValueError("VERSION member over the size cap")
    return data.decode("utf-8").strip()


def check_staged_skill_bundles(registry_entries: list[dict], ssot: str) -> list[dict]:
    rows = []
    for entry in registry_entries:
        if entry.get("target") == "host":
            continue
        vault_dir = _cowork_vault_dir(entry)
        surface = f"Staged skill bundles ({vault_dir})"
        skills_dir = _cowork_staging_root(entry) / "skills"
        if not skills_dir.is_dir():
            # Same distinction as the engine row above.
            exists = Path(vault_dir).is_dir()
            rows.append(_row(
                surface, STALE if exists else NOT_DETECTABLE,
                f"{skills_dir} not found — "
                + ("no skill bundles staged" if exists else "workspace may be gone"),
                remediation="tools/cowork_workspace_install.sh"))
            continue
        rows.append(_bundle_row(skills_dir, surface, ssot))
    return rows


def _bundle_row(folder, surface, version):
    from .._support.skill_pointers import ALL_SKILLS
    from .._version import __version__

    fix = "tools/cowork_workspace_install.sh (re-stage engine + skills)"
    complete = version == __version__
    # Only this release's bundles can be repaired. Older releases have no local inventory.
    if complete:
        expected = (folder / f"{name}.skill" for name in sorted(ALL_SKILLS))
        files = [path for path in expected if os.path.lexists(path)]
    else:
        files = sorted(folder.glob("*.skill"))
    if not files and not complete:
        return _row(surface, NOT_DETECTABLE, f"no .skill bundles found in {folder}", remediation=fix)
    if len(files) > 128 or folder.is_symlink():
        return _row(surface, UNKNOWN, "unexpected bundle folder", remediation=fix)
    for path in files:
        try:
            if path.is_symlink():
                raise ValueError("bundle is not a regular file (link)")
            staged = _staged_skill_version(path)
        except (OSError, ValueError, EOFError, OverflowError, RuntimeError, MemoryError,
                zlib.error, zipfile.BadZipFile) as exc:
            return _row(surface, UNKNOWN, f"{path.name}: unreadable ({exc})", remediation=fix)
        if staged is None:
            return _row(surface, UNKNOWN, f"{path.name}: no VERSION marker", remediation=fix)
        if staged != version:
            return _row(surface, STALE, f"staged {staged} != SSOT {version} ({path.name})",
                        remediation=fix, raw={"staged": staged})
    missing = set(ALL_SKILLS) - {p.stem for p in files}
    if complete and missing:
        return _row(surface, STALE, "missing bundles: " + ", ".join(sorted(missing)), remediation=fix)
    return _row(surface, CURRENT, f"staged {version} == SSOT {version} ({len(files)} bundles)",
                raw={"staged": version})


# --------------------------------------------------------------------------
# Surface 10 — index / snapshot schema (per staged workspace, if a snapshot
# dir exists there) — separate row from the version stamp so a version-match
# with a schema skew is still visible.
# --------------------------------------------------------------------------
