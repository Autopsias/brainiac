"""The engine venv refresh and verified replacement-venv staging (RELEASE-09).

``update.py`` re-exports every legacy name here so ``brain.update.<name>``
remains both the call site and the monkeypatch target for existing callers.
"""
from __future__ import annotations

import ctypes
import errno
import hmac
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import sys
from typing import Any, Callable, Optional

from ..doctor import CHANNEL_PIP_USER, CHANNEL_PIPX, CHANNEL_PYPI_UV, CHANNEL_VENV_WHEEL, detect_install_channel
from ..setup.engine_source import (  # noqa: F401  (facade re-export)
    CLAUDE_HOME_ENV_VAR as CLAUDE_HOME_ENV_VAR,
    _owned_by_current_uid as _owned_by_current_uid,
    claude_home_default as claude_home_default,
    resolve_engine_source as resolve_engine_source,
)
from . import rollback
from ._recovery_files import replace_file
from .channels import probe_isolated_pip, refresh_engine_channel, resolve_base_python
from .plugins import _default_runner

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

STAGE_INSTALL_TIMEOUT_S = 1800


def _packaged_script(name: str, engine_src: Optional[Path] = None) -> Optional[Path]:
    """Resolve a bundled script (``vm-selftest.sh``, ``brainiac-alerts.sh``)
    from either the packaged wheel mirror (``brain/_assets/scripts/``) or the
    checkout's own ``scripts/`` original — first hit wins. Returns None if
    neither exists."""
    candidates: list[Path] = []
    try:
        from importlib.resources import files
        candidates.append(Path(str(files("brain") / "_assets" / "scripts" / name)))
    except Exception:  # fail-open: packaged script is optional; other candidates follow  # noqa: BLE001 — skips the packaged candidate and tries the engine_src ones
        pass
    if engine_src is not None:
        candidates.append(engine_src / "src" / "brain" / "_assets" / "scripts" / name)
        candidates.append(engine_src / "scripts" / name)
    for c in candidates:
        if c.is_file():
            return c
    return None


def _venv_bin(venv_dir: Path, name: str) -> Path:
    """Path to an executable inside a venv, cross-platform."""
    if os.name == "nt":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def _copy_verified_wheel(wheel_path: Path, dest_dir: Path, expected_sha256: str) -> Path:
    """Copy a non-symlink wheel into ``dest_dir`` while verifying its SHA-256 on the copied bytes."""
    from . import _dep_metadata as dm, dependencies
    dest = dest_dir / wheel_path.name
    fh, digest, _ = dm.copy_regular_verified(wheel_path, dest_path=dest)
    fh.close()
    if not hmac.compare_digest(digest, expected_sha256):
        dest.unlink(missing_ok=True)
        raise dependencies.DependencyUpdateError(
            "Primary wheel digest changed during staging copy", code="bad_wheel_hash",
        )
    return dest


def _root_path_variants(old_root: Path, *, is_win: bool) -> list[str]:
    raw_forms = {str(old_root)}
    try:
        raw_forms.add(str(old_root.resolve()))
    except OSError:
        pass
    if is_win:
        expanded: set[str] = set()
        for item in raw_forms:
            expanded.add(item)
            expanded.add(item.replace("/", "\\"))
            expanded.add(item.replace("\\", "/"))
        raw_forms = expanded
    return sorted((s for s in raw_forms if s), key=len, reverse=True)


def _replace_root_bytes(data: bytes, variants: list[bytes], new_bytes: bytes, *, ignore_case: bool) -> bytes:
    out = data
    for old_b in variants:
        if ignore_case:
            out = re.sub(re.escape(old_b), lambda _m: new_bytes, out, flags=re.IGNORECASE)
        elif old_b in out:
            out = out.replace(old_b, new_bytes)
    return out


def _relocate_windows_exe(raw: bytes, variants: list[bytes], new_bytes: bytes) -> bytes:
    if raw.endswith(b"UVTR") and len(raw) >= 9:
        kind = raw[-5:-4]
        plen = int.from_bytes(raw[-9:-5], "little")
        if 0 < plen <= len(raw) - 9:
            pbytes = raw[-9 - plen : -9]
            updated = _replace_root_bytes(pbytes, variants, new_bytes, ignore_case=True)
            if updated != pbytes:
                return raw[: -9 - plen] + updated + len(updated).to_bytes(4, "little") + kind + b"UVTR"
    if raw.startswith(b"MZ"):
        zip_pos = raw.find(b"PK\x03\x04")
        if zip_pos < 0:
            zip_pos = raw.find(b"PK\x05\x06")
        if zip_pos > 0:
            sb_pos = raw.rfind(b"#!", 0, zip_pos)
            if sb_pos >= 0:
                shebang = raw[sb_pos:zip_pos]
                updated_sb = _replace_root_bytes(shebang, variants, new_bytes, ignore_case=True)
                if updated_sb != shebang:
                    return raw[:sb_pos] + updated_sb + raw[zip_pos:]
    return raw


def _contains_staging_root(raw: bytes, str_variants: list[str], *, is_win: bool) -> bool:
    hay_utf8 = raw.lower() if is_win else raw
    for variant in str_variants:
        needle = variant.lower().encode("utf-8") if is_win else variant.encode("utf-8")
        if needle in hay_utf8:
            return True
        if is_win:
            u16_lo = variant.lower().encode("utf-16-le")
            u16_hi = variant.upper().encode("utf-16-le")
            if u16_lo in raw or u16_hi in raw or variant.encode("utf-16-le") in raw:
                return True
    return False


