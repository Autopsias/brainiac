"""Mount-boundary rules: which trees a Cowork VM can reach, and proof of off-mount.

Import these through ``brain.config`` / ``brain.config_hostpaths``, which
re-export every name; a test that patches ``vm_visible_roots`` for the
``proven_off_*`` checks must patch this module.
"""
from __future__ import annotations

import os
from pathlib import Path

from .vault_paths import (
    HostPathUnsafe,
    VaultNotFoundError,
    brain_runtime_dir,
    vault_root,
)

#: Host-side declaration of the mount root(s), highest precedence. ``os.pathsep``
#: -separated, like every other multi-path env in this engine.
WORKSPACE_ROOT_ENV = "BRAIN_WORKSPACE_ROOT"

#: The host-private workspace registry the install/cowork-setup skills write
#: (``tools/workspace_registry.py``). It lives in the operator's home, NOT in
#: any workspace, so a VM cannot edit it — which is the whole reason the mount
#: boundary is read from here rather than from staging files on the mount.
_REGISTRY_HOME_ENV = "BRAINIAC_HOME"


def _declared_workspace_roots(vroot: Path) -> list[Path]:
    """Mount roots THIS HOST declares for ``vroot`` — never vault content.

    ``$BRAIN_WORKSPACE_ROOT`` wins outright when set; otherwise every
    ``workspace_path`` the workspace registry records for this vault. A
    missing/unreadable registry contributes nothing (the marker fallback in
    ``vm_visible_roots`` still applies) — it can only ever ADD roots."""
    raw = os.environ.get(WORKSPACE_ROOT_ENV, "")
    declared = [p for p in (part.strip() for part in raw.split(os.pathsep)) if p]
    if declared:
        return [Path(p).expanduser() for p in declared]
    home = os.environ.get(_REGISTRY_HOME_ENV) or str(Path.home() / ".brainiac")
    try:
        import json

        data = json.loads((Path(home).expanduser() / "workspaces.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out: list[Path] = []
    for entry in (data.get("entries") if isinstance(data, dict) else None) or []:
        if not isinstance(entry, dict) or not entry.get("workspace_path"):
            continue
        try:
            if Path(str(entry.get("vault_path"))).expanduser().resolve() != vroot:
                continue
        except (OSError, ValueError, TypeError):
            continue
        out.append(Path(str(entry["workspace_path"])).expanduser())
    return out


def vm_visible_roots(vault: str | os.PathLike[str] | None = None) -> list[Path]:
    """Every directory tree a Cowork VM session can reach on this host.

    Always the vault itself and its runtime dir. "Outside the vault" is not the
    same claim as "outside the mount": ``$BRAIN_INDEX_DIR`` can name a sibling
    of ``vault/`` inside the same mounted workspace and clear a vault-only check
    while sitting squarely on the mount. So the WORKSPACE ROOT counts too, and
    it comes from HOST-ONLY configuration — ``$BRAIN_WORKSPACE_ROOT`` or the
    workspace registry in the operator's home — because it is security
    evidence and the mount is the untrusted side.

    The workspace-install staging markers (``.brain/bin``, ``.brain/model``,
    ``.brain/vendor``) remain a fallback for an unregistered staged vault, but
    they may only ever WIDEN this set. Round 3 found the bug in the other
    direction: with the markers as the ONLY signal, a VM that deleted its own
    ``.brain/vendor`` shrank this list to ``[vault, runtime]``, after which a
    sibling ``$BRAIN_INDEX_DIR`` inside the same mount passed
    ``proven_off_mount`` — the exact case this arm exists to catch — and the
    writer lock, the anchor store and the approved queue all landed back on the
    mount. Attacker-writable file existence is not evidence; host configuration
    is. What stays open, recorded in ``docs/cos-ops.md``: a staged workspace
    that was never registered AND has had its markers deleted has no host-side
    boundary left to read, so it falls back to vault-only.

    ONE definition (it lives here, not in ``cos``, because ``config`` is what
    resolves the single-writer lock and cannot import ``cos``)."""
    vroot = vault_root(vault).resolve()
    runtime = brain_runtime_dir(vault).expanduser().resolve()
    roots = [vroot, runtime]
    for declared in _declared_workspace_roots(vroot):
        try:
            roots.append(declared.resolve())
        except OSError:
            continue
    if any((runtime / marker).exists() for marker in ("bin", "model", "vendor")):
        # A staged workspace: the mount root is the dir holding the vault (and,
        # for a relocated $BRAIN_RUNTIME_DIR, the one holding that).
        roots += [vroot.parent, runtime.parent]
    return roots


def proven_off_mount(d: Path, vault: str | os.PathLike[str] | None = None, *,
                     what: str) -> Path:
    """``d`` resolved and PROVEN outside every VM-visible root, or refused.

    Raises :class:`HostPathUnsafe` otherwise — a misconfigured
    ``$BRAIN_INDEX_DIR``, or a symlink that lands back on the mount
    (``resolve()`` follows those). ONE implementation: the approved queue, the
    attachment-anchor store (INT-04) and the single-writer lock (INT-05) all
    route through it, and a second copy of a verification rule is how the first
    one ends up subtly weaker."""
    d = d.expanduser().resolve()
    for root in vm_visible_roots(vault):
        if d == root or root in d.parents:
            raise HostPathUnsafe(
                f"{what} {d} resolves inside {root}, which a Cowork VM "
                f"session can reach. Point $BRAIN_INDEX_DIR at a host-only path "
                f"outside the workspace.")
    return d


def _env_vm_visible_roots() -> list[Path]:
    """VM-visible roots derivable from env config when no vault is selected."""
    roots: list[Path] = []
    raw_ws = os.environ.get(WORKSPACE_ROOT_ENV, "")
    for part in raw_ws.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser().resolve())
    raw_rt = os.environ.get("BRAIN_RUNTIME_DIR", "").strip()
    if raw_rt:
        rt = Path(raw_rt).expanduser().resolve()
        roots.append(rt)
        if any((rt / marker).exists() for marker in ("bin", "model", "vendor")):
            roots.append(rt.parent)
    return roots


def _read_registry_entries(reg_path: Path) -> list[dict]:
    """Load and validate registry entries from ``reg_path``, failing closed on corruption."""
    import json

    if reg_path.is_symlink():
        raise HostPathUnsafe(
            f"workspace registry {reg_path} is a symlink (cannot verify mount boundaries)"
        )
    try:
        raw_text = reg_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise HostPathUnsafe(
            f"unreadable workspace registry {reg_path} (cannot verify mount boundaries): {exc}"
        ) from exc
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise HostPathUnsafe(
            f"malformed workspace registry {reg_path} (cannot verify mount boundaries): {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise HostPathUnsafe(
            f"malformed workspace registry {reg_path}: expected JSON object"
        )
    entries = data.get("entries")
    if not isinstance(entries, list):
        raise HostPathUnsafe(
            f"malformed workspace registry {reg_path}: 'entries' must be a list"
        )
    return entries


def _parse_registry_entry_paths(entry: object, reg_path: Path) -> list[Path]:
    """Extract and resolve ``vault_path``/``workspace_path`` from one entry, failing closed."""
    if not isinstance(entry, dict):
        raise HostPathUnsafe(
            f"malformed workspace registry {reg_path}: non-object entry"
        )
    paths: list[Path] = []
    for key in ("vault_path", "workspace_path"):
        if key not in entry:
            continue
        raw = entry[key]
        if not isinstance(raw, str) or not raw.strip():
            raise HostPathUnsafe(
                f"malformed workspace registry {reg_path}: {key} must be a non-empty string"
            )
        try:
            paths.append(Path(raw).expanduser().resolve())
        except (OSError, ValueError, RuntimeError) as exc:
            raise HostPathUnsafe(
                f"malformed workspace registry {reg_path}: invalid {key} {raw!r}: {exc}"
            ) from exc
    if not paths:
        raise HostPathUnsafe(
            f"malformed workspace registry {reg_path}: entry missing vault_path/workspace_path"
        )
    return paths


def _registry_vm_visible_roots() -> list[Path]:
    """Read all vault/workspace paths from the host registry, failing closed on corruption."""
    home = os.environ.get(_REGISTRY_HOME_ENV) or str(Path.home() / ".brainiac")
    reg_path = Path(home).expanduser() / "workspaces.json"
    out: list[Path] = []
    for entry in _read_registry_entries(reg_path):
        out.extend(_parse_registry_entry_paths(entry, reg_path))
    return out


def all_registered_vm_visible_roots(
    vault: str | os.PathLike[str] | None = None,
) -> list[Path]:
    """Every VM-visible root for ``vault`` PLUS every vault/workspace in the host registry.

    Used for host-wide security files (such as the host-hooks allowlist) that
    apply across ALL vaults on the machine, so a path inside another registered
    vault's VM mount is rejected even when running against a different vault.
    When invoked without a vault (e.g. ``brain --help`` outside a vault dir),
    still inspects env overrides and every registered vault/workspace."""
    roots: list[Path] = []
    try:
        roots.extend(vm_visible_roots(vault))
    except VaultNotFoundError:
        if vault is not None and str(vault):
            raise
        roots.extend(_env_vm_visible_roots())
    seen: set[Path] = set()
    deduped: list[Path] = []
    for candidate in [*roots, *_registry_vm_visible_roots()]:
        if candidate not in seen:
            seen.add(candidate)
            deduped.append(candidate)
    return deduped


def _same_tree_entry(path: Path, root: Path) -> bool:
    """On macOS, resolve() alone can miss case and Unicode aliases."""
    try:
        registered = root.stat()
    except FileNotFoundError:
        return False
    for part in (path, *path.parents):
        try:
            if os.path.samestat(part.stat(), registered):
                return True
        except FileNotFoundError:
            continue
    return False


def proven_off_all_mounts(
    d: Path, vault: str | os.PathLike[str] | None = None, *, what: str,
) -> Path:
    """``d`` resolved and PROVEN outside every VM-visible root across all registered vaults."""
    d = d.expanduser().resolve()
    for root in all_registered_vm_visible_roots(vault):
        if d == root or root in d.parents or _same_tree_entry(d, root):
            raise HostPathUnsafe(
                f"{what} {d} resolves inside {root}, which a Cowork VM "
                f"session can reach. Move {what} to a host-only path "
                f"outside every workspace.")
    return d
