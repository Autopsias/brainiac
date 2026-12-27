"""The engine-facing building blocks of provisioning: run the engine on a
vault, find a local model, stage the Cowork runtime.

Split out of :mod:`brain.setup.provision` so the wire modules can import them
without importing the drain. Callers inside ``brain.setup`` look them up on
THIS module at call time, so this is the module a test patches.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Optional

import brain

from .._support.isolated_boot import module_argv
from . import engine_source

_INIT_TIMEOUT_S = 900
_STAGE_TIMEOUT_S = 3600


def _run_engine(vault: Path, argv: list[str], *, timeout: int,
                runner: Callable[..., Any],
                env_extra: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Run `python -m brain --vault <vault> <argv...>` with BRAIN_VAULT set
    (the task registrar reads the vault from the ENVIRONMENT, not --vault).

    ``env_extra`` reaches the whole chain: ``init --full --apply`` ->
    ``scripts/register_tasks.py`` -> ``scripts/install-brief-mac.sh``, each of
    which passes ``os.environ`` straight down. That is how the merged
    ``BRAIN_WORKSPACE_SWEEP_DIRS`` gets INTO the rendered plist instead of being
    overwritten by the next re-render (install-brief-mac.sh:91).

    PYTHONPATH pins the child to THIS ``brain``: ``-m brain`` resolves on the
    CHILD's path, so a second checkout ran the INSTALLED engine (2026-08-31).
    """
    cmd = [*module_argv("brain"), "--vault", str(vault), *argv]
    here = str(Path(brain.__file__).resolve().parent.parent)  # src/
    env = {**os.environ, "BRAIN_VAULT": str(vault), **(env_extra or {}),
           "PYTHONPATH": (here + os.pathsep
                          + os.environ.get("PYTHONPATH", "")).rstrip(os.pathsep)}
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except Exception as exc:  # spawn failure / timeout  # noqa: BLE001 — returns ok=False with the error as the step report
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    out: dict[str, Any] = {"ok": proc.returncode == 0, "exit": proc.returncode}
    if proc.returncode != 0:
        out["stderr"] = (proc.stderr or "").strip()[-500:]
    try:  # a refusal prints its report too, then exits non-zero
        out["report"] = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        pass
    return out


def _find_model_source(vault: Path, entries: list[dict]) -> Path | None:
    """An already-staged local bge-m3-int8 snapshot to seed the new vault from,
    so its Cowork leg never needs the (proxy-blocked) network download. Prefers
    a model already inside this vault, then any registered vault's."""
    own = vault / ".brain" / "model"
    if own.is_dir() and any(own.iterdir()):
        return own
    for e in entries:
        for cand in (Path(e["model_dir"]) if e.get("model_dir") else None,
                     Path(e["vault_path"]) / ".brain" / "model"
                     if e.get("vault_path") else None):
            if cand is not None and cand.is_dir() and any(cand.iterdir()):
                return cand
    return None


def _stage_cowork_runtime(vault: Path, model_src: Path | None, workspace: Path, *,
                          runner: Callable[..., Any],
                          snapshot_dir: str | Path | None = None) -> dict[str, Any]:
    """Assemble the VM-readable runtime (engine, per-arch ELFs, model, skills,
    routines, published snapshot) into the workspace.

    This is what makes the vault usable FROM Cowork at all, and it is why the
    drain must not write a ``cowork-vm`` registry entry on its own say-so: the
    installer is a shell script needing a checkout AND built Linux ELFs, so a
    pure PyPI install cannot run it. When it cannot run, we say so and record
    the vault host-only — a registry entry claiming a Cowork-ready workspace
    that has no engine in it is exactly the defect this function exists to
    stop (measured 2026-08-17 on a newly provisioned vault: a Cowork session opened
    the folder and found `brain: command not found`).

    ``workspace`` is the ATTACHED FOLDER and is passed to the installer as its
    fourth argument. It is separate from ``vault`` because after the s07 cutover
    they are separate places, and passing only the vault was a real hole, found
    by peer review 2026-08-29: the installer puts its whole leak refusal behind
    ``if [ -n "$4" ]``, so a three-argument call skipped the refusal AND took the
    branch that assumes ``$VAULT/..`` is the attached folder. On a relocated
    vault that stages the engine to ``<vault>/.brain`` --- off the mount, where
    no Cowork sandbox can see it --- and then the stamp check below, which used
    to look at that same wrong-side path, certified it as ``staged`` and let the
    drain write a ``cowork-vm`` registry entry. That is verbatim the defect the
    paragraph above says this function exists to stop.
    """
    brain_dir = _staging_root(vault, workspace)
    if model_src is None:
        return {"status": "skipped", "reason": "no local model snapshot found"}
    checkout = engine_source.resolve_engine_source()
    if checkout is None:
        return {"status": "skipped", "reason": "no engine checkout resolved"}
    script = checkout / "tools" / "cowork_workspace_install.sh"
    if not script.is_file():
        return {"status": "skipped", "reason": f"{script} not present"}
    dist = checkout / "dist"
    elfs = sorted(p.name for p in dist.glob("brain-linux-*") if p.is_file())
    if not elfs:
        return {"status": "skipped",
                "reason": f"no Linux ELFs built in {dist} "
                          "(host: tools/build_brain_binary_linux.sh)"}
    # The installer needs to know where the published snapshot goes: it refuses
    # any destination inside the attached folder, and until 2026-08-30 nothing
    # in this lane passed a value at all, so the guard ran against the shell's
    # ambient environment rather than the vault's own default.
    from .. import config as _config

    env = {**os.environ,
           "BRAIN_SNAPSHOT_DIR": str(snapshot_dir or _config.snapshot_dir(vault))}
    try:
        proc = runner([str(script), str(vault), str(model_src), str(dist),
                       str(workspace)],
                      capture_output=True, text=True, timeout=_STAGE_TIMEOUT_S,
                      cwd=str(checkout), env=env)
    except Exception as exc:  # noqa: BLE001 — returns status=failed with the error, never claims staged
        return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}
    if proc.returncode != 0:
        return {"status": "failed", "exit": proc.returncode,
                "stderr": (proc.stderr or "").strip()[-500:]}
    # Verify the claim by looking for what the staging must have produced,
    # never by trusting the exit code alone: a `set -e` script can report 0
    # from a wrapper while an inner phase died, and the whole point of this
    # lane is that nothing downstream claims a capability it does not have.
    # Verify the STAGING ROOT the installer actually wrote to, not `vault/.brain`
    # --- on a relocated vault those are different directories, and checking the
    # wrong one is a stamp that cannot fail.
    stamp = brain_dir / "engine" / "brain" / "_version.py"
    if not stamp.is_file():
        return {"status": "failed", "exit": 0,
                "reason": f"installer reported success but {stamp} is absent"}
    return {"status": "staged", "checkout": str(checkout), "elfs": elfs}


def _staging_root(vault: Path, workspace: Path) -> Path:
    """The relocation-aware ``.brain`` --- ``vault/.brain`` co-located, on the
    mount once the vault moves. One resolver, shared with the installer."""
    from ..cowork_staging import staging_root

    return staging_root(vault, workspace)