def _relocate_venv_launchers(
    venv_dir: Path, old_root: Path, new_root: Path, *, windows: bool | None = None,
) -> None:
    """Relocate POSIX scripts and Windows `.exe` launchers from ``old_root`` to ``new_root``, fail-closed."""
    is_win = (os.name == "nt") if windows is None else windows
    scripts_dir = venv_dir / ("Scripts" if is_win else "bin")
    if not scripts_dir.is_dir() or scripts_dir.is_symlink():
        return
    str_variants = _root_path_variants(old_root, is_win=is_win)
    byte_variants = [v.encode("utf-8") for v in str_variants]
    new_str = str(new_root).replace("/", "\\") if is_win else str(new_root)
    new_bytes = new_str.encode("utf-8")
    for entry in sorted(scripts_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            continue
        raw = entry.read_bytes()
        updated = raw
        if raw.startswith(b"#!"):
            lines = raw.splitlines(keepends=True)
            head = b"".join(lines[:3])
            new_head = _replace_root_bytes(head, byte_variants, new_bytes, ignore_case=is_win)
            if new_head != head:
                updated = new_head + b"".join(lines[3:])
        elif is_win and entry.suffix.lower() == ".exe":
            updated = _relocate_windows_exe(raw, byte_variants, new_bytes)
        elif entry.name.lower().startswith(("activate", "deactivate")) and b"\x00" not in raw:
            updated = _replace_root_bytes(raw, byte_variants, new_bytes, ignore_case=is_win)
        if updated != raw:
            mode = entry.stat().st_mode
            tmp = entry.with_name(f".{entry.name}.rewritten")
            tmp.write_bytes(updated)
            tmp.chmod(mode)
            os.replace(tmp, entry)
        if _contains_staging_root(updated, str_variants, is_win=is_win):
            raise OSError(f"Launcher {entry.name} still retains staging path after relocation")


def _rewrite_venv_shebangs(
    venv_dir: Path, old_root: Path, new_root: Path, *, windows: bool | None = None,
) -> None:
    """Compatibility alias for cross-platform launcher relocation."""
    _relocate_venv_launchers(venv_dir, old_root, new_root, windows=windows)


def _installer_cmd(
    base_python: Path, staged_python: Path, run: Runner, *, prefer_uv: bool = True,
) -> tuple[list[str], str]:
    """Select an isolated wheel installer (``uv pip`` or ``pip --isolated --python ... install``) without seeding."""
    from . import dependencies
    uv_bin = shutil.which("uv") if prefer_uv else None
    if uv_bin:
        return [uv_bin, "pip", "install", "--no-config", "--python", str(staged_python)], "uv"
    seen: set[str] = set()
    for candidate in (base_python, Path(sys.executable)):
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        pip_cmd = probe_isolated_pip(candidate, staged_python, run)
        if pip_cmd is not None:
            return pip_cmd, "pip"
    raise dependencies.DependencyUpdateError(
        "No isolated uv or pip (--python) installer available for staged replacement venv",
        code="stage_install_failed",
    )


def _create_fresh_venv(
    base_python: Path, staged_venv: Path, run: Runner, *, prefer_uv: bool,
) -> None:
    """Create a clean, unseeded replacement venv (never installs unreviewed seed packages)."""
    from . import dependencies
    uv_bin = shutil.which("uv") if prefer_uv else None
    if uv_bin:
        cmd = [uv_bin, "venv", "--no-config", "--no-python-downloads", "--python", str(base_python), str(staged_venv)]
    else:
        cmd = [str(base_python), "-m", "venv", "--without-pip", str(staged_venv)]
    try:
        proc = run(cmd, cwd=str(staged_venv.parent), timeout=STAGE_INSTALL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise dependencies.DependencyUpdateError(
            f"Replacement venv creation failed: {exc}", code="stage_install_failed",
        ) from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise dependencies.DependencyUpdateError(
            f"Replacement venv creation exited {proc.returncode}: {err}", code="stage_install_failed",
        )


def _run_hashed_install(
    installer: list[str], kind: str, *, req_file: Path, verified_wheel: Path,
    wheelhouse_dir: Path | None, index_url: str | None, offline: bool, cwd: Path, run: Runner,
) -> None:
    from . import dependencies
    cache_flag = "--no-cache" if kind == "uv" else "--no-cache-dir"
    if wheelhouse_dir is not None:
        source_flags = ["--no-index", "--find-links", str(wheelhouse_dir)]
    elif offline:
        raise dependencies.DependencyUpdateError(
            "Offline host has no verified local wheelhouse for dependency staging",
            code="offline_missing_artifact",
        )
    elif index_url:
        source_flags = ["--index-url", index_url]
    else:
        raise dependencies.DependencyUpdateError(
            "Refusing uncontrolled public-index install without verified wheelhouse or index_url",
            code="offline_missing_artifact",
        )
    offline_flags = ["--offline"] if offline and kind == "uv" else []
    dep_cmd = [
        *installer, cache_flag, "--no-deps", "--require-hashes", "--only-binary", ":all:",
        *source_flags, *offline_flags, "-r", str(req_file),
    ]
    wheel_cmd = [*installer, cache_flag, "--no-deps", "--no-index", *offline_flags, str(verified_wheel)]
    for label, cmd in (("dependencies", dep_cmd), ("primary wheel", wheel_cmd)):
        try:
            proc = run(cmd, cwd=str(cwd), timeout=STAGE_INSTALL_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as exc:
            raise dependencies.DependencyUpdateError(
                f"Staged {label} install failed: {exc}", code="stage_install_failed",
            ) from exc
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[-400:]
            code = "bad_dependency_hash" if "hash" in err.lower() else "stage_install_failed"
            raise dependencies.DependencyUpdateError(
                f"Staged {label} install exited {proc.returncode}: {err}", code=code,
            )


def _assert_matching_runtime(
    python_path: Path, run: Runner, *, expected_python: str, expected_platform: str, label: str,
) -> dict[str, Any]:
    """Verify ``python_path`` matches the verified ``(python, platform)`` before or after venv creation."""
    from . import dependencies
    actual = dependencies.detect_runtime_target(python_path, run)
    if actual["python"] != expected_python or actual["platform"] != expected_platform:
        raise dependencies.DependencyUpdateError(
            f"{label} py{actual['python']}/{actual['platform']} does not match "
            f"verified runtime py{expected_python}/{expected_platform}",
            code="runtime_mismatch",
        )
    return actual


def _preserve_channel_registration(env_dir: Path, staged_venv: Path, *, channel: str, target_version: str) -> None:
    """Carry over non-symlink channel registration files so future updates keep working without seeding."""
    from . import _dep_metadata as dm
    if channel == CHANNEL_PYPI_UV:
        dm.preserve_uv_tool_registration(env_dir, staged_venv, target_version)
    elif channel == CHANNEL_PIPX:
        dm.preserve_pipx_registration(env_dir, staged_venv, target_version)


def stage_replacement_venv(
    env_dir: Path, *, verified_release: dict[str, Any], selected: dict[str, Any], wheel_path: Path,
    target_version: str, run: Runner, base_python: Path, channel: str = CHANNEL_VENV_WHEEL,
    wheelhouse_dir: Path | None = None, index_url: str | None = None, offline: bool = False, prefer_uv: bool = True,
) -> dict[str, Any]:
    """Build and populate a fresh replacement venv on the same filesystem without mutating ``env_dir``."""
    from . import dependencies
    _assert_matching_runtime(
        base_python, run, expected_python=selected["python"],
        expected_platform=selected["platform"], label="Base interpreter",
    )
    if wheelhouse_dir is None and offline:
        raise dependencies.DependencyUpdateError(
            "Offline host has no verified local wheelhouse for dependency staging",
            code="offline_missing_artifact",
        )
    staging_root = env_dir.parent / f".{env_dir.name}.stage-{os.getpid()}-{secrets.token_hex(4)}"
    staged_venv = staging_root / "venv"
    artifacts_dir = staging_root / "artifacts"
    try:
        staging_root.mkdir(mode=0o700, parents=True, exist_ok=False)
    except OSError as exc:
        raise dependencies.DependencyUpdateError(f"Could not create staging directory: {exc}", code="stage_install_failed") from exc
    try:
        artifacts_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        verified_wheel = _copy_verified_wheel(wheel_path, artifacts_dir, verified_release["wheel_sha256"])
        private_wh: Path | None = None
        if wheelhouse_dir is not None:
            private_wh = staging_root / "verified-wheelhouse"
            dependencies.verify_wheelhouse_artifacts(
                wheelhouse_dir,
                selected["packages"],
                python_version=selected["python"],
                platform_id=selected["platform"],
                primary_wheel=verified_wheel,
                primary_version=target_version,
                primary_wheel_sha256=verified_release["wheel_sha256"],
                extras=selected["extras"],
                dest_dir=private_wh,
            )
        _create_fresh_venv(base_python, staged_venv, run, prefer_uv=prefer_uv)
        staged_python = rollback._env_python(staged_venv)
        _assert_matching_runtime(
            staged_python, run, expected_python=selected["python"],
            expected_platform=selected["platform"], label="Staged interpreter",
        )
        installer, kind = _installer_cmd(base_python, staged_python, run, prefer_uv=prefer_uv)
        req_file = artifacts_dir / "requirements-verified.txt"
        req_file.write_text(selected["requirements_text"], encoding="utf-8")
        _run_hashed_install(
            installer, kind, req_file=req_file, verified_wheel=verified_wheel,
            wheelhouse_dir=private_wh, index_url=index_url, offline=offline,
            cwd=staging_root, run=run,
        )
        (staged_venv / dependencies.EXTRAS_RECORD_FILENAME).write_text(
            json.dumps({
                "extras": selected["extras"],
                "version": target_version,
                "release_kind": verified_release["release_kind"],
                "dependency_revision": verified_release.get("dependency_revision"),
                "manifest_sha256": verified_release.get("manifest_sha256"),
            }, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _preserve_channel_registration(env_dir, staged_venv, channel=channel, target_version=target_version)
    except Exception:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise
    return {
        "staging_root": staging_root,
        "staged_venv": staged_venv,
        "staged_python": staged_python,
        "staged_brain": _venv_bin(staged_venv, "brain"),
        "installer_kind": kind,
    }


def verify_staged_venv(
    staged_venv: Path, *, selected: dict[str, Any], target_version: str, run: Runner,
    vault: str | None, baseline_read: dict[str, Any] | None, guide_skill: str = "kb-curator",
    extra_verify: Callable[[Path, Path], dict[str, Any]] | None = None, brain_bin: Path | None = None,
) -> dict[str, Any]:
    """Verify staged inventory, real transitive METADATA closure, version, query, and guide read."""
    from . import dependencies
    dists = dependencies.inspect_env_distributions(staged_venv)
    inventory = {name: str(info["version"]) for name, info in sorted(dists.items())}
    installed_engine = inventory.get(dependencies.canonical_name(dependencies.PRIMARY_PACKAGE_NAME))
    if installed_engine != target_version:
        return {"ok": False, "code": "stage_verify_failed", "reason": f"staged engine version is {installed_engine!r}, expected {target_version!r}", "inventory": inventory}
    mismatches = {
        pkg: {"installed": inventory.get(pkg), "expected": spec["version"]}
        for pkg, spec in selected["packages"].items() if inventory.get(pkg) != spec["version"]
    }
    if mismatches:
        return {"ok": False, "code": "stage_verify_failed", "reason": f"staged inventory mismatch for {sorted(mismatches)[:5]}", "mismatches": mismatches, "inventory": inventory}
    try:
        dependencies.verify_real_dependency_closure(
            dists, python_version=selected["python"], platform_id=selected["platform"],
            extras=selected["extras"], expected_packages=selected["packages"], strict_no_extras=True,
        )
    except dependencies.DependencyUpdateError as exc:
        return {"ok": False, "code": exc.code, "reason": str(exc), "inventory": inventory}
    staged_brain = brain_bin if brain_bin is not None else _venv_bin(staged_venv, "brain")
    query_res = rollback.known_read(staged_brain, run, vault=vault, baseline=baseline_read)
    seen_ver = (str(query_res.get("version") or "").split() or [""])[-1]
    if not query_res.get("ok") or seen_ver != target_version:
        return {"ok": False, "code": "incompatible_upgrade", "reason": query_res.get("reason") or f"staged engine version {seen_ver!r} != {target_version!r}", "inventory": inventory, "query": query_res, "launcher": str(staged_brain)}
    guide_res = dependencies.check_guide_read(staged_brain, run, skill=guide_skill)
    if not guide_res.get("ok"):
        return {"ok": False, "code": "incompatible_upgrade", "reason": guide_res.get("reason") or "staged guide read failed", "inventory": inventory, "query": query_res, "guide": guide_res, "launcher": str(staged_brain)}
    extra_res = extra_verify(staged_venv, staged_brain) if extra_verify is not None else {"ok": True}
    if not isinstance(extra_res, dict) or not extra_res.get("ok"):
        reason = str(extra_res.get("reason") or "staged compatibility verification failed") if isinstance(extra_res, dict) else "staged compatibility verification returned invalid result"
        return {"ok": False, "code": "incompatible_upgrade", "reason": reason, "inventory": inventory, "query": query_res, "guide": guide_res, "extra_verify": extra_res, "launcher": str(staged_brain)}
    return {"ok": True, "inventory": inventory, "query": query_res, "guide": guide_res, "extra_verify": extra_res, "launcher": str(staged_brain)}


class _AtomicSwapUnavailable(OSError):
    """Raised when the host OS or filesystem lacks single-syscall directory exchange."""


_LINUX_SYS_RENAMEAT2 = {"x86_64": 316, "amd64": 316, "aarch64": 276, "arm64": 276}
_EXCHANGE_UNSUPPORTED_ERRNOS = frozenset({
    errno.ENOSYS, getattr(errno, "ENOTSUP", errno.ENOSYS), getattr(errno, "EOPNOTSUPP", errno.ENOSYS), errno.EINVAL,
})


def _call_dir_exchange_syscall(libc: Any, src_b: bytes, dst_b: bytes) -> int | None:
    if sys.platform == "darwin":
        sym, at_fdcwd, flags = "renameatx_np", -2, 0x00000002
    elif sys.platform.startswith("linux"):
        sym, at_fdcwd, flags = "renameat2", -100, 2
    else:
        return None
    fn = getattr(libc, sym, None)
    if fn is not None:
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        ctypes.set_errno(0)
        return int(fn(at_fdcwd, src_b, at_fdcwd, dst_b, flags))
    nr = _LINUX_SYS_RENAMEAT2.get(platform.machine().lower()) if sys.platform.startswith("linux") else None
    sysfn = getattr(libc, "syscall", None) if nr is not None else None
    if sysfn is None:
        return None
    sysfn.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_char_p, ctypes.c_long, ctypes.c_char_p, ctypes.c_ulong]
    sysfn.restype = ctypes.c_long
    ctypes.set_errno(0)
    return int(sysfn(nr, -100, src_b, -100, dst_b, 2))


def _try_atomic_dir_exchange(staged_venv: Path, env_dir: Path) -> bool:
    """Exchange two real directories in one syscall on macOS/Linux; return False only if unsupported."""
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return False
    rc = _call_dir_exchange_syscall(ctypes.CDLL(None, use_errno=True), os.fsencode(staged_venv), os.fsencode(env_dir))
    if rc is None:
        return False
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in _EXCHANGE_UNSUPPORTED_ERRNOS:
        return False
    raise OSError(err, os.strerror(err), str(staged_venv), None, str(env_dir))


def _probe_atomic_dir_exchange(parent_dir: Path) -> bool:
    """Probe single-syscall directory exchange on ``parent_dir``'s filesystem using throwaway dirs."""
    tok = secrets.token_hex(4)
    a, b = parent_dir / f".swap-probe-a-{tok}", parent_dir / f".swap-probe-b-{tok}"
    a.mkdir()
    b.mkdir()
    try:
        return _try_atomic_dir_exchange(a, b)
    finally:
        shutil.rmtree(a, ignore_errors=True)
        shutil.rmtree(b, ignore_errors=True)


def _atomic_swap_refusal() -> dict[str, Any]:
    return {
        "ok": False, "error_code": "atomic_swap_unavailable", "refusal_code": "atomic_swap_unavailable",
        "action_required": "Run `brain update` interactively when no engine job is running.",
        "detail": "nothing installed: this platform or filesystem does not support atomic directory exchange; refusing to remove the working environment before its replacement is in place",
        "rollback": {"kept": False, "used": False, "live_untouched": True},
    }


def _swap_env_dirs(staged_venv: Path, env_dir: Path) -> str:
    """Swap ``staged_venv`` into ``env_dir`` via single-syscall atomic exchange only.

    Platforms and filesystems lacking atomic directory exchange (for example Windows NTFS,
    which has no non-deprecated swap for populated directories, plus FAT/exFAT/NFS) fail
    closed with ``_AtomicSwapUnavailable`` so ``env_dir`` is never left absent mid-switch.
    """
    if rollback._is_link(staged_venv) or rollback._is_link(env_dir) or not staged_venv.is_dir() or not env_dir.is_dir():
        raise OSError("Environment swap requires two real non-symlink directories")
    if _try_atomic_dir_exchange(staged_venv, env_dir):
        return "atomic_exchange"
    raise _AtomicSwapUnavailable(getattr(errno, "ENOTSUP", errno.ENOSYS), "atomic directory exchange is unavailable on this platform or filesystem", str(staged_venv), None, str(env_dir))


def _rollback_detail(from_version: str, reason: str, back: dict[str, Any]) -> str:
    if back.get("restored"):
        return f"switched back to {from_version}: {reason}"
    err = back.get("restore_error") or back.get("reason") or "restore failed"
    return (
        f"the switch back to {from_version} FAILED ({err}); "
        f"the kept copy stays for the next run. Cause: {reason}"
    )


def _rollback_after_switch(
    brainiac_home: Path, env_dir: Path, live_brain: Path, run: Runner, *,
    vault: str | None, baseline_read: dict[str, Any], guide_skill: str, reason: str, forced: bool,
) -> dict[str, Any]:
    from . import dependencies
    back: dict[str, Any] = {"kept": True, "used": True, "forced": forced, "reason": reason}
    try:
        restored = rollback.restore(brainiac_home)
        if isinstance(restored, dict):
            back.update(restored)
        else:
            back.update(restored=False, restore_error="restore returned invalid result")
    except Exception as exc:  # noqa: BLE001 — capture any restore error so callers see restored=False
        back.update(restored=False, restore_error=f"{type(exc).__name__}: {exc}")
    if back.get("restored"):
        back["restored_query"] = rollback.known_read(live_brain, run, vault=vault, baseline=baseline_read)
        back["restored_guide"] = dependencies.check_guide_read(live_brain, run, skill=guide_skill)
        try:
            back["restored_inventory"] = dependencies.inspect_env_inventory(env_dir)
        except Exception as exc:  # noqa: BLE001 — best-effort inventory probe after restore
            back["restored_inventory_error"] = f"{type(exc).__name__}: {exc}"
    return back


def _sync_external_launcher(env_dir: Path, live_brain: Path) -> None:
    if os.path.lexists(live_brain) and not rollback._is_link(live_brain) and not rollback._inside_lexical(live_brain, env_dir):
        inner_brain = _venv_bin(env_dir, "brain")
        if rollback._is_link(inner_brain) or not inner_brain.is_file():
            raise OSError(f"replacement launcher missing or symlinked: {inner_brain}")
        replace_file(inner_brain, live_brain)


def _prepare_switch(
    staged_root: Path, staged_venv: Path, env_dir: Path, brainiac_home: Path, live_brain: Path,
    *, from_version: str, to_version: str, baseline_read: dict[str, Any], vault: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        if not _probe_atomic_dir_exchange(staged_root):
            shutil.rmtree(staged_root, ignore_errors=True)
            return None, _atomic_swap_refusal()
        _relocate_venv_launchers(staged_venv, staged_venv, env_dir)
    except OSError as exc:
        shutil.rmtree(staged_root, ignore_errors=True)
        return None, {"ok": False, "error_code": "stage_install_failed", "detail": f"nothing installed: pre-switch preparation failed ({exc})", "rollback": {"kept": False, "used": False, "live_untouched": True}}
    try:
        return rollback.take_snapshot(env_dir, brainiac_home, from_version=from_version, baseline=baseline_read, brain_bin=live_brain, vault=vault, to_version=to_version), None
    except OSError as exc:
        shutil.rmtree(staged_root, ignore_errors=True)
        if not rollback.journal_present(brainiac_home):
            rollback.discard(brainiac_home)
        return None, {"ok": False, "error_code": "rollback_unavailable", "detail": f"nothing installed: could not keep rollback snapshot ({type(exc).__name__}: {exc})", "rollback": {"kept": False, "used": False, "live_untouched": True}}


def switch_staged_venv(
    staged_root: Path, staged_venv: Path, env_dir: Path, brainiac_home: Path, brain_bin: Path | None, run: Runner,
    *, from_version: str, to_version: str, selected: dict[str, Any], vault: str | None,
    baseline_read: dict[str, Any], guide_skill: str = "kb-curator", channel: str,
    force_rollback: bool = False, post_switch_verify: Callable[[Path, Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Probe atomic exchange, snapshot, swap atomically, sync/verify the live launcher, or roll back."""
    live_brain = brain_bin or _venv_bin(env_dir, "brain")
    kept, prep_err = _prepare_switch(
        staged_root, staged_venv, env_dir, brainiac_home, live_brain,
        from_version=from_version, to_version=to_version, baseline_read=baseline_read, vault=vault,
    )
    if prep_err is not None:
        return prep_err
    assert kept is not None
    swapped, swap_mode = False, "none"
    try:
        swap_mode = _swap_env_dirs(staged_venv, env_dir)
        swapped = True
        _sync_external_launcher(env_dir, live_brain)
        live_check = verify_staged_venv(
            env_dir, selected=selected, target_version=to_version, run=run, vault=vault,
            baseline_read=baseline_read, guide_skill=guide_skill, extra_verify=post_switch_verify, brain_bin=live_brain,
        )
    except Exception as exc:  # noqa: BLE001 — roll back after swap; leave untouched env alone before swap
        if not swapped:
            rollback.discard(brainiac_home)
            return _atomic_swap_refusal() if isinstance(exc, _AtomicSwapUnavailable) else {"ok": False, "error_code": "stage_install_failed", "swap_mode": "none", "detail": f"nothing installed: env switch failed: {exc}", "rollback": {"kept": False, "used": False, "live_untouched": True}}
        reason = f"post-switch verification failed: {type(exc).__name__}: {exc}"
        back = _rollback_after_switch(
            brainiac_home, env_dir, live_brain, run, vault=vault,
            baseline_read=baseline_read, guide_skill=guide_skill, reason=reason, forced=False,
        )
        code = "incompatible_upgrade" if back.get("restored") else "rollback_failed"
        return {"ok": False, "error_code": code, "swap_mode": swap_mode, "detail": _rollback_detail(from_version, reason, back), "rollback": back}
    finally:
        shutil.rmtree(staged_root, ignore_errors=True)

    if force_rollback or not live_check["ok"]:
        reason = "forced rollback verification" if force_rollback else str(live_check.get("reason") or "post-switch check failed")
        back = _rollback_after_switch(
            brainiac_home, env_dir, live_brain, run, vault=vault,
            baseline_read=baseline_read, guide_skill=guide_skill, reason=reason, forced=force_rollback,
        )
        fail_code = "forced_rollback" if force_rollback else str(live_check.get("code") or "incompatible_upgrade")
        return {
            "ok": False, "error_code": fail_code if back.get("restored") else "rollback_failed",
            "swap_mode": swap_mode, "detail": _rollback_detail(from_version, reason, back),
            "rollback": back, "post_switch_check": live_check,
        }
    if not kept.get("full_update"):
        if live_check["query"].get("version") != kept.get("from_version"):
            needs_refresh, target_vaults = rollback.schedule_refresh_targets(brainiac_home, kept)
            if needs_refresh:
                if os.environ.get("BRAIN_AUTO_UPDATE") == "1":
                    rollback.record_pending_schedule_refresh(
                        brainiac_home, kept, to_version=live_check["query"].get("version") or "",
                        vaults=target_vaults, channel=channel,
                    )
                    return {
                        "ok": True, "swap_mode": swap_mode,
                        "detail": f"switched to verified replacement venv ({to_version})",
                        "rollback": {"kept": True, "used": False, "retained": True, "check": live_check["query"]},
                        "post_switch_check": live_check,
                    }
                rollback.mark_job_refresh(brainiac_home, live_check["query"].get("version") or "")
        rollback.discard(brainiac_home)
    return {
        "ok": True, "swap_mode": swap_mode,
        "detail": f"switched to verified replacement venv ({to_version})",
        "rollback": {"kept": True, "used": False, "check": live_check["query"]},
        "post_switch_check": live_check,
    }


def _fail_result(
    old_version: str, channel: str, *, code: str, detail: str, extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "old_version": old_version,
        "new_version": old_version,
        "channel": channel,
        "error_code": code,
        "detail": f"nothing installed: {detail}",
        "rollback": {"kept": False, "used": False, "live_untouched": True},
    }
    if extra:
        out.update(extra)
    return out


def _resolve_authorized_target(
    pin_version: Optional[str],
    pin_artifact: Optional[dict[str, Any]],
    dependency_release: dict[str, Any],
) -> tuple[str, str | None]:
    """Caller pins are authoritative; release data never supplies an authorized wheel digest."""
    from . import _dep_metadata as dm, dependencies
    caller_ver = str(pin_version or "").strip() or None
    if os.environ.get("BRAIN_AUTO_UPDATE") == "1" and caller_ver is None:
        raise dependencies.DependencyUpdateError("Unattended update requires an out-of-band pin_version", code="invalid_release_kind")
    rel_ver = str(dependency_release.get("version") or "").strip() or None
    if caller_ver and rel_ver and caller_ver != rel_ver:
        raise dependencies.DependencyUpdateError(
            f"Release data version {rel_ver!r} conflicts with authorized pin_version {caller_ver!r}",
            code="invalid_release_kind",
        )
    target_version = caller_ver or rel_ver or ""
    if not target_version:
        raise dependencies.DependencyUpdateError("Missing authorized target version", code="invalid_release_kind")
    caller_sha: str | None = None
    if isinstance(pin_artifact, dict) and pin_artifact.get("sha256") is not None:
        raw_sha = str(pin_artifact.get("sha256") or "").strip()
        if not dm._HEX64_RE.fullmatch(raw_sha):
            raise dependencies.DependencyUpdateError("Malformed authorized pin_artifact sha256", code="bad_wheel_hash")
        caller_sha = raw_sha
    rel_sha = str(dependency_release.get("expected_wheel_sha256") or "").strip() or None
    if caller_sha and rel_sha and not hmac.compare_digest(caller_sha, rel_sha):
        raise dependencies.DependencyUpdateError(
            "Release data wheel digest conflicts with authorized pin_artifact",
            code="bad_wheel_hash",
        )
    return target_version, caller_sha


def _validate_release_payload_keys(dependency_release: dict[str, Any]) -> None:
    """Enforce a deny-by-default allowlist on unsigned release payloads."""
    from . import dependencies
    keys = set(dependency_release)
    if keys & dependencies.TRUST_ANCHOR_KEYS:
        raise dependencies.DependencyUpdateError(
            "trusted_public_key and trust_anchor must be supplied out-of-band, never inside dependency_release",
            code="untrusted_key",
        )
    disallowed = sorted(keys - dependencies.RELEASE_PAYLOAD_KEYS)
    if disallowed:
        raise dependencies.DependencyUpdateError(
            f"Disallowed unsigned control key(s) in dependency_release: {', '.join(disallowed)}",
            code="invalid_release_kind",
        )


def _authenticate_release_payload(
    dependency_release: dict[str, Any],
    *,
    target_version: str,
    caller_wheel_sha: str | None,
    trusted_public_key: str | None,
    use_attested_wheel: bool,
) -> tuple[Path, dict[str, Any]]:
    """Authenticate release artifacts using strictly out-of-band trust anchors."""
    from . import _dep_metadata as dm, dependencies
    _validate_release_payload_keys(dependency_release)
    raw_wheel = dependency_release.get("wheel_path")
    if not raw_wheel:
        raise dependencies.DependencyUpdateError("dependency_release requires wheel_path", code="invalid_release_kind")
    wheel_path = Path(raw_wheel)
    if use_attested_wheel:
        if not caller_wheel_sha or not dm._HEX64_RE.fullmatch(caller_wheel_sha):
            raise dependencies.DependencyUpdateError(
                "Attested wheel authentication requires an out-of-band pin_artifact sha256",
                code="bad_wheel_hash",
            )
        verified = dependencies.verify_attested_wheel_release(
            wheel_path, version=target_version, expected_wheel_sha256=caller_wheel_sha,
        )
        return wheel_path, verified
    pub = str(trusted_public_key or "").strip()
    if not dm._HEX64_RE.fullmatch(pub):
        raise dependencies.DependencyUpdateError(
            "Missing or malformed out-of-band trusted_public_key",
            code="untrusted_key",
        )
    if "manifest_record" not in dependency_release or "release_binding" not in dependency_release:
        raise dependencies.DependencyUpdateError(
            "dependency_release requires wheel_path, manifest_record, and release_binding",
            code="invalid_release_kind",
        )
    verified = dependencies.verify_authenticated_release(
        wheel_path,
        dependency_release["manifest_record"],
        dependency_release["release_binding"],
        version=target_version,
        trusted_public_key=pub,
        expected_wheel_sha256=caller_wheel_sha,
    )
    return wheel_path, verified


def _resolve_verified_env_runtime(env_dir: Path, run: Runner, opts: Any) -> dict[str, Any]:
    from . import dependencies
    req_py, req_pid = opts.python_version, opts.platform_id
    if req_py is not None and req_py not in dependencies.SUPPORTED_PYTHONS:
        raise dependencies.DependencyUpdateError(f"Unsupported or untested Python interpreter: {req_py}", code="unsupported_python")
    if req_pid is not None and req_pid not in dependencies.PLATFORM_BY_ID:
        raise dependencies.DependencyUpdateError(f"Unsupported or untested platform: {req_pid}", code="unsupported_platform")
    runtime = dependencies.detect_runtime_target(rollback._env_python(env_dir), run)
    if (req_py is not None and req_py != runtime["python"]) or (req_pid is not None and req_pid != runtime["platform"]):
        raise dependencies.DependencyUpdateError(
            f"Requested runtime py{req_py or runtime['python']}/{req_pid or runtime['platform']} "
            f"does not match environment py{runtime['python']}/{runtime['platform']}",
            code="runtime_mismatch",
        )
    return runtime


def _preflight_dependency_update(
    *, env_dir: Optional[Path], brainiac_home: Path, channel: str, old_version: str, dependency_release: Any,
) -> Optional[dict[str, Any]]:
    from . import dependencies
    if channel == CHANNEL_PIP_USER:
        return dependencies.pip_user_refusal(old_version, channel)
    if env_dir is None:
        return _fail_result(old_version, channel, code="rollback_unavailable", detail=f"no isolated rollback-capable environment on {channel}")
    if rollback.journal_present(brainiac_home):
        return _fail_result(old_version, channel, code="rollback_unavailable", detail="an unfinished rollback journal is present; resolve it before staging")
    if rollback._is_link(env_dir) or not (env_dir / "pyvenv.cfg").is_file():
        return _fail_result(old_version, channel, code="rollback_unavailable", detail=f"no isolated rollback-capable environment at {env_dir}")
    if not isinstance(dependency_release, dict):
        return _fail_result(old_version, channel, code="invalid_release_kind", detail="dependency_release must be a dict")
    try:
        _validate_release_payload_keys(dependency_release)
    except dependencies.DependencyUpdateError as exc:
        return _fail_result(old_version, channel, code=exc.code, detail=str(exc))
    return None


def _evaluate_already_current(
    *,
    env_dir: Path, live_brain: Path, old_version: str, channel: str, target_version: str,
    plan: dict[str, Any], runtime: dict[str, Any], extras: tuple[str, ...], verified: dict[str, Any],
    selected: dict[str, Any], old_dists: dict[str, Any], old_inventory: dict[str, str],
    baseline_read: dict[str, Any], baseline_guide: dict[str, Any], opts: Any,
) -> dict[str, Any]:
    """Return ok=True only when matching versions also pass live version, query, guide, and closure checks."""
    from . import dependencies
    dep_meta = {
        "action": plan["action"], "runtime": runtime, "extras": list(extras),
        "release_kind": verified["release_kind"], "dependency_revision": verified.get("dependency_revision"),
        "inventory_before": old_inventory, "inventory_after": old_inventory,
        "baseline_query": baseline_read, "baseline_guide": baseline_guide,
    }
    fail_code, fail_reason = None, None
    seen_ver = (str(baseline_read.get("version") or "").split() or [""])[-1]
    if not baseline_read.get("ok") or seen_ver != target_version:
        fail_code, fail_reason = "baseline_verify_failed", str(baseline_read.get("reason") or f"live engine version {seen_ver!r} != {target_version!r}")
    elif not baseline_guide.get("ok"):
        fail_code, fail_reason = "baseline_verify_failed", str(baseline_guide.get("reason") or "live guide read failed")
    else:
        try:
            dependencies.verify_real_dependency_closure(
                old_dists, python_version=runtime["python"], platform_id=runtime["platform"],
                extras=extras, expected_packages=selected["packages"], strict_no_extras=True,
            )
            if opts.extra_verify is not None:
                extra_res = opts.extra_verify(env_dir, live_brain)
                if not isinstance(extra_res, dict) or not extra_res.get("ok"):
                    fail_code, fail_reason = "baseline_verify_failed", str(extra_res.get("reason") or "live compatibility check failed") if isinstance(extra_res, dict) else "live compatibility check returned invalid result"
        except dependencies.DependencyUpdateError as exc:
            fail_code, fail_reason = exc.code, str(exc)
        except Exception as exc:  # noqa: BLE001 — fail closed on verification callback crash
            fail_code, fail_reason = "baseline_verify_failed", f"{type(exc).__name__}: {exc}"
    if fail_code is not None:
        return _fail_result(old_version, channel, code=fail_code, detail=f"installed versions match but live verification failed: {fail_reason}", extra={"dependency_update": dep_meta})
    return {
        "ok": True, "old_version": old_version, "new_version": old_version, "channel": channel,
        "detail": "installed engine and supporting packages already match verified release",
        "rollback": {"kept": False, "used": False, "reason": "already current"},
        "dependency_update": dep_meta,
    }


def _run_pre_switch_verify(
    staging_root: Path, staged_venv: Path, *, selected: dict[str, Any], target_version: str,
    run: Runner, vault: str | None, baseline_read: dict[str, Any], opts: Any,
) -> dict[str, Any]:
    from . import dependencies
    try:
        res = verify_staged_venv(
            staged_venv, selected=selected, target_version=target_version, run=run,
            vault=vault, baseline_read=baseline_read, guide_skill=opts.guide_skill, extra_verify=opts.extra_verify,
        )
    except Exception as exc:  # noqa: BLE001 — fail closed and clean up staging dir on verifier crash
        code = exc.code if isinstance(exc, dependencies.DependencyUpdateError) else "incompatible_upgrade"
        res = {"ok": False, "code": code, "reason": f"{type(exc).__name__}: {exc}"}
    except BaseException:
        shutil.rmtree(staging_root, ignore_errors=True)
        raise
    if not res.get("ok"):
        shutil.rmtree(staging_root, ignore_errors=True)
    return res


def apply_dependency_update(
    *, env_dir: Optional[Path], brainiac_home: Path, brain_bin: Optional[Path], run: Runner,
    channel: str, old_version: str, vault: Optional[str], python_executable: str,
    pin_version: Optional[str], pin_artifact: Optional[dict[str, Any]], dependency_release: dict[str, Any],
    trusted_public_key: Optional[str] = None, use_attested_wheel: bool = False, stage_options: Optional[Any] = None,
) -> dict[str, Any]:
    """Verify, stage, test, and switch a replacement venv with guaranteed rollback."""
    from . import dependencies
    refusal = _preflight_dependency_update(
        env_dir=env_dir, brainiac_home=brainiac_home, channel=channel,
        old_version=old_version, dependency_release=dependency_release,
    )
    if refusal is not None:
        return refusal
    assert env_dir is not None
    try:
        opts = dependencies.validate_stage_options(stage_options)
        target_version, caller_wheel_sha = _resolve_authorized_target(pin_version, pin_artifact, dependency_release)
        wheel_path, verified = _authenticate_release_payload(
            dependency_release, target_version=target_version, caller_wheel_sha=caller_wheel_sha,
            trusted_public_key=trusted_public_key, use_attested_wheel=use_attested_wheel,
        )
        runtime = _resolve_verified_env_runtime(env_dir, run, opts)
        old_dists = dependencies.inspect_env_distributions(env_dir)
        old_inventory = {name: str(info["version"]) for name, info in sorted(old_dists.items())}
        installed_state = dependencies.read_installed_release_state(env_dir)
        installed_engine = old_inventory.get(dependencies.canonical_name(dependencies.PRIMARY_PACKAGE_NAME))
        state_matches = installed_state["version"] is not None and installed_state["version"] == installed_engine
        extras = dependencies.detect_installed_extras(
            env_dir, verified["manifest"], python_version=runtime["python"],
            platform_id=runtime["platform"], explicit_extras=opts.extras,
        )
        selected = dependencies.select_target_packages(
            verified, python_version=runtime["python"], platform_id=runtime["platform"], extras=extras,
        )
        plan = dependencies.plan_dependency_update(
            old_inventory, selected, target_version=target_version,
            release_kind=verified["release_kind"], dependency_revision=verified.get("dependency_revision"),
            installed_release_kind=installed_state["release_kind"] if state_matches else None,
            installed_dependency_revision=installed_state["dependency_revision"] if state_matches else None,
        )
    except dependencies.DependencyUpdateError as exc:
        return _fail_result(old_version, channel, code=exc.code, detail=str(exc))

    live_brain = brain_bin or _venv_bin(env_dir, "brain")
    baseline_read = rollback.known_read(live_brain, run, vault=vault)
    baseline_guide = dependencies.check_guide_read(live_brain, run, skill=opts.guide_skill)
    if not plan["needs_change"] and not opts.force_reinstall:
        return _evaluate_already_current(
            env_dir=env_dir, live_brain=live_brain, old_version=old_version, channel=channel,
            target_version=target_version, plan=plan, runtime=runtime, extras=extras,
            verified=verified, selected=selected, old_dists=old_dists, old_inventory=old_inventory,
            baseline_read=baseline_read, baseline_guide=baseline_guide, opts=opts,
        )
    base_py = Path(opts.base_python) if opts.base_python is not None else resolve_base_python(
        env_dir, python_executable, python_version=runtime["python"],
    )
    wh_dir = Path(opts.wheelhouse_dir) if opts.wheelhouse_dir is not None else None
    eff_index = opts.index_url or ("https://pypi.org/simple" if (use_attested_wheel and wh_dir is None and not opts.offline) else None)
    try:
        staged = stage_replacement_venv(
            env_dir, verified_release=verified, selected=selected, wheel_path=wheel_path,
            target_version=target_version, run=run, base_python=base_py, channel=channel,
            wheelhouse_dir=wh_dir, index_url=eff_index, offline=opts.offline, prefer_uv=opts.prefer_uv,
        )
    except dependencies.DependencyUpdateError as exc:
        return _fail_result(
            old_version, channel, code=exc.code, detail=str(exc),
            extra={"dependency_update": {"action": plan["action"], "runtime": runtime, "extras": list(extras), "inventory_before": old_inventory}},
        )

    pre_check = _run_pre_switch_verify(
        staged["staging_root"], staged["staged_venv"], selected=selected,
        target_version=target_version, run=run, vault=vault, baseline_read=baseline_read, opts=opts,
    )
    if not pre_check.get("ok"):
        return _fail_result(
            old_version, channel, code=str(pre_check.get("code") or "incompatible_upgrade"),
            detail=f"replacement venv failed pre-switch verification: {pre_check.get('reason')}",
            extra={"dependency_update": {
                "action": plan["action"], "runtime": runtime, "extras": list(extras),
                "inventory_before": old_inventory, "pre_switch_check": pre_check,
            }},
        )

    switched = switch_staged_venv(
        staged["staging_root"], staged["staged_venv"], env_dir, brainiac_home, live_brain, run,
        from_version=old_version, to_version=target_version, selected=selected, vault=vault,
        baseline_read=baseline_read, guide_skill=opts.guide_skill, channel=channel,
        force_rollback=opts.force_rollback, post_switch_verify=opts.post_switch_verify,
    )
    try:
        after_inventory = dependencies.inspect_env_inventory(env_dir)
    except dependencies.DependencyUpdateError:
        after_inventory = {}
    after_engine = after_inventory.get(dependencies.canonical_name(dependencies.PRIMARY_PACKAGE_NAME))
    new_ver = f"brain {after_engine}" if after_engine else (old_version if switched["rollback"].get("restored") else "unknown")
    result = {
        "ok": switched["ok"], "old_version": old_version, "new_version": new_ver,
        "channel": channel, "detail": switched["detail"], "rollback": switched["rollback"],
        "dependency_update": {
            "action": plan["action"], "runtime": runtime, "extras": list(extras),
            "targets": selected["targets"], "release_kind": verified["release_kind"],
            "dependency_revision": verified.get("dependency_revision"),
            "wheel_sha256": verified["wheel_sha256"], "manifest_sha256": verified["manifest_sha256"],
            "swap_mode": switched.get("swap_mode"),
            "inventory_before": old_inventory, "inventory_after": after_inventory,
            "baseline_query": baseline_read, "baseline_guide": baseline_guide,
            "pre_switch_check": pre_check, "post_switch_check": switched.get("post_switch_check"),
        },
    }
    if not switched["ok"]:
        for key in ("error_code", "refusal_code", "action_required"):
            if switched.get(key):
                result[key] = switched[key]
    if switched["ok"] and os.environ.get("BRAIN_AUTO_UPDATE") == "1":
        result["installed_python"] = str(rollback._env_python(env_dir))
    return result


def refresh_engine_venv(
    engine_src: Optional[Path], brainiac_home: Path, run: Runner = _default_runner,
    *, pin_version: Optional[str] = None, pin_artifact: Optional[dict] = None,
    dependency_release: Optional[dict] = None, trusted_public_key: Optional[str] = None,
    stage_options: Optional[Any] = None,
) -> dict:
    """Channel-aware refresh: routes verified dependency releases through replacement venv staging."""
    return refresh_engine_channel(
        engine_src, brainiac_home, run,
        detect_channel=detect_install_channel, venv_bin=_venv_bin,
        which_brain=shutil.which("brain"), python_executable=sys.executable,
        pin_version=pin_version, pin_artifact=pin_artifact,
        dependency_release=dependency_release, trusted_public_key=trusted_public_key,
        stage_options=stage_options, stage_dependency_update=apply_dependency_update,
    )
