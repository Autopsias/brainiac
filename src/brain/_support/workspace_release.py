"""A signed, version-specific Cowork archive. The trusted wheel supplies the key.

Never read trust metadata from the archive, workspace, registry or release URL.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile
import urllib.request
import zipfile

from .._support.skill_pointers import ALL_SKILLS
from .._version import __version__

NAME = "brainiac-workspace.zip"
RECEIPT = Path(__file__).resolve().parents[1] / "_assets/workspace-release.json"
LIMIT = 384 * 1024 * 1024
PROGRAMS = ("brain", "vm-selftest.sh", "vm-boundary-probe.sh",
            "bin/brain-linux-aarch64", "bin/brain-linux-x86_64")
REQUIRED = {
    *PROGRAMS, "AGENTS.md", "docs/retrieval-knobs.md", "routines/cowork-session-prompt.md",
    "engine/brain/_version.py", "engine/brain/__init__.py", "bin/SHA256SUMS",
    *(name + ".version" for name in PROGRAMS if name.startswith("bin/")),
    *(f"skills/{name}.skill" for name in ALL_SKILLS),
}


def signed_bytes(manifest):
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")


def safe_name(name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        return False
    path = PurePosixPath(name)
    return (path.as_posix() == name and ".." not in path.parts and not path.is_absolute()
            and (name in REQUIRED or name.startswith("engine/brain/")))


def verify_receipt(data, version):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        manifest = data["manifest"]
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(data["public_key"]))
        key.verify(bytes.fromhex(data["signature"]), signed_bytes(manifest))
        files = manifest["files"]
        if (manifest["version"] != version or manifest["format"] != 1
                or not 0 < manifest["size"] <= LIMIT or not REQUIRED <= files.keys()
                or len(files) > 4096 or not all(safe_name(n) for n in files)):
            raise ValueError("wrong release or incomplete file list")
        return manifest
    except (InvalidSignature, KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError("Invalid signed workspace release") from exc


def _check_wheel_record():
    # Reject removal or replacement of the key and signature together. The
    # wheel was pinned by its publisher and SHA-256 before pip installed it.
    from importlib.metadata import distribution, PackageNotFoundError
    import base64

    try:
        dist = distribution("brainiac-cli")
    except PackageNotFoundError:
        return
    relative = "brain/_assets/workspace-release.json"
    if Path(dist.locate_file(relative)).resolve() != RECEIPT:
        return  # source checkout or isolated test
    entry = next((f for f in dist.files or [] if str(f) == relative), None)
    if entry is None and not RECEIPT.exists():
        return  # pre-transition wheel
    if not entry or not entry.hash or entry.hash.mode != "sha256":
        raise ValueError("Missing workspace manifest in wheel record")
    value = base64.urlsafe_b64encode(bytes.fromhex(digest(RECEIPT, 1024 * 1024)))
    if value.rstrip(b"=").decode() != entry.hash.value:
        raise ValueError("Workspace verification key differs from the installed wheel")


def installed():
    _check_wheel_record()
    if not RECEIPT.exists():
        return None  # development and pre-transition wheels
    from .._support.mount_rules import proven_off_all_mounts
    if proven_off_all_mounts(RECEIPT, what="release manifest") != RECEIPT:
        raise ValueError("Untrusted release manifest location")
    return verify_receipt(json.loads(RECEIPT.read_bytes()), __version__)


def digest(path, limit=LIMIT):
    if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular release file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Invalid file type or size")
        result = hashlib.sha256()
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            limit -= len(data)
            if limit < 0:
                raise ValueError("Release file exceeds size limit")
            result.update(data)
        return result.hexdigest()


def verify_archive(path, manifest):
    if path.stat().st_size != manifest["size"] or digest(path) != manifest["sha256"]:
        raise ValueError("Workspace archive digest mismatch")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if sorted(names) != sorted(manifest["files"]) or sum(i.file_size for i in archive.infolist()) > LIMIT:
            raise ValueError("Unexpected workspace archive members")
        for name in names:
            if not safe_name(name) or hashlib.sha256(archive.read(name)).hexdigest() != manifest["files"][name]:
                raise ValueError(f"Invalid workspace file: {name}")


def acquire(home, manifest):
    """Reuse only a fully verified host cache. A partial response never replaces it."""
    from .._support.mount_rules import proven_off_all_mounts
    cache = home / "workspace-downloads"
    if proven_off_all_mounts(cache, what="workspace downloads") != cache:
        raise ValueError("Unsafe workspace cache")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = cache / NAME
    if target.is_file() and not target.is_symlink():
        try:
            verify_archive(target, manifest)
            return target
        except (ValueError, zipfile.BadZipFile):
            pass
    url = f"https://github.com/Autopsias/brainiac/releases/download/v{__version__}/{NAME}"
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        part = Path(tmp) / NAME
        with urllib.request.urlopen(url, timeout=60) as response, part.open("xb") as out:
            remaining = manifest["size"]
            while data := response.read(1024 * 1024):
                remaining -= len(data)
                if remaining < 0:
                    raise ValueError("Oversized workspace download")
                out.write(data)
        verify_archive(part, manifest)
        os.replace(part, target)
    return target


def mismatch(root, manifest):
    """Check all program files against signed hashes, never a checksum from the mount."""
    if root.resolve() != root:
        return "redirected workspace"
    for name, expected in manifest["files"].items():
        file = root / name
        try:
            if name == "brain" and file.is_symlink() and os.readlink(file) in PROGRAMS[3:]:
                continue  # The bootstrap selects one of the separately verified ELF files.
            if file.resolve() != file or digest(file) != expected:
                return name
            if name in PROGRAMS and os.name != "nt" and not os.access(file, os.X_OK):
                return name
        except (OSError, RuntimeError, ValueError):
            return name
    return None
