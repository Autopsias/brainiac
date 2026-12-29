"""Update rollout operations."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional
from ..cowork.snapshot_guard import snapshot_lands_on_the_mount
from ..doctor.vmstaging import put_file_nofollow
from ..doctor import (
    CHANNEL_EDITABLE,
    CHANNEL_PIP_USER,
    CHANNEL_PIPX,
    CHANNEL_PYPI_UV,
    CHANNEL_VENV_WHEEL,
)
from ._python_module import absolute_program, run_python_module
from .pycache_cleanup import prune_orphan_cos_pycache
from . import rollback
from .. import config


#: A workspace re-stage runs a REAL vault sync, and the shared runner's
#: default (120s, sized for `claude plugin` calls) is not that bound: measured
#: 2026-08-25 on the reference vault, `sync --publish` over 2955 notes takes
#: 3m41s. Under the short bound EVERY `brain update` on that machine died with
#: an unhandled TimeoutExpired at the first vault, so the second stayed at the
#: old version — silently, because the crash pre-empted the report.
WORKSPACE_SYNC_TIMEOUT_S = 1800

#: The engine reinstall is a real pip/uv/pipx install, and it too borrowed the
#: shared 120s default. Measured 2026-10-17 on the v0.20.44 release: the venv
#: install of the checkout (new mcp dependency set) took 6m39s, so `brain
#: update` returned {"error": "TimeoutExpired"} before it re-staged anything.
ENGINE_INSTALL_TIMEOUT_S = 1800

Runner = Callable[..., subprocess.CompletedProcess[str]]
ChannelDetector = Callable[[Optional[Path]], str]
VenvBinResolver = Callable[[Path, str], Path]


def _read_installed_version(
    bin_path: Optional[Path],
    run: Runner,
) -> str:
    """Read an installed console version without allowing probe errors to gate."""
    if not bin_path or not bin_path.exists():
        return "unknown"
    try:
        output = run([str(bin_path), "--version"])
    except Exception:  # fail-open: version probe; 'unknown' is returned  # noqa: BLE001 — returns 'unknown' so a probe error never gates
        return "unknown"
    return (output.stdout or output.stderr or "unknown").strip() or "unknown"


def _pinned(pin: Optional[str], artifact: Optional[dict] = None) -> str:
    """``==pin``, or (F36/F37) the exact attested file: URL plus ``#sha256=``,
    which pip and uv both verify, so no later file added to the release can win."""
    if artifact:
        return f"brainiac-cli[mcp] @ {artifact['url']}#sha256={artifact['sha256']}"
    return f"brainiac-cli[mcp]=={pin}"


def upgrade_uv_tool(run: Runner, pin: Optional[str] = None,
                    pin_artifact: Optional[dict] = None) -> subprocess.CompletedProcess[str]:
    """Upgrade via uv; to exactly ``pin`` (the version A-03 verified) when given."""
    cmd = ["uv", "tool", "install", _pinned(pin, pin_artifact)] if pin else ["uv", "tool", "upgrade", "brainiac-cli"]
    return run(cmd, timeout=ENGINE_INSTALL_TIMEOUT_S)


def upgrade_pipx(run: Runner, pin: Optional[str] = None,
                 pin_artifact: Optional[dict] = None) -> subprocess.CompletedProcess[str]:
    """Upgrade via pipx; `upgrade` cannot pin and `install --force` failed in a probe."""
    cmd = (["pipx", "runpip", "brainiac-cli", "install", _pinned(pin, pin_artifact)] if pin
           else ["pipx", "upgrade", "brainiac-cli"])
    return run(cmd, timeout=ENGINE_INSTALL_TIMEOUT_S)


def upgrade_pip_user(
    run: Runner,
    python_executable: str,
    pin: Optional[str] = None,
    pin_artifact: Optional[dict] = None,
) -> subprocess.CompletedProcess[str]:
    """Upgrade the user-site distribution, to exactly ``pin`` when given."""
    spec = _pinned(pin, pin_artifact) if pin else "brainiac-cli[mcp]"
    return run_python_module(run, [absolute_program(python_executable), "-m", "pip", "install", "--user", "--upgrade", spec],
                              timeout=ENGINE_INSTALL_TIMEOUT_S)


def upgrade_venv_wheel(
    run: Runner,
    pip_path: Path,
    target: str,
) -> subprocess.CompletedProcess[str]:
    """Upgrade a non-editable wheel inside the legacy venv."""
    return run([str(pip_path), "install", "--upgrade", target], timeout=ENGINE_INSTALL_TIMEOUT_S)


def resolve_base_python(env_dir: Path, fallback: str, *, python_version: str | None = None) -> Path:
    """Resolve the base interpreter from ``pyvenv.cfg``, preferring the matching minor version."""
    cfg = env_dir / "pyvenv.cfg"
    if cfg.is_file() and not cfg.is_symlink():
        parsed: dict[str, str] = {}
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                parsed[k.strip().lower()] = v.strip()
        exe = parsed.get("executable")
        if exe and Path(exe).is_file():
            return Path(exe)
        home = parsed.get("home")
        if home:
            minor = python_version
            if not minor:
                raw_ver = parsed.get("version_info") or parsed.get("version") or ""
                parts = raw_ver.split(".")
                if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                    minor = f"{parts[0]}.{parts[1]}"
            if os.name == "nt":
                names: tuple[str, ...] = ("python.exe", "python")
            elif minor:
                names = (f"python{minor}", "python3", "python")
            else:
                names = ("python3", "python")
            for cand_name in names:
                cand = Path(home) / cand_name
                if cand.is_file():
                    return cand
    return Path(fallback)


def probe_isolated_pip(candidate: Path, target_python: Path, run: Runner) -> Optional[list[str]]:
    """Return ``[candidate, -m, pip, --isolated, --python, target_python, install]`` when supported.

    ``--python`` and ``--isolated`` are pip global options and MUST precede the ``install`` subcommand.
    """
    prefix = [absolute_program(candidate), "-m", "pip", "--isolated", "--python", absolute_program(target_python)]
    try:
        probe = run_python_module(run, [*prefix, "--version"], timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if probe.returncode == 0 and "pip " in (probe.stdout or "").lower():
        return [*prefix, "install"]
    return None


def _venv_wheel_install_cmd(
    env_dir: Path, python_executable: str, target: str, run: Runner,
) -> Optional[list[str]]:
    """Select an external installer for an unseeded ``venv-wheel`` env lacking ``bin/pip``."""
    env_py = rollback._env_python(env_dir)
    uv_bin = shutil.which("uv")
    if uv_bin:
        return [uv_bin, "pip", "install", "--no-config", "--python", absolute_program(env_py), "--upgrade", target]
    seen: set[str] = set()
    for cand in (resolve_base_python(env_dir, python_executable), Path(python_executable)):
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        pip_cmd = probe_isolated_pip(cand, env_py, run)
        if pip_cmd is not None:
            return [*pip_cmd, "--upgrade", target]
    return None


def upgrade_editable(
    run: Runner,
    pip_path: Path,
    engine_src: Path,
) -> subprocess.CompletedProcess[str]:
    """Upgrade the editable checkout inside the legacy venv."""
    return run([str(pip_path), "install", "--upgrade", "-e", f"{engine_src}[mcp]"], timeout=ENGINE_INSTALL_TIMEOUT_S)


def _refusal(old_version, channel, why):
    return {"ok": False, "old_version": old_version, "new_version": old_version,
            "channel": channel, "detail": f"nothing installed: {why}"}


def _keep_working_copy(env_dir, brainiac_home, brain_bin, run, vault, old_version, channel,
                       to_version=None):
    """CARE-08: keep a copy of the engine before an install, always, when the
    channel has an environment of its own. The read before the install is
    recorded even when it fails: the new engine is then held to a fresh read.
    Returns ``(kept, refusal)``; a refusal means nothing may be installed."""
    if env_dir is None:
        return None, None
    baseline = rollback.known_read(brain_bin, run, vault=vault)
    try:
        return rollback.take_snapshot(env_dir, brainiac_home, from_version=old_version,
                                      baseline=baseline, brain_bin=brain_bin, vault=vault,
                                      to_version=to_version), None
    except OSError as exc:
        if not rollback.journal_present(brainiac_home):
            rollback.discard(brainiac_home)  # only a copy cut short; never a journalled one
        return None, _refusal(old_version, channel, (
            "could not keep a copy of the working engine to switch back to "
            f"({type(exc).__name__}: {exc})"))


def _tool_that_owns_the_copy(channel, brainiac_home, run, windows=os.name == "nt"):
    """On Windows, uv tool and pipx copy brain.exe into a bin folder without a
    link, so the path alone reads as pip --user. Ask each tool for its own
    environment, as the Windows installer does; pip --user stays the answer
    when neither holds the engine. Both holding one is ambiguous: raises
    EnvUnknown, because updating the one the job does not run proves nothing."""
    if channel != CHANNEL_PIP_USER or not windows:
        return channel
    owners = []
    for tool in (CHANNEL_PYPI_UV, CHANNEL_PIPX):
        try:
            env = rollback.engine_env_dir(tool, brainiac_home, run)
        except rollback.EnvUnknown:
            continue
        if env is not None and (env / "Scripts" / "brain.exe").is_file():
            owners.append(tool)
    if len(owners) > 1:
        raise rollback.EnvUnknown(
            f"the engine is installed by both {' and '.join(owners)}; remove one of them")
    return owners[0] if owners else channel


def _install_on_channel(channel, run, *, engine_src, has_checkout, legacy_venv_dir, legacy_bin,
                        brain_bin, venv_bin, python_executable, pin_version, pin_artifact):
    """Run one channel's upgrade. Returns ``(install_out, brain_bin)``;
    ``install_out`` is None when the editable channel has no checkout."""
    try:
        if channel == CHANNEL_PYPI_UV:
            return upgrade_uv_tool(run, pin_version, pin_artifact), brain_bin
        if channel == CHANNEL_PIPX:
            return upgrade_pipx(run, pin_version, pin_artifact), brain_bin
        if channel == CHANNEL_PIP_USER:
            return upgrade_pip_user(run, python_executable, pin_version, pin_artifact), brain_bin
        pip_path = venv_bin(legacy_venv_dir, "pip")
        if channel == CHANNEL_VENV_WHEEL:
            target = (f"{os.path.abspath(engine_src)}[mcp]" if has_checkout
                      else _pinned(pin_version, pin_artifact) if pin_version else "brainiac-cli[mcp]")
            if not pip_path.exists():
                ext_cmd = _venv_wheel_install_cmd(legacy_venv_dir, python_executable, target, run)
                if ext_cmd is not None:
                    return run_python_module(run, ext_cmd, timeout=ENGINE_INSTALL_TIMEOUT_S), legacy_bin
            return upgrade_venv_wheel(run, pip_path, target), legacy_bin
        if not has_checkout:
            return None, brain_bin
        if not pip_path.exists():
            run_python_module(run, ["python3", "-m", "venv", os.path.abspath(legacy_venv_dir)])
        return upgrade_editable(run, pip_path, engine_src), legacy_bin
    except (OSError, subprocess.SubprocessError) as exc:  # a timeout too: switch back later
        return subprocess.CompletedProcess([], 1, "", f"{type(exc).__name__}: {exc}"), brain_bin


def _version_matches(seen: str, pin: Optional[str]) -> bool:
    return pin is None or (seen.split() or [""])[-1] == pin


def _check_or_switch_back(kept, ok, brain_bin, run, vault, brainiac_home, old_version, detail,
                          pin_version=None, *, channel: str = CHANNEL_VENV_WHEEL):
    """Verify the new engine with the kept read and the pinned version; the
    copy is dropped only on that proof. Runs verification even when no copy
    was kept (Claude F1: pip --user / editable channels are never unchecked)."""
    baseline = kept["baseline"] if kept is not None else None
    check = (rollback.known_read(brain_bin, run, vault=vault, baseline=baseline)
             if ok else {"ok": False, "reason": "the install failed"})
    if check["ok"] and not _version_matches(check.get("version", ""), pin_version):
        check = {**check, "ok": False, "reason": (
            f"the engine on disk is {check.get('version')!r}, not the release {pin_version}")}
    if kept is None:
        if check["ok"]:
            return ok, detail, {
                "kept": False,
                "used": False,
                "reason": "no environment of its own on this channel",
                "check": check,
            }
        reason = f"post-install check failed ({check.get('reason')}); no kept copy to switch back to. {detail}".strip()
        return False, reason, {
            "kept": False,
            "used": False,
            "reason": "no environment of its own on this channel",
            "check": check,
        }
    if check["ok"]:
        if kept.get("full_update"):
            return ok, detail, {"kept": True, "used": False, "check": check}
        if check.get("version") != kept.get("from_version"):
            needs_refresh, target_vaults = rollback.schedule_refresh_targets(brainiac_home, kept)
            if needs_refresh:
                ver_str = str(check.get("version") or "")
                if os.environ.get("BRAIN_AUTO_UPDATE") == "1":
                    rollback.record_pending_schedule_refresh(
                        brainiac_home, kept, to_version=ver_str,
                        vaults=target_vaults, channel=channel)
                    return ok, detail, {"kept": True, "used": False, "retained": True, "check": check}
                rollback.mark_job_refresh(brainiac_home, ver_str)
        rollback.discard(brainiac_home)
        return ok, detail, {"kept": True, "used": False, "check": check}
    back = {"kept": True, "used": True, "check": check}
    try:
        back.update(rollback.restore(brainiac_home))
    except OSError as exc:
        back.update(restored=False, reason=f"{type(exc).__name__}: {exc}")
    if back.get("restored"):
        detail = f"switched back to {old_version}: {check.get('reason')}. {detail}".strip()
    else:
        detail = (f"the switch back to {old_version} FAILED ({back.get('reason')}); the kept "
                  f"copy stays for the next run. Cause: {check.get('reason')}. {detail}").strip()
    return False, detail, back


def _unattended_env_refusal(
    unattended: bool, env_dir: Optional[Path], old_version: str, channel: str,
) -> Optional[dict]:
    if unattended and env_dir is None:
        if channel == CHANNEL_PIP_USER:
            from . import dependencies
            return dependencies.pip_user_refusal(old_version, channel)
        return _refusal(
            old_version, channel,
            f"unattended update refused on {channel}: no isolated environment to switch back to",
        )
    return None


def _install_detail(install_out):
    detail = (install_out.stdout or install_out.stderr or "").strip()
    if install_out.returncode and install_out.stdout and install_out.stderr:
        # pip prints the cause on stderr after a long stdout; keep it in view.
        return f"{install_out.stderr.strip()[-600:]} | {detail}"
    return detail


def _stage_refusal(old_version: str, channel: str, code: str, why: str) -> dict:
    return {
        **_refusal(old_version, channel, why),
        "error_code": code,
        "rollback": {"kept": False, "used": False, "live_untouched": True},
    }


def _run_dependency_release(
    *,
    dependency_release: dict,
    stage_dependency_update: Optional[Callable[..., dict]],
    env_dir: Optional[Path],
    brainiac_home: Path,
    brain_bin: Optional[Path],
    run: Runner,
    channel: str,
    old_version: str,
    vault: Optional[str],
    python_executable: str,
    pin_version: Optional[str],
    pin_artifact: Optional[dict],
    trusted_public_key: Optional[str],
    use_attested_wheel: bool,
    stage_options: Optional[Any],
    unattended: bool,
    recovered: Optional[dict],
) -> dict:
    if channel == CHANNEL_PIP_USER:
        from . import dependencies
        out = dependencies.pip_user_refusal(old_version, channel)
        if recovered:
            out["recovered"] = recovered
        return out
    if env_dir is None:
        out = {
            **_refusal(old_version, channel, f"no isolated rollback-capable environment on {channel}"),
            "error_code": "rollback_unavailable",
        }
        if recovered:
            out["recovered"] = recovered
        return out
    if stage_dependency_update is None:
        out = _stage_refusal(old_version, channel, "stage_install_failed", "no replacement venv staging handler configured")
        if recovered:
            out["recovered"] = recovered
        return out
    staged = stage_dependency_update(
        env_dir=env_dir,
        brainiac_home=brainiac_home,
        brain_bin=brain_bin,
        run=run,
        channel=channel,
        old_version=old_version,
        vault=vault,
        python_executable=python_executable,
        pin_version=pin_version,
        pin_artifact=pin_artifact,
        dependency_release=dependency_release,
        trusted_public_key=trusted_public_key,
        use_attested_wheel=use_attested_wheel,
        stage_options=stage_options,
    )
    ok = bool(staged.get("ok"))
    pruned = prune_orphan_cos_pycache(brain_bin) if ok else []
    finalized = _finalize_channel_result(
        ok=ok,
        old_version=old_version,
        new_version=str(staged.get("new_version") or old_version),
        detail=str(staged.get("detail") or ""),
        channel=channel,
        back=staged.get("rollback"),
        unattended=unattended,
        env_dir=env_dir,
        recovered=recovered,
        brainiac_home=brainiac_home,
        brain_bin=brain_bin,
        run=run,
        python_executable=python_executable,
        pruned_orphan_cos=pruned,
    )
    for key in ("dependency_update", "error_code", "refusal_code", "action_required", "post_switch_check"):
        if key in staged:
            finalized[key] = staged[key]
    return finalized


def _check_staging_inputs(
    *, channel: str, env_dir: Optional[Path], pin_version: Optional[str], pin_artifact: Optional[dict],
    old_version: str, stage_dependency_update: Optional[Callable[..., dict]],
) -> Optional[dict]:
    from . import dependencies
    if env_dir is None:
        return _stage_refusal(old_version, channel, "rollback_unavailable", f"no isolated rollback-capable environment on {channel}")
    if not pin_version:
        return _stage_refusal(old_version, channel, "invalid_release_kind", "verified dependency staging requires pin_version")
    if pin_artifact is None:
        return _stage_refusal(old_version, channel, "bad_wheel_hash", "verified update requires an attested wheel artifact with a 64-hex sha256 or a signed dependency_release")
    if not dependencies.is_attested_wheel_artifact(pin_artifact):
        return _stage_refusal(old_version, channel, "bad_wheel_hash", "pin_artifact is not a recognized attested wheel (.whl from files.pythonhosted.org or local_path with 64-hex sha256)")
    if stage_dependency_update is None:
        return _stage_refusal(old_version, channel, "stage_install_failed", "no replacement venv staging handler configured")
    return None


def _resolve_release_for_channel(
    dependency_release: Optional[dict],
    *,
    channel: str,
    env_dir: Optional[Path],
    uses_local_checkout: bool,
    unattended: bool,
    pin_version: Optional[str],
    pin_artifact: Optional[dict],
    trusted_public_key: Optional[str],
    stage_options: Optional[Any],
    brainiac_home: Path,
    old_version: str,
    stage_dependency_update: Optional[Callable[..., dict]],
) -> tuple[Optional[dict], bool, Optional[dict]]:
    """Resolve verified staging release; fail closed whenever verification inputs are requested but invalid/missing."""
    if dependency_release is not None:
        return dependency_release, False, None
    if uses_local_checkout or channel == CHANNEL_EDITABLE:
        return None, False, None
    from . import dependencies
    if channel == CHANNEL_PIP_USER:
        if unattended:
            return None, False, dependencies.pip_user_refusal(old_version, channel)
        return None, False, None
    if not (unattended or pin_artifact is not None or trusted_public_key is not None or stage_options is not None):
        return None, False, None
    failure = _check_staging_inputs(
        channel=channel, env_dir=env_dir, pin_version=pin_version, pin_artifact=pin_artifact,
        old_version=old_version, stage_dependency_update=stage_dependency_update,
    )
    if failure is not None:
        return None, False, failure
    assert pin_version is not None and pin_artifact is not None
    try:
        opts = dependencies.validate_stage_options(stage_options)
        resolved = dependencies.resolve_attested_dependency_release(
            pin_version, pin_artifact, brainiac_home, offline=opts.offline,
        )
    except dependencies.DependencyUpdateError as exc:
        return None, False, _stage_refusal(old_version, channel, exc.code, str(exc))
    return resolved, True, None


def _finalize_channel_result(
    *,
    ok: bool,
    old_version: str,
    new_version: str,
    detail: str,
    channel: str,
    back: Optional[dict],
    unattended: bool,
    env_dir: Optional[Path],
    recovered: Optional[dict],
    brainiac_home: Path,
    brain_bin: Optional[Path],
    run: Runner,
    python_executable: str,
    pruned_orphan_cos: list[str],
) -> dict:
    result = {
        "ok": ok,
        "old_version": old_version,
        "new_version": new_version,
        "detail": detail,
        "channel": channel,
        "rollback": back or {"kept": False, "reason": "no environment of its own on this channel"},
    }
    if ok and unattended and env_dir:
        result["installed_python"] = str(rollback._env_python(env_dir))
    if recovered:
        result["recovered"] = recovered
    if ok and ((not unattended and new_version != old_version) or rollback.job_refresh_pending(brainiac_home)):
        result["job_refresh"] = rollback.refresh_jobs(
            brainiac_home, env_dir, brain_bin, run,
            version=new_version, python_executable=python_executable)
    if pruned_orphan_cos:
        result["pruned_orphan_cos"] = pruned_orphan_cos
    return result


def refresh_engine_channel(
    engine_src: Optional[Path],
    brainiac_home: Path,
    run: Runner,
    *,
    detect_channel: ChannelDetector,
    venv_bin: VenvBinResolver,
    which_brain: Optional[str],
    python_executable: str,
    pin_version: Optional[str] = None,
    pin_artifact: Optional[dict] = None,
    dependency_release: Optional[dict] = None,
    trusted_public_key: Optional[str] = None,
    stage_options: Optional[Any] = None,
    stage_dependency_update: Optional[Callable[..., dict]] = None,
) -> dict:
    """Select one install channel, then run its upgrade command (``pin_version``:
    exact PyPI release; an editable checkout installs local source and ignores it)."""
    legacy_venv_dir = brainiac_home / "venv"
    legacy_bin = venv_bin(legacy_venv_dir, "brain")
    # CARE-08: finish a switch an earlier run left half done BEFORE choosing the
    # engine and channel: a killed install can remove the `brain` file the
    # restore puts back. The journal's engine is tried first.
    journal = rollback.read_journal(brainiac_home) or {}
    if rollback.journal_present(brainiac_home) and config.is_managed():
        # ADR-0005 Ruling 6: on a managed machine the administrator restores.
        return {"ok": False, "old_version": "unknown", "new_version": "unknown",
                "channel": "unknown", "detail": (
                    "nothing installed: an engine update was cut short on this managed "
                    "machine; tell your IT administrator. The kept copy is in "
                    f"{rollback.rollback_dir(brainiac_home)}")}
    recovered = rollback.recover_interrupted(brainiac_home, run)
    candidates = [Path(journal["brain_bin"]) if journal.get("brain_bin") else None,
                  legacy_bin, Path(which_brain) if which_brain else None]
    brain_bin: Optional[Path] = next((p for p in candidates if p and p.exists()), None)
    channel = detect_channel(brain_bin) if brain_bin else CHANNEL_EDITABLE
    old_version = _read_installed_version(brain_bin, run)
    try:
        channel = _tool_that_owns_the_copy(channel, brainiac_home, run)
    except rollback.EnvUnknown as exc:
        return _refusal(old_version, channel, str(exc))
    if recovered and not recovered.get("recovered"):
        out = _refusal(old_version, channel, (
            f"an earlier switch is not finished ({recovered.get('action')}); "
            "the kept copy stays until it is"))
        return {**out, "recovered": recovered}
    unattended = os.environ.get("BRAIN_AUTO_UPDATE") == "1"
    if unattended and (pin_version is None or channel == CHANNEL_EDITABLE):
        # A-03: unattended installs only the attested release, never local source.
        return _refusal(old_version, channel, (
            "an unattended update installs only the attested release; "
            "this engine updates by hand"))
    has_checkout = (not unattended and engine_src is not None
                    and (engine_src / "pyproject.toml").exists())
    # Only editable-checkout and unpinned venv-wheel (with no verification/release inputs) install
    # from a local checkout; uv tool and pipx never read engine_src, so a checkout cannot bypass staging.
    uses_local_checkout = has_checkout and (
        channel == CHANNEL_EDITABLE
        or (
            channel == CHANNEL_VENV_WHEEL
            and pin_version is None
            and pin_artifact is None
            and dependency_release is None
            and trusted_public_key is None
            and stage_options is None
        )
    )
    vault = rollback.probe_vault(brainiac_home)
    try:
        env_dir = rollback.engine_env_dir(channel, brainiac_home, run)
    except rollback.EnvUnknown as exc:
        return _refusal(old_version, channel, f"{exc}; no copy could be kept to switch back to")
    effective_release, use_attested_wheel, resolve_failure = _resolve_release_for_channel(
        dependency_release,
        channel=channel, env_dir=env_dir, uses_local_checkout=uses_local_checkout,
        unattended=unattended, pin_version=pin_version, pin_artifact=pin_artifact,
        trusted_public_key=trusted_public_key, stage_options=stage_options,
        brainiac_home=brainiac_home, old_version=old_version,
        stage_dependency_update=stage_dependency_update,
    )
    if resolve_failure is not None:
        return {**resolve_failure, "recovered": recovered} if recovered else resolve_failure
    if effective_release is not None:
        return _run_dependency_release(
            dependency_release=effective_release,
            stage_dependency_update=stage_dependency_update,
            env_dir=env_dir, brainiac_home=brainiac_home, brain_bin=brain_bin,
            run=run, channel=channel, old_version=old_version, vault=vault,
            python_executable=python_executable, pin_version=pin_version,
            pin_artifact=pin_artifact, trusted_public_key=trusted_public_key,
            use_attested_wheel=use_attested_wheel, stage_options=stage_options,
            unattended=unattended, recovered=recovered,
        )
    kept, refusal = _keep_working_copy(env_dir, brainiac_home, brain_bin, run, vault,
                                       old_version, channel,
                                       to_version=None if uses_local_checkout else pin_version)
    refusal = refusal or _unattended_env_refusal(unattended, env_dir, old_version, channel)
    if refusal is not None:
        return refusal

    install_out, brain_bin = _install_on_channel(
        channel, run, engine_src=engine_src, has_checkout=uses_local_checkout,
        legacy_venv_dir=legacy_venv_dir, legacy_bin=legacy_bin, brain_bin=brain_bin,
        venv_bin=venv_bin, python_executable=python_executable,
        pin_version=pin_version, pin_artifact=pin_artifact)
    if install_out is None:
        return {
            "ok": False,
            "old_version": old_version,
            "new_version": old_version,
            "detail": (
                "editable-checkout channel but no engine checkout resolved — "
                "pass --engine-src <clone> or set $BRAINIAC_ENGINE_SRC to a "
                "checkout with pyproject.toml"
            ),
            "channel": channel,
        }

    ok = install_out.returncode == 0
    detail = _install_detail(install_out)
    pruned_orphan_cos = prune_orphan_cos_pycache(brain_bin) if ok else []
    ok, detail, back = _check_or_switch_back(
        kept, ok, brain_bin, run, vault, brainiac_home, old_version, detail,
        pin_version=None if uses_local_checkout else pin_version, channel=channel)
    # Always the engine ON DISK: a failed install may have changed it anyway.
    new_version = _read_installed_version(brain_bin, run)
    return _finalize_channel_result(
        ok=ok, old_version=old_version, new_version=new_version, detail=detail,
        channel=channel, back=back, unattended=unattended, env_dir=env_dir,
        recovered=recovered, brainiac_home=brainiac_home, brain_bin=brain_bin,
        run=run, python_executable=python_executable, pruned_orphan_cos=pruned_orphan_cos,
    )


def _stage_agents_with_reference(engine_src: Path, brain_dir: Path) -> None:
    """Stage AGENTS.md and the page its pointer names, reference first.

    A failed reference copy must leave the prior AGENTS.md in place.
    """
    agents_src = engine_src / "AGENTS.md"
    if not agents_src.exists():
        return
    knobs_src = engine_src / "docs" / "retrieval-knobs.md"
    if knobs_src.exists():
        (brain_dir / "docs").mkdir(parents=True, exist_ok=True)
        put_file_nofollow(knobs_src, brain_dir / "docs" / "retrieval-knobs.md")
    put_file_nofollow(agents_src, brain_dir / "AGENTS.md")


def stage_engine_and_skills(
    engine_src: Path,
    vault_path: str,
    *,
    workspace_path: str | None = None,
    model_source: tuple[Path, str] | None = None,
    # Passed in by the `brain.update` facade: importing `.venv` here is a cycle,
    # and the facade's names are what callers patch.
    packaged_script: Callable[[str, Optional[Path]], Optional[Path]],
    resolve_model_source: Callable[[], tuple[Path, str]],
    stage_model_cache: Callable[[Path, tuple[Path, str]], dict],
    ssot_version: Callable[[Path], Optional[str]],
    read_version_stamp: Callable[[Path], Optional[str]],
) -> dict:
    """Stage one Cowork workspace from the current checkout.

    The second positional argument is the VAULT --- it always was; it was named
    ``workspace_path`` while ``_restage_cowork_workspace`` passed ``vault_path``
    into it, which read as a workspace and behaved as a vault. Renamed, and
    ``workspace_path`` is now a real separate keyword: pass it whenever the two
    can differ, i.e. once the vault has moved off the mount.

    The staging root comes from :func:`brain.cowork_staging.staging_root`, the
    one relocation-aware resolver, so this entry point and
    ``tools/cowork_workspace_install.sh`` cannot drift apart.
    """
    from ..cowork_staging import (
        assert_relocated_vault_leaves_no_note_bodies,
        staging_root_for_write,
    )

    brain_dir = staging_root_for_write(vault_path, workspace_path)
    # THE REFUSAL, at THIS entry point and not only in the shell script.
    # `/brainiac-update` and provisioning reach this function directly
    # (`update.py:288` -> here), so a guard that lived only in
    # `tools/cowork_workspace_install.sh` would be walked straight past.
    if workspace_path is not None:
        assert_relocated_vault_leaves_no_note_bodies(
            workspace_path, vault_path, caller="stage_engine_and_skills")

    for guarded in (brain_dir, brain_dir / "skills", brain_dir / "routines"):
        if guarded.is_symlink():
            raise OSError(f"refusing to stage through a symlink: {guarded}")
    engine_dir = brain_dir / "engine"
    if engine_dir.exists():
        shutil.rmtree(engine_dir)
    engine_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(engine_src / "src" / "brain", engine_dir / "brain")
    for cache_dir in (engine_dir / "brain").rglob("__pycache__"):
        shutil.rmtree(cache_dir, ignore_errors=True)

    source = model_source or resolve_model_source()
    model_status = stage_model_cache(brain_dir, source)

    skills_src_dir = engine_src / "dist" / "cowork-skills"
    skills_dst_dir = brain_dir / "skills"
    skills_dst_dir.mkdir(parents=True, exist_ok=True)
    zips = sorted(skills_src_dir.glob("*.skill")) if skills_src_dir.is_dir() else []
    for bundle in zips:
        put_file_nofollow(bundle, skills_dst_dir / bundle.name)

    vendor_status: dict[str, str] = {}
    try:
        from .._support import vendor_semantic_deps as vendor_deps

        vendor_deps.write_shim(brain_dir)  # itself link-safe (same rename idiom)
        vendor_status = vendor_deps.stage_vendor(brain_dir)
    except Exception as exc:  # noqa: BLE001 — puts the error in vendor_status and staging continues
        vendor_status = {"error": f"{type(exc).__name__}: {exc}"}

    prompt_src = engine_src / "docs" / "install" / "cowork-session-prompt.md"
    if prompt_src.exists():
        routines_dst = brain_dir / "routines"
        routines_dst.mkdir(parents=True, exist_ok=True)
        put_file_nofollow(prompt_src, routines_dst / "cowork-session-prompt.md")

    _stage_agents_with_reference(engine_src, brain_dir)

    for script_name in ("vm-selftest.sh", "vm-boundary-probe.sh"):
        script_src = packaged_script(script_name, engine_src)
        if script_src is not None:
            destination = brain_dir / script_name
            put_file_nofollow(script_src, destination, 0o755)

    ssot = ssot_version(engine_src)
    staged = read_version_stamp(engine_dir / "brain" / "_version.py")
    return {
        "ssot_version": ssot,
        "staged_version": staged,
        "version_ok": ssot is not None and staged == ssot,
        "skills_shipped": len(zips),
        "skills_src_dir": str(skills_src_dir),
        "vendor_status": vendor_status,
        "model_status": model_status,
    }


def _workspace_sync(
    run: Runner, brain_bin: Path, vault_path: str, snapshot_dir: str = ""
) -> "subprocess.CompletedProcess[str] | None":
    """The workspace's real sync, or ``None`` when it outran its bound.

    ``snapshot_dir`` comes from the REGISTRY, not from the ambient environment.
    This call used to pass ``BRAIN_VAULT`` and nothing else, so
    ``config.snapshot_dir()`` fell back to ``<vault>/.brain/snapshot`` on every
    update while ``tools/cowork_workspace_install.sh`` had honoured whatever
    ``$BRAIN_SNAPSHOT_DIR`` was set in the installing operator's shell. The two
    lanes then published to two different directories, and the VM went on
    reading a snapshot frozen at install day with nothing reporting it. Empty
    means "the engine default", which is what every co-located workspace wants
    and is byte-identical to the old behaviour.
    """
    env = {**os.environ, "BRAIN_VAULT": vault_path}
    if snapshot_dir:
        env["BRAIN_SNAPSHOT_DIR"] = snapshot_dir
    else:
        # An INHERITED $BRAIN_SNAPSHOT_DIR is not this workspace's snapshot dir.
        # `brain update` walks every registered workspace in one process; a
        # value left in the operator's shell would redirect all of them into one
        # directory, and each would overwrite the last.
        env.pop("BRAIN_SNAPSHOT_DIR", None)
    try:
        return run(
            [str(brain_bin), "sync", "--publish"],
            env=env,
            timeout=WORKSPACE_SYNC_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return None


def _sync_timeout_result(workspace_path: str, target: Any) -> dict:
    """One slow vault must never abort the update: the loop still has other
    workspaces to stage, and an unhandled TimeoutExpired left every one after
    it at the OLD version with no report saying so."""
    return {
        "workspace_path": workspace_path,
        "target": target,
        "status": "failed",
        "reason": (
            f"sync --publish exceeded {WORKSPACE_SYNC_TIMEOUT_S}s — re-stage "
            "this workspace with tools/cowork_workspace_install.sh"
        ),
    }


def _failed(workspace_path: str, target: Any, reason: str) -> dict:
    """One shape for every failure row this restage can produce."""
    return {"workspace_path": workspace_path, "target": target,
            "status": "failed", "reason": reason}


def _stage_failure(stage_info: dict) -> str | None:
    """Reason a re-stage landed wrong, or None when it is sound."""
    if not stage_info["version_ok"]:
        return (
            f"staged engine version {stage_info['staged_version']!r} != "
            f"SSOT {stage_info['ssot_version']!r} after re-stage — "
            "engine copy landed a missing/stale _version.py stamp"
        )
    if stage_info["skills_shipped"] == 0:
        return (f"no .skill bundles found in {stage_info['skills_src_dir']} "
                "to refresh — run tools/package_clients.py in the checkout")
    return None


def _restage_cowork_workspace(
    entry: dict[str, Any],
    engine_src: Path,
    brain_bin: Path,
    run: Runner,
    *,
    stage_workspace: Callable[..., dict],
    resolve_model_source: Callable[[], tuple[Path, str]],
    touch_refreshed: Callable[..., Any],
    model_source: tuple[Path, str] | None,
    model_source_error: str | None,
) -> tuple[dict[str, Any], tuple[Path, str] | None, str | None]:
    """Restage one Cowork workspace and return the cached model resolution."""
    vault_path = entry.get("vault_path", "")
    workspace_path = entry.get("workspace_path", "")
    target = entry.get("target")
    try:
        if model_source is None and model_source_error is None:
            try:
                model_source = resolve_model_source()
            except Exception as exc:  # noqa: BLE001 — stores the error, which the next lines raise as RuntimeError to fail this workspace
                model_source_error = f"{type(exc).__name__}: {exc}"
        if model_source_error is not None:
            raise RuntimeError(
                f"selected model could not be resolved: {model_source_error}"
            )
        assert model_source is not None
        stage_info = stage_workspace(
            engine_src,
            vault_path,
            # `or None`: "" would resolve to the CWD --- see `staging_root`.
            workspace_path=workspace_path or None,  # SEPARATE once the vault moves
            model_source=model_source,
        )
    except (OSError, RuntimeError) as exc:
        return (_failed(workspace_path, target,
                        "engine/model/skill re-stage failed: "
                        f"{type(exc).__name__}: {exc}"),
                model_source, model_source_error)
    failure = _stage_failure(stage_info)
    if failure is not None:
        return (_failed(workspace_path, target, failure),
                model_source, model_source_error)
    snap = entry.get("snapshot_dir", "") or ""
    on_mount = snapshot_lands_on_the_mount(snap, vault_path, workspace_path)
    if on_mount is not None:
        return (_failed(workspace_path, target,
                        f"refusing to publish: the snapshot would land at "
                        f"{on_mount}, inside the attached Cowork workspace "
                        f"{workspace_path}. It carries every note body. Point "
                        "the registry entry's snapshot_dir at a host-only "
                        "directory and re-run."),
                model_source, model_source_error)
    sync_out = _workspace_sync(run, brain_bin, vault_path, snap)
    if sync_out is None:
        timed_out = _sync_timeout_result(workspace_path, target)
        return timed_out, model_source, model_source_error
    ok = sync_out.returncode == 0
    result = {
        "workspace_path": workspace_path,
        "target": target,
        "status": "ok" if ok else "failed",
        "reason": (sync_out.stdout or sync_out.stderr or "").strip(),
    }
    if ok:
        touch_refreshed(
            vault_path=vault_path,
            workspace_path=workspace_path,
            target=target,
        )
    return result, model_source, model_source_error


def restage_workspaces(
    engine_src: Path,
    brainiac_home: Path,
    run: Runner,
    *,
    stage_workspace: Callable[..., dict],
    resolve_model_source: Callable[[], tuple[Path, str]],
    brain_bin: Path | None = None,
) -> list[dict]:
    """Restage every registered Cowork workspace."""
    from ..setup import workspaces as workspace_registry_module

    results: list[dict] = []
    model_source: tuple[Path, str] | None = None
    model_source_error: str | None = None
    brain_bin = brain_bin or brainiac_home / "venv" / (
        "Scripts/brain.exe" if os.name == "nt" else "bin/brain")
    for entry in workspace_registry_module.refresh_entries():
        vault_path = entry.get("vault_path", "")
        workspace_path = entry.get("workspace_path", "")
        target = entry.get("target")
        import platform
        import socket

        if entry.get("arch") != platform.machine():
            results.append({
                "workspace_path": workspace_path,
                "target": target,
                "status": "skipped",
                "reason": "different arch",
            })
            continue
        if entry.get("host") != socket.gethostname():
            try:
                workspace_registry_module.upsert_entry(
                    vault_path=vault_path,
                    workspace_path=workspace_path,
                    # upsert keeps the entry's own value as it stands, None included.
                    target=target,  # ty: ignore[invalid-argument-type]
                    model_dir=entry.get("model_dir"),
                )
            except (OSError, RuntimeError) as exc:  # KeystoreError is a RuntimeError
                results.append(_failed(workspace_path, target,
                                       f"registry host update failed: "
                                       f"{type(exc).__name__}: {exc}"))
                continue
        if not Path(vault_path or workspace_path).exists():
            results.append({
                "workspace_path": workspace_path,
                "target": target,
                "status": "skipped",
                "reason": "folder missing",
            })
            continue

        if target == "host":
            results.append({
                "workspace_path": workspace_path,
                "target": target,
                "status": "ok",
                "reason": "engine refresh covers host leg",
            })
        elif target == "cowork-vm":
            workspace_result, model_source, model_source_error = (
                _restage_cowork_workspace(
                    entry,
                    engine_src,
                    brain_bin,
                    run,
                    stage_workspace=stage_workspace,
                    resolve_model_source=resolve_model_source,
                    touch_refreshed=workspace_registry_module.touch_refreshed,
                    model_source=model_source,
                    model_source_error=model_source_error,
                )
            )
            results.append(workspace_result)
        else:
            results.append({
                "workspace_path": workspace_path,
                "target": target,
                "status": "skipped",
                "reason": f"unknown target {target!r}",
            })
    return results
