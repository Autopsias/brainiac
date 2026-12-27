"""Build the signed workspace download exclusively from a scanned public export."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING
import zipfile

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


_SESSION_SIGNERS: dict[str, Ed25519PrivateKey] = {}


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


def _resolve_wheel_binding_signer(manifest_digest: str, trusted_pub: str, signer: Ed25519PrivateKey | None) -> Ed25519PrivateKey:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from tools.check_dependency_updates import ManifestError

    if signer is not None:
        if signer.public_key().public_bytes_raw().hex() != trusted_pub:
            raise ManifestError("Release signing key does not match trusted public key")
        return signer
    session_signer = _SESSION_SIGNERS.get(manifest_digest)
    if session_signer is not None:
        if session_signer.public_key().public_bytes_raw().hex() != trusted_pub:
            raise ManifestError("Release signing key does not match trusted public key")
        return session_signer
    # Resumed publish from an immutable cached signed manifest in a new process:
    # endorse the unchanged embedded manifest and wheel with a one-use binding key in memory.
    return Ed25519PrivateKey.generate()


def verify_wheel(wheel, export, version, *, signer=None):
    """Stop before publication if the wheel cannot verify the staged engine and dependency manifest."""
    from brain._support import workspace_release as release

    export_path = Path(export)
    name = "brain/_assets/workspace-release.json"
    receipt = (export_path / "src" / name).read_bytes()
    manifest = release.verify_receipt(json.loads(receipt), version)
    with zipfile.ZipFile(wheel) as package:
        if package.read(name) != receipt:
            raise ValueError("Wheel contains a different workspace release")
        for path, digest in manifest["files"].items():
            if path.startswith("engine/") and hashlib.sha256(
                    package.read(path.removeprefix("engine/"))).hexdigest() != digest:
                raise ValueError(f"Wheel and workspace differ: {path}")
    dep_manifest = export_path / "src/brain/_assets/dependency-manifest.json"
    if not dep_manifest.is_file():
        raise ValueError(f"Export missing required dependency manifest: {dep_manifest}")
    from tools.check_dependency_updates import (
        BINDING_FILENAME,
        BINDING_PUBKEY_FILENAME,
        MANIFEST_PUBKEY_FILENAME,
        ManifestError,
        create_release_binding,
        verify_manifest_record,
        verify_release_binding,
    )
    pyproject = export_path / "pyproject.toml"
    if not pyproject.is_file():
        raise ManifestError(f"Export missing required pyproject.toml: {pyproject}")
    dep_bytes = dep_manifest.read_bytes()
    dep_record = json.loads(dep_bytes)
    pub_file = export_path.parent / MANIFEST_PUBKEY_FILENAME
    if not pub_file.is_file():
        raise ManifestError(f"Missing trusted release public key file: {pub_file}")
    trusted_pub = pub_file.read_text(encoding="utf-8").strip()
    verify_manifest_record(
        dep_record,
        version,
        trusted_public_key=trusted_pub,
        pyproject_path=pyproject,
        wheel_path=Path(wheel),
    )
    manifest_digest = hashlib.sha256(dep_bytes).hexdigest()
    binding_signer = _resolve_wheel_binding_signer(manifest_digest, trusted_pub, signer)
    binding = create_release_binding(
        Path(wheel), dep_manifest, version, signer=binding_signer, manifest_public_key=trusted_pub,
    )
    verify_release_binding(binding, Path(wheel), dep_record, version, trusted_public_key=binding["public_key"])
    (export_path.parent / BINDING_FILENAME).write_text(
        json.dumps(binding, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (export_path.parent / BINDING_PUBKEY_FILENAME).write_text(binding["public_key"] + "\n", encoding="utf-8")


def prepare_dependency_manifest(export, cache, *, signer=None):
    """Build or reuse identical cached signed manifest bytes without storing private keys on disk."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from tools.check_dependency_updates import (
        MANIFEST_FILENAME,
        MANIFEST_PUBKEY_FILENAME,
        ManifestError,
        _verify_manifest_record_with_lock,
        build_unsigned_dependency_manifest,
        load_pyproject,
        sign_manifest,
        verify_manifest_record,
    )

    export_path = Path(export)
    pyproject = export_path / "pyproject.toml"
    version = str(load_pyproject(pyproject)["project"]["version"])
    key_digest = hashlib.sha256(pyproject.read_bytes() + b"\0" + version.encode()).hexdigest()
    cache_suffix = (
        f"-{signer.public_key().public_bytes_raw().hex()[:16]}" if signer is not None else ""
    )
    saved = Path(cache) / f"dep-manifest-{key_digest}{cache_suffix}"
    cached_signed = saved / MANIFEST_FILENAME
    if not cached_signed.is_file():
        Path(cache).mkdir(parents=True, exist_ok=True)
        unsigned_manifest, lock_data = build_unsigned_dependency_manifest(pyproject)
        active_signer = signer or Ed25519PrivateKey.generate()
        record = sign_manifest(unsigned_manifest, signer=active_signer)
        trusted_pub = record["public_key"]
        _verify_manifest_record_with_lock(
            record, version, trusted_public_key=trusted_pub, pyproject_path=pyproject, lock_data=lock_data,
        )
        record_text = json.dumps(record, indent=2, sort_keys=True) + "\n"
        saved.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=saved, prefix=f".{MANIFEST_FILENAME}.", suffix=".tmp", delete=False,
        ) as fh:
            fh.write(record_text)
            tmp_out = Path(fh.name)
        tmp_out.replace(cached_signed)
        _SESSION_SIGNERS[hashlib.sha256(record_text.encode("utf-8")).hexdigest()] = active_signer
    else:
        record_text = cached_signed.read_text(encoding="utf-8")
        record = json.loads(record_text)
        trusted_pub = str(record.get("public_key") or "")
        if signer is not None:
            if signer.public_key().public_bytes_raw().hex() != trusted_pub:
                raise ManifestError("Cached dependency manifest public key does not match supplied signer")
            _SESSION_SIGNERS[hashlib.sha256(record_text.encode("utf-8")).hexdigest()] = signer
        verify_manifest_record(record, version, trusted_public_key=trusted_pub, pyproject_path=pyproject)

    dest = export_path / "src/brain/_assets" / MANIFEST_FILENAME
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(record_text, encoding="utf-8")
    listing = export_path / "manifest.json"
    if listing.is_file():
        index = json.loads(listing.read_text(encoding="utf-8"))
        index["files"] = sorted(set(index["files"]) | {dest.relative_to(export_path).as_posix()})
        index["count"] = len(index["files"])
        listing.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    (export_path.parent / MANIFEST_FILENAME).write_text(record_text, encoding="utf-8")
    (export_path.parent / MANIFEST_PUBKEY_FILENAME).write_text(trusted_pub + "\n", encoding="utf-8")
    return dest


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


def prepare(export, cache, *, signer=None):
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
    prepare_dependency_manifest(export, cache, signer=signer)


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]))
