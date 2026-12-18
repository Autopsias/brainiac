"""VM-facing staged artifacts: the frozen Linux ELFs, their freshness verdict,
and the ``brain doctor`` surface that reports them.

WHY THIS MODULE EXISTS (2026-08-16). The Cowork VM binary was the one staged
artifact with NO freshness check, and the knowledge about it was split in two:
``cowork_workspace_install.sh`` staged the ELFs, ``update.py`` did not, and
``doctor.py`` had no row for them. Each half looked complete on its own.

The concrete failure: ``cowork_workspace_install.sh``'s leg (a) is the ELFs,
while ``update.py``'s own "(a)" is the PYTHON SOURCE. Same letter, different
leg — so every ``brain update`` refreshed the engine, model and skills while
``.brain/bin/`` kept whatever binary was last staged by hand. A 0.17.0 binary
sat under a 0.20.12 engine for a month.

It stayed invisible because ``SHA256SUMS`` proves a binary is INTACT, never
that it is CURRENT, and the macOS host cannot execute a Linux ELF to ask its
version. Hence the ``.version`` marker written by
``tools/build_brain_binary.sh``: freshness has to be a file the host can read.

It was not cosmetic. ``tools/cowork_session_bootstrap.sh`` does
``ln -sfn bin/brain-linux-$(uname -m) $BRAIN_VAULT/.brain/brain`` and
PATH-prepends it, so the ELF OVERWRITES the zero-install shim and is what
``brain`` means inside a bootstrapped session. A stale one cannot read a newer
snapshot schema and falls back to HashEmbedder — a real-model index queried
with random vectors, and no error raised.

Generalised: integrity is not freshness. Any staged artifact needs a version
marker the host can read WITHOUT executing it, or it cannot be checked at all.
"""
from __future__ import annotations

import hashlib
import io
import re
import os
import stat
import tempfile
import zipfile
import zlib
from pathlib import Path
from typing import Any

from ._common import CURRENT, NOT_DETECTABLE, STALE, UNKNOWN, _row

ARCHES = ("x86_64", "aarch64")


def put_bytes_nofollow(dst: Path, data: bytes, mode: int | None = None) -> None:
    """Write ``data`` to ``dst`` without ever writing THROUGH a link at ``dst``.

    The staging folder is on the mount the untrusted Cowork VM can write to, so
    a symlink planted at a fixed name (F35) used to send the host's write and
    chmod to any file the owner can write. The bytes go to a fresh O_EXCL temp
    file beside ``dst`` and are renamed over it; a rename replaces the link
    itself, never its target. A link as ``dst``'s folder is refused.
    """
    if dst.parent.is_symlink():
        raise OSError(f"refusing to stage into a symlinked folder: {dst.parent}")
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            os.fchmod(out.fileno(), 0o644 if mode is None else mode)
        os.replace(tmp, dst)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def put_file_nofollow(src: Path, dst: Path, mode: int | None = None) -> None:
    """:func:`put_bytes_nofollow` of ``src``'s bytes."""
    put_bytes_nofollow(dst, Path(src).read_bytes(), mode)


def stage_vm_binaries(brain_dir: Path, dist: Path) -> dict:
    """Copy each frozen ELF, its ``.version`` marker, and rewrite SHA256SUMS.

    Regenerating the manifest is not optional: ``cowork_session_bootstrap.sh``
    verifies it before trusting a binary, so new ELFs under an old manifest
    would be REFUSED and the VM session would abort.
    """
    bin_dir = brain_dir / "bin"
    status: dict[str, Any] = {"shipped": 0, "versions": {}, "missing_version": []}
    staged_any = False
    for arch in ARCHES:
        src = dist / f"brain-linux-{arch}"
        if not src.is_file():
            continue
        bin_dir.mkdir(parents=True, exist_ok=True)
        dst = bin_dir / f"brain-linux-{arch}"
        put_file_nofollow(src, dst, 0o755)
        staged_any = True
        status["shipped"] += 1
        marker = src.with_name(src.name + ".version")
        dst_marker = bin_dir / f"brain-linux-{arch}.version"
        if marker.is_file():
            put_file_nofollow(marker, dst_marker)
            status["versions"][arch] = marker.read_text(encoding="utf-8").strip()
        else:
            # An ELF built before the marker existed. Drop any leftover marker
            # rather than let it vouch for a binary it does not describe.
            dst_marker.unlink(missing_ok=True)
            status["missing_version"].append(arch)

    if staged_any:
        lines = []
        for path in sorted(bin_dir.glob("brain-linux-*")):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            lines.append(f"{digest}  {path.name}")
        put_bytes_nofollow(bin_dir / "SHA256SUMS", ("\n".join(lines) + "\n").encode("utf-8"))
    return status


