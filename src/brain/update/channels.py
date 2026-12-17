"""Update rollout operations."""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from ..cowork.snapshot_guard import snapshot_lands_on_the_mount
from .stage_failure import _failed, _stage_failure
from ..doctor.vmstaging import put_file_nofollow
from ..doctor import (
    CHANNEL_EDITABLE,
    CHANNEL_PIP_USER,
    CHANNEL_PIPX,
    CHANNEL_PYPI_UV,
    CHANNEL_VENV_WHEEL,
)
from .pycache_cleanup import prune_orphan_cos_pycache
from . import rollback, scheduled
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


@dataclass(frozen=True)
class WorkspaceStageCallbacks:
    """Source callbacks for filesystem staging seams."""

    packaged_script: Callable[[str, Optional[Path]], Optional[Path]]
    resolve_model_source: Callable[[], tuple[Path, str]]
    stage_model_cache: Callable[[Path, tuple[Path, str]], dict]
    ssot_version: Callable[[Path], Optional[str]]
    read_version_stamp: Callable[[Path], Optional[str]]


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
    return run([python_executable, "-m", "pip", "install", "--user", "--upgrade", spec],
               timeout=ENGINE_INSTALL_TIMEOUT_S)


def upgrade_venv_wheel(
    run: Runner,
    pip_path: Path,
    target: str,
) -> subprocess.CompletedProcess[str]:
    """Upgrade a non-editable wheel inside the legacy venv."""
    return run([str(pip_path), "install", "--upgrade", target], timeout=ENGINE_INSTALL_TIMEOUT_S)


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
            target = (f"{engine_src}[mcp]" if has_checkout
                      else _pinned(pin_version, pin_artifact) if pin_version else "brainiac-cli[mcp]")
            return upgrade_venv_wheel(run, pip_path, target), legacy_bin
        if not has_checkout:
            return None, brain_bin
        if not pip_path.exists():
            run(["python3", "-m", "venv", str(legacy_venv_dir)])
        return upgrade_editable(run, pip_path, engine_src), legacy_bin
    except (OSError, subprocess.SubprocessError) as exc:  # a timeout too: switch back later
        return subprocess.CompletedProcess([], 1, "", f"{type(exc).__name__}: {exc}"), brain_bin


def _version_matches(seen: str, pin: Optional[str]) -> bool:
    return pin is None or (seen.split() or [""])[-1] == pin


def _check_or_switch_back(kept, ok, brain_bin, run, vault, brainiac_home, old_version, detail,
                          pin_version=None):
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
        if check.get("version") != kept.get("from_version") and not scheduled.same_job_inputs(kept, brainiac_home, rollback.job_vaults):
            rollback.mark_job_refresh(brainiac_home, check.get("version") or "")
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
    vault = rollback.probe_vault(brainiac_home)
    try:
        env_dir = rollback.engine_env_dir(channel, brainiac_home, run)
    except rollback.EnvUnknown as exc:
        return _refusal(old_version, channel, f"{exc}; no copy could be kept to switch back to")
    kept, refusal = _keep_working_copy(env_dir, brainiac_home, brain_bin, run, vault,
                                       old_version, channel,
                                       to_version=None if has_checkout else pin_version)
    refusal = refusal or _unattended_env_refusal(unattended, env_dir, old_version, channel)
    if refusal is not None:
        return refusal

    install_out, brain_bin = _install_on_channel(
        channel, run, engine_src=engine_src, has_checkout=has_checkout,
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
        pin_version=None if has_checkout else pin_version)
    # Always the engine ON DISK: a failed install may have changed it anyway.
    new_version = _read_installed_version(brain_bin, run)
    result = {
        "ok": ok,
        "old_version": old_version,
        "new_version": new_version,
        "detail": detail,
        "channel": channel,
        "rollback": back or {"kept": False, "reason": (
            "no environment of its own on this channel")},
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
    callbacks: WorkspaceStageCallbacks,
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

    source = model_source or callbacks.resolve_model_source()
    model_status = callbacks.stage_model_cache(brain_dir, source)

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
        script_src = callbacks.packaged_script(script_name, engine_src)
        if script_src is not None:
            destination = brain_dir / script_name
            put_file_nofollow(script_src, destination, 0o755)

    ssot = callbacks.ssot_version(engine_src)
    staged = callbacks.read_version_stamp(engine_dir / "brain" / "_version.py")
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
