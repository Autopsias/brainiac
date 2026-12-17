"""Build the signed workspace download exclusively from a scanned public export."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile


def files(root):
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Redirected release input: {path.name}")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            yield path


def payload(root, version, shim):
    from brain._support.skill_pointers import ALL_SKILLS

    for p in files(root / "src/brain"):
        yield "engine/" + p.relative_to(root / "src").as_posix(), p.read_bytes()
    for name in ALL_SKILLS:
        bundle = root / "dist/cowork-skills" / f"{name}.skill"
        with zipfile.ZipFile(bundle) as z:
            if z.read(f"{name}/VERSION").decode().strip() != version:
                raise ValueError("Wrong bundle version")
        yield f"skills/{bundle.name}", bundle.read_bytes()
    sums = []
    for arch in ("aarch64", "x86_64"):
        binary = root / "dist" / f"brain-linux-{arch}"
        if binary.with_suffix(".version").read_text().strip() != version:
            raise ValueError("Wrong binary version")
        for path in (binary, binary.with_suffix(".version")):
            data = path.read_bytes()
            sums.append(f"{hashlib.sha256(data).hexdigest()}  {path.name}\n")
            yield f"bin/{path.name}", data
    yield "bin/SHA256SUMS", "".join(sorted(sums, key=lambda s: s.split()[1])).encode()
    yield "brain", shim.encode()
    for name in ("AGENTS.md", "docs/retrieval-knobs.md"):
        yield name, (root / name).read_bytes()
    yield "routines/cowork-session-prompt.md", (root / "docs/install/cowork-session-prompt.md").read_bytes()
    for name in ("vm-selftest.sh", "vm-boundary-probe.sh"):
        yield name, (root / "scripts" / name).read_bytes()


def sign_archive(path, members, version):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from brain._support import workspace_release as release

    hashes = {}
    with zipfile.ZipFile(path, "x", zipfile.ZIP_STORED) as archive:
        for name, data in members:
            if not release.safe_name(name) or name in hashes:
                raise ValueError(f"Invalid release path: {name}")
            archive.writestr(name, data)
            hashes[name] = hashlib.sha256(data).hexdigest()
    manifest = dict(format=1, version=version, files=hashes, size=path.stat().st_size,
                    sha256=release.digest(path))
    # A one-use key. Only the authenticated wheel supplies the verification key.
    key = Ed25519PrivateKey.generate()
    record = dict(manifest=manifest, public_key=key.public_key().public_bytes_raw().hex(),
                  signature=key.sign(release.signed_bytes(manifest)).hex())
    release.verify_archive(path, release.verify_receipt(record, version))
    return record


def verify_wheel(wheel, export, version):
    """Stop before publication if the wheel cannot verify the staged engine."""
    from brain._support import workspace_release as release

    name = "brain/_assets/workspace-release.json"
    receipt = (export / "src" / name).read_bytes()
    manifest = release.verify_receipt(json.loads(receipt), version)
    with zipfile.ZipFile(wheel) as package:
        if package.read(name) != receipt:
            raise ValueError("Wheel contains a different workspace release")
        for path, digest in manifest["files"].items():
            if path.startswith("engine/") and hashlib.sha256(
                    package.read(path.removeprefix("engine/"))).hexdigest() != digest:
                raise ValueError(f"Wheel and workspace differ: {path}")


def build(root, dest):
    """Run in a fresh interpreter, with only the clean export on the source path."""
    sys.path.insert(0, str(root / "src"))
    from brain._support.vendor_semantic_deps import SHIM_CONTENT
    from brain._version import __version__
    from brain._support.workspace_release import NAME

    subprocess.run([sys.executable, "-B", "tools/package_clients.py"], cwd=root, check=True)
    subprocess.run(["bash", "tools/build_brain_binary_linux.sh"], cwd=root, check=True)
    record = sign_archive(dest / NAME, payload(root, __version__, SHIM_CONTENT), __version__)
    (dest / "workspace-release.json").write_text(json.dumps(record, sort_keys=True) + "\n")


def prepare(export, cache):
    """Cache by complete export content so a resumed publish uses the identical signed bytes."""
    from brain._support import workspace_release as release
    from brain.doctor._common import _ssot_version

    digest = hashlib.sha256()
    for f in files(export):
        digest.update(f.relative_to(export).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(f.read_bytes()).digest())
    saved = cache / digest.hexdigest()
    if not saved.exists():
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            root = Path(tmp) / "build"
            shutil.copytree(export, root)
            out = Path(tmp) / "signed"
            out.mkdir()
            subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(root), str(out)],
                           cwd=root, check=True, timeout=3600)
            out.rename(saved)
    receipt = saved / "workspace-release.json"
    manifest = release.verify_receipt(json.loads(receipt.read_bytes()), _ssot_version(export))
    release.verify_archive(saved / release.NAME, manifest)
    dest = export / "src/brain/_assets" / receipt.name
    shutil.copyfile(receipt, dest)
    listing = export / "manifest.json"
    index = json.loads(listing.read_text())
    index["files"] = sorted(set(index["files"]) | {dest.relative_to(export).as_posix()})
    index["count"] = len(index["files"])
    listing.write_text(json.dumps(index, indent=2) + "\n")
    shutil.copyfile(saved / release.NAME, export.parent / release.NAME)


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]))