def vm_binaries_verdict(status: dict, ssot: str | None) -> tuple[bool, str]:
    """(ok, human detail) for a staged-binary set.

    A version that DISAGREES with SSOT is a definite defect and fails the
    re-stage. A MISSING marker does not: every ELF built before 2026-08-16
    lacks one, the ELFs are optional (a VM with python3 uses the shim), and the
    rebuild needs Docker — so failing hard would block the engine and skill
    legs that staged perfectly, on exactly the hosts least able to fix it. It
    is reported instead, and the doctor row below shows UNKNOWN on every run,
    so it can never be silent.
    """
    versions = set(status["versions"].values())
    if not versions:
        return True, "no versioned ELF staged"
    if versions == {ssot} and ssot is not None:
        return True, f"staged {ssot}"
    return False, (
        f"staged VM binary is {sorted(versions)} but SSOT is {ssot!r} — a bootstrapped "
        "VM session PATH-prefers this binary, so retrieval would silently run the old "
        "engine. Rebuild with tools/build_brain_binary_linux.sh"
    )


#: The markers sit on the mount the untrusted Cowork VM writes, and a marker's
#: text is echoed into the doctor row, so only a short, version-shaped string
#: from a regular file is accepted (the same shape alerts/staging.py accepts).
_VM_MARKER_MAX_BYTES = 64
_VM_MARKER_RE = re.compile(r"\d+\.\d+\.\d+[0-9A-Za-z.+-]{0,32}")


def _vm_marker_version(marker: Path) -> str | None:
    """The version in one ``.version`` marker, or None when the marker is a
    link, not a regular file, over the cap, or not a version string. A link is
    never followed: it would copy a host file into doctor output (F2)."""
    if marker.is_symlink():
        return None
    try:
        # O_NONBLOCK: a FIFO named *.version must not wait for a writer.
        fd = os.open(marker, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, _VM_MARKER_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if len(data) > _VM_MARKER_MAX_BYTES or not _VM_MARKER_RE.fullmatch(text):
        return None
    return text


def check_staged_vm_binaries(registry_entries: list[dict], ssot: str) -> list[dict]:
    """``brain doctor`` surface for ``.brain/bin/brain-linux-*``.

    An unversioned binary is UNKNOWN, never assumed current — that assumption
    is exactly what let a three-release-old ELF hide behind a passing
    SHA256SUMS check.
    """
    remediation = "tools/build_brain_binary_linux.sh, then /brainiac-update"
    rows = []
    for entry in registry_entries:
        if entry.get("target") == "host":
            continue
        vault_dir = _cowork_vault_dir(entry)
        surface = f"Staged VM binary ({vault_dir})"
        bin_dir = _cowork_staging_root(entry) / "bin"
        # Only the names the installers stage: any other entry name is VM-chosen text.
        elves = [
            bin_dir / f"brain-linux-{arch}" for arch in sorted(ARCHES)
            if os.path.lexists(bin_dir / f"brain-linux-{arch}")
        ] if bin_dir.is_dir() else []
        if not elves:
            # Legitimately optional: a VM with python3 runs the staged source
            # through the .brain/brain shim and needs no ELF at all.
            rows.append(_row(surface, NOT_DETECTABLE,
                             f"no frozen ELF staged in {bin_dir} — fine when the VM has "
                             "python3 (the .brain/brain shim runs the staged source)"))
            continue
        seen: dict[str, str] = {}
        unversioned = []
        unreadable = []
        for elf in elves:
            marker = elf.with_name(elf.name + ".version")
            if not os.path.lexists(marker):
                unversioned.append(elf.name)
            elif (version := _vm_marker_version(marker)) is None:
                unreadable.append(marker.name)
            else:
                seen[elf.name] = version
        if unversioned:
            rows.append(_row(
                surface, UNKNOWN,
                f"no .version marker for {', '.join(unversioned)} — built before the marker "
                "existed, so freshness cannot be proven (SHA256SUMS proves integrity only)",
                remediation=remediation,
                raw={"unversioned": unversioned, "versioned": seen}))
            continue
        if unreadable:
            # Never echo the marker's text: it is VM-written and failed the version check.
            rows.append(_row(
                surface, UNKNOWN,
                f"unreadable .version marker {', '.join(unreadable)} — not a regular file "
                "holding a version string, so freshness cannot be proven",
                remediation=remediation,
                raw={"unreadable": unreadable, "versioned": seen}))
            continue
        stale = {name: v for name, v in seen.items() if v != ssot}
        if stale:
            detail = ", ".join(f"{n}={v}" for n, v in sorted(stale.items()))
            rows.append(_row(
                surface, STALE,
                f"staged {detail} != SSOT {ssot} — a bootstrapped VM session PATH-prefers "
                "this binary over the shim, so retrieval silently runs the old engine",
                remediation=remediation, raw={"staged": seen}))
        else:
            rows.append(_row(surface, CURRENT,
                             f"staged {ssot} == SSOT {ssot} ({len(seen)} arch(es))",
                             raw={"staged": seen}))
    return rows


# ---------------------------------------------------------------------------
# Staged Cowork WORKSPACES (moved out of doctor.py 2026-08-17)
#
# These live beside `check_staged_vm_binaries` because they answer the same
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
        if not stamp_path.exists():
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
        text = stamp_path.read_text(encoding="utf-8")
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
