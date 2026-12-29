"""Install only signed program files. Keep the notes, model, vendor and snapshots separate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shutil
import tempfile
import zipfile

from ..atomic_temp import write_json_atomic
from ..cowork_staging import staging_root_for_write
from .._support.mount_rules import proven_off_all_mounts
from .._support import retired_vm_program, workspace_release as release


def destinations():
    from ..setup.workspaces import refresh_entries
    return [e for e in refresh_entries() if e.get("target") == "cowork-vm"
            and e.get("arch") == platform.machine() and Path(e["vault_path"]).is_dir()]


def journal(home):
    path = home / "workspace-switch.json"
    if proven_off_all_mounts(path, what="workspace switch record") != path:
        raise ValueError("Unsafe workspace switch record")
    return path


def _check_path(root, name):
    path = root / name
    if path.parent.resolve() != path.parent or root.resolve() != root:
        raise OSError("Redirected workspace folder")
    if path.is_symlink() and name != "brain":
        raise OSError(f"Redirected workspace file: {name}")
    return path


def _prepare(root, archive, manifest):
    # The archive has already passed the signature and length checks. Never
    # extract an archive-chosen pathname or apply its permissions.
    with zipfile.ZipFile(archive) as source:
        for name in manifest["files"]:
            path = _check_path(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            with source.open(name) as src, path.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            path.chmod(0o755 if name in release.PROGRAMS else 0o644)
    if bad := release.mismatch(root, manifest):
        raise ValueError(f"Staged file failed verification: {bad}")


def _paths(manifest):
    # Replace the generated engine as a directory so retired code cannot survive.
    return ["engine", *(n for n in manifest["files"] if not n.startswith("engine/"))]


def switch(home, root, archive, manifest):
    record = journal(home)
    history = json.loads(record.read_text(encoding="utf-8")) if record.exists() else []
    if any(item["root"] == str(root) for item in history):
        return
    root.mkdir(exist_ok=True, parents=True)
    tmp = Path(tempfile.mkdtemp(prefix=".update-", dir=root))
    try:
        _prepare(tmp / "next", archive, manifest)
        previous = {}
        for name in _paths(manifest):
            dest = _check_path(root, name)
            previous[name] = os.path.lexists(dest)
        history.append(dict(root=str(root), scratch=tmp.name, previous=previous))
        write_json_atomic(record, history)
    except BaseException:
        shutil.rmtree(tmp)
        raise
    for name, present in previous.items():
        dest = _check_path(root, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if present:
            saved = _check_path(tmp / "old", name)
            saved.parent.mkdir(parents=True, exist_ok=True)
            dest.replace(saved)
        _check_path(tmp / "next", name).replace(dest)
    if bad := release.mismatch(root, manifest):
        raise OSError(f"Installed file failed verification: {bad}")


def _undo(root, tmp, previous):
    for name, present in reversed(list(previous.items())):
        if name != "engine" and not release.safe_name(name):
            raise ValueError("Invalid switch record")
        dest = _check_path(root, name)
        saved = _check_path(tmp / "old", name)
        if present and not os.path.lexists(saved):
            continue  # interrupted before the first rename, or already restored
        if os.path.lexists(dest):
            spare = _check_path(tmp / "next", name)
            if os.path.lexists(spare):
                if not present:
                    continue
                raise OSError("Workspace changed during restoration")
            dest.replace(spare)
        if present:
            saved.replace(dest)


def finish(home, *, commit):
    """The host record is the authority. Never follow a recovery path from the VM."""
    record = home / "workspace-switch.json"
    if not record.exists():
        return
    record = journal(home)
    history = json.loads(record.read_text(encoding="utf-8"))
    roots = {staging_root_for_write(e["vault_path"], e.get("workspace_path") or None)
             for e in destinations()}
    cleanup = []
    for item in reversed(history):
        root = Path(item["root"])
        tmp = root / item["scratch"]
        if (root not in roots or tmp.parent != root or not tmp.name.startswith(".update-")
                or tmp.resolve() != tmp or not tmp.is_dir()):
            raise OSError("Workspace changed during update. Kept recovery files.")
        if not commit:
            _undo(root, tmp, item["previous"])
        cleanup.append((root, tmp))
    record.unlink()
    for root, tmp in cleanup:
        shutil.rmtree(tmp, ignore_errors=True)
        if commit:  # only now is there no way back to a release that needs it
            retired_vm_program.remove(root)


def needs_repair():
    from ..cowork_staging import staging_root

    manifest = release.installed()
    return bool(manifest and any(
        release.mismatch(staging_root(e["vault_path"], e.get("workspace_path") or None), manifest)
        for e in destinations()))


def verify_engine(manifest):
    from .._support.skill_pointers import guide_text
    from .._version import __version__

    package = Path(__file__).resolve().parents[1]
    for name, expected in manifest["files"].items():
        if name.startswith("engine/brain/"):
            path = package / name.removeprefix("engine/brain/")
            if path.resolve() != path or release.digest(path) != expected:
                raise ValueError(f"Installed file differs from the signed release: {name}")
    if manifest["version"] != __version__:
        raise ValueError("Unexpected running engine version")
    for skill in release.ALL_SKILLS:
        guide_text(skill)
