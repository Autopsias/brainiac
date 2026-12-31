"""VM-request → host-drain vault provisioning (PRV-10, 2026-08-17).

A Cowork session can scaffold a vault as plain files, but three steps need
the host: the audit signing key, the per-vault nightly task, and the
workspace registry. Until PRV-10 nothing on the host ever looked for a vault
a Cowork session created, so the work died in the sandbox.

The lane mirrors VM-draft → host-commit capture:

- **VM side** (``brain provision-request``, VM_ALLOWED): write ONE marker,
  ``<vault>/.brain/provision-request.json``. No key, no signing, no launchd —
  a request, exactly like ``draft-capture`` is for notes.
- **Host side** (``brain provision-drain``, host-broker; also a fold on the
  hourly ``brain maintain`` daily branch): scan the PARENT directories of
  already-registered workspaces for pending markers and complete each one —
  ``brain init --full --apply`` (key check + nightly registration + seed),
  ``brain sync --publish``, model staging, registry upsert.

Security rules (owner ruling 2026-08-16: automatic, no approval gate):

- The vault path is derived from WHERE the marker sits, never from fields
  inside it — a forged marker cannot point the drain at an arbitrary path.
- Only direct children of registered-workspace parents are scanned, and a
  symlinked workspace that resolves elsewhere is skipped, reported.
- An already-registered vault is never re-provisioned (marker consumed,
  reported as ``already-registered``).
- Every provision is reported through the maintain results → health report,
  never silent.

Scope limit, stated plainly: the FIRST vault on a machine still needs one
host ``/brainiac-install`` — with an empty registry there are no roots to
scan and no nightly to ride. This lane covers every vault after that.

Filesystem + subprocess only (same contract as ``init.py``): no BrainCore,
no embedder import. Concurrency between two draining nightlies is settled by
an atomic claim-rename on the marker — the loser gets FileNotFoundError and
skips.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .. import atomic_temp
from .._support.key_support import KeystoreError, refuse_key_files_in
from .._support.regular_file import read_regular_text
from . import provision_engine, workspaces
# Wire 5 moved to `provision_mcp` (its own module: the Desktop config is a
# third-party file with a third party still writing to it). Re-exported here
# because this module is the one every caller already imports.
from ..runtime.pathkey import real_key
from .provision_claim import guarded, pin_claim, refuse, watched_run
from .provision_engine import (  # noqa: F401  (facade re-export)
    _INIT_TIMEOUT_S as _INIT_TIMEOUT_S,
    _STAGE_TIMEOUT_S as _STAGE_TIMEOUT_S,
    _find_model_source as _find_model_source,
    _run_engine as _run_engine,
    _stage_cowork_runtime as _stage_cowork_runtime,
    _staging_root as _staging_root,
)
from .provision_mcp import mcp_server_name, register_mcp  # noqa: F401
from .provision_summary import _wire_summary

REQUEST_NAME = "provision-request.json"
CLAIM_NAME = REQUEST_NAME + ".claimed"
RESULT_NAME = "provision-result.json"

_SYNC_TIMEOUT_S = 1800


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def request_path(vault: str | os.PathLike[str]) -> Path:
    return Path(vault) / ".brain" / REQUEST_NAME


def write_request(vault: str | os.PathLike[str], *, role: str) -> dict[str, Any]:
    """Stage a provisioning request. Idempotent; the marker is DATA only —
    the drain derives every path from the marker's location, never its body."""
    vault_p = Path(vault)
    marker = request_path(vault_p)
    result = vault_p / ".brain" / RESULT_NAME
    if marker.exists():
        return {"action": "provision-request", "status": "already-pending",
                "request": str(marker)}
    if result.exists():
        try:
            prior = json.loads(read_regular_text(result))
        except (OSError, json.JSONDecodeError):
            prior = {}
        if prior.get("ok"):
            return {"action": "provision-request", "status": "already-provisioned",
                    "result": str(result)}
    marker.parent.mkdir(parents=True, exist_ok=True)
    # Minimal vault shape so the workspace reads as a vault-in-waiting; the
    # host's `init --full --apply` does the real scaffolding + seeding.
    for zone in ("brain", "raw", "inbox"):
        (vault_p / zone).mkdir(exist_ok=True)
    payload = {"version": 1, "requested_at": _now_iso(), "role": role}
    atomic_temp.write_json_atomic(marker, payload)
    return {"action": "provision-request", "status": "staged",
            "request": str(marker),
            "note": "the host completes provisioning on its next hourly "
                    "maintenance run; the outcome lands beside this marker "
                    f"as {RESULT_NAME}"}


def _registered(entries: list[dict]) -> tuple[set[Path], set[Path]]:
    """(scan roots, registered vault realpaths) from the registry."""
    roots: set[Path] = set()
    vaults: set[Path] = set()
    for e in entries:
        ws = e.get("workspace_path") or ""
        vp = e.get("vault_path") or ""
        if ws:
            roots.add(Path(real_key(ws)).parent)
        if vp:
            # THE key (realpath + NFC): macOS `readdir` hands the drain an NFD
            # spelling of a path the registry stores in NFC, and a realpath-only
            # comparison calls those two different vaults.
            vaults.add(Path(real_key(vp)))
    return roots, vaults


def _stage_model(vault: Path, src: Path) -> dict[str, Any]:
    """Copy a model snapshot into the vault (the fallback when the full Cowork
    staging cannot run). Best-effort: a vault without a model still provisions."""
    dst = vault / ".brain" / "model"
    if dst.is_dir() and any(dst.iterdir()):
        return {"status": "already-present", "path": str(dst)}
    try:
        refuse_key_files_in(src, follow=True)  # never copy a key file onto a mount
        shutil.copytree(src, dst, dirs_exist_ok=True)
        return {"status": "copied", "from": str(src), "path": str(dst)}
    except (OSError, KeystoreError) as exc:
        return {"status": "copy-failed", "from": str(src), "error": str(exc)}


def _provision_one(vault: Path, workspace: Path, *, entries: list[dict],
                   registered_vaults: set[Path],
                   registry_path: Path, lock_path: Path,
                   runner: Callable[..., Any],
                   still_claimed: Optional[Callable[[], bool]] = None) -> dict[str, Any]:
    """The DRAIN's wrapper around the six wires.

    Everything policy lives here and nowhere else: the ``already-registered``
    short-circuit (PRV-10: a registered vault is never re-provisioned, so the
    drain is not a repair path — ``brain provision-local`` is), the model-source
    lookup over the registry, the model-copy + ``sync --publish`` FALLBACK for
    when the Cowork staging could not run, and the report shape the maintain
    fold and ``provision-result.json`` already speak.

    ``still_claimed`` (F37) pins the claimed vault: a step with a check just before it
    is skipped once its path changed (``drain`` then records ``skipped-symlink-escape``);
    steps before the first check are not held back. Limits: ``provision_claim``.
    """
    from .provision_wire import _OK, sweep_status, wire_vault

    claimed = still_claimed or (lambda: True)
    res: dict[str, Any] = {"vault": str(vault), "workspace": str(workspace)}
    if Path(real_key(vault)) in registered_vaults:
        # The short-circuit returns before any wire runs, so the sweep-gap
        # report below it could only ever fire on a vault's FIRST provisioning
        # — i.e. never on the one whose list was wiped later, which is the only
        # case that exists. `sweep_status` is the READ-ONLY form: it creates no
        # folder and writes no plist, so PRV-10 ("a registered vault is never
        # re-provisioned") holds and the finding still reaches `maintain`.
        res.update({"status": "already-registered", "ok": True,
                    "sweep": sweep_status(vault, workspace)})
        return res

    model_src = provision_engine._find_model_source(vault, entries)
    # `sweep_repair=False`: this fold IS the launchd job whose plist the merge
    # would rewrite, and it could only ever ask a human to reload it. The drain
    # REPORTS the gap (`pending`); `brain provision-local` is the repair path.
    # First provisioning still gets the sweep dir for free, because wire 1's
    # `init --full --apply` renders the plist from the merged list.
    wires = wire_vault(vault, workspace, model_dir=str(model_src) if model_src else None,
                       registry_path=registry_path, lock_path=lock_path,
                       sweep_repair=False, runner=runner, still_claimed=still_claimed)
    res["init"] = wires["1"].get("init", {})
    res["wires"] = {k: {"status": v["status"], "detail": v.get("detail", "")}
                    for k, v in wires.items()}
    if not claimed():
        return refuse(res)
    if wires["1"]["status"] == "failed":
        res.update({"status": "init-failed", "ok": False})
        return res

    # The full Cowork staging also lands the model, reconciles the index and
    # publishes the snapshot, so the plain model copy + sync are the FALLBACK
    # for when it cannot run — never both.
    cowork = wires["2"].get("cowork") or {"status": "failed",
                                          "reason": wires["2"].get("detail", "")}
    # WIRE 2's verdict decides, never the stager's own word inside it. The
    # stager reports `staged` off the engine stamp alone, and the stamp is
    # copied hundreds of lines before the model cache and the workspace
    # contract — so wire 2 re-checks the ARTEFACTS and fails a run that
    # produced a subset. If the raw word won here, the drain would skip the
    # model+sync FALLBACK for a runtime that is not there and report a Cowork
    # workspace it never built: the exact partial-staging hole wire 2 closes,
    # one level up. Same predicate wire 4 gates its `cowork-vm` row on, so the
    # two can never disagree about whether this vault staged.
    if wires["2"]["status"] not in _OK and cowork.get("status") == "staged":
        cowork = {**cowork, "status": "failed",
                  "reason": wires["2"].get("detail", "")}
    res["cowork"] = cowork
    if cowork["status"] != "staged":
        # F37: only the check above guards this copytree; a swap during it is not caught.
        res["model"] = (_stage_model(vault, model_src) if model_src
                        else {"status": "no-local-source"})
        res["sync"] = guarded(provision_engine._run_engine, claimed)(
            vault, ["sync", "--publish", "--json"], timeout=_SYNC_TIMEOUT_S, runner=runner)
        sync_ok = bool(res["sync"].get("ok", False))
    else:
        sync_ok = True

    res.update(_wire_summary(wires, sync_ok=sync_ok))
    if cowork["status"] != "staged":
        res["next_step"] = (
            "Cowork runtime NOT staged "
            f"({cowork.get('reason') or cowork.get('stderr')}) — this vault "
            "works on the host; run /brainiac-cowork-setup on a host with a "
            "checkout to make it usable from Cowork")
    res["sweep"] = wires["6"]
    return res


def maintain_fold(
    results: dict[str, Any],
    auto_fixed: list[dict[str, Any]],
    action_required: list[dict[str, Any]],
) -> None:
    """PRV-10 daily fold: drain pending requests and shape the outcomes into
    the maintain report (never silent). The caller wraps this in its own
    try/except → ``blocked``. Item shapes come from ``maintenance`` so the
    report renders like every other fold."""
    from .. import maintenance as maint

    res = drain()
    if not (res["handled"] or res["stuck_claims"]):
        return
    results["provision_drain"] = res
    for h in res["handled"]:
        if h.get("status") == "provisioned" and h.get("ok"):
            auto_fixed.append(maint.auto_fixed_item(
                "provision-drain", h.get("vault", ""),
                "provisioned a Cowork-requested vault "
                "(init --full --apply + sync --publish + registry)"))
        elif not h.get("ok"):
            action_required.append(maint.action_required_item(
                f"vault provisioning failed: {h.get('vault')}",
                f"status={h.get('status')} "
                f"failed_wires={h.get('failed_wires') or []}",
                "run `brain provision-drain` by hand and read its report",
                h.get("vault", "")))
        sweep = h.get("sweep") or {}
        if sweep.get("status") in ("pending", "failed"):
            # The drain deliberately does NOT edit the launchd plist of the job
            # running it, and could not reload it if it did. It reports; the
            # operator command repairs.
            action_required.append(maint.action_required_item(
                "the Cowork deliverables folder is not swept into this vault",
                sweep.get("detail", ""),
                f"run `brain provision-local {h.get('vault')} --workspace "
                f"<the attached folder>`", h.get("vault", "")))
    for s in res["stuck_claims"]:
        action_required.append(maint.action_required_item(
            "a provision claim marker is stuck (crashed drain?)", s,
            "inspect, then rename back to provision-request.json to retry", s))


def drain(*, registry_path: Optional[Path] = None,
          lock_path: Optional[Path] = None,
          runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    """Scan registered-workspace parents for pending requests; complete each.

    Returns ``{"handled": [...], "stuck_claims": [...], "roots": [...]}`` —
    empty ``handled`` on the (overwhelmingly common) no-request run.
    """
    # Resolve from the ENVIRONMENT at call time, not the module-load-time
    # constants — test isolation (a monkeypatched $BRAINIAC_HOME/$HOME) must
    # bind, or a maintain test scans the developer's live registry.
    home = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
    registry_path = registry_path or home / "workspaces.json"
    lock_path = lock_path or home / "workspaces.lock"
    entries = workspaces.list_entries(registry_path=registry_path)
    roots, registered_vaults = _registered(entries)

    handled: list[dict[str, Any]] = []
    stuck: list[str] = []
    for root in sorted(roots):
        if not root.is_dir():
            continue
        # A claim left behind by a crashed drain would strand its vault
        # silently forever — surface it instead.
        stuck.extend(str(p) for p in root.glob(f"*/vault/.brain/{CLAIM_NAME}"))
        for marker in sorted(root.glob(f"*/vault/.brain/{REQUEST_NAME}")):
            vault = marker.parent.parent
            workspace = vault.parent
            real_workspace = Path(os.path.realpath(workspace))
            real_vault = Path(os.path.realpath(vault))
            # The VM owns everything under `workspace` (PRV-10) and can make
            # `vault` itself a symlink to an arbitrary host directory while
            # still passing the workspace-parent check below. Require the
            # resolved vault to land exactly at <real workspace>/vault, or
            # the drain would init/sync/register/MCP-wire an attacker-chosen
            # path instead of the requested workspace's own vault.
            if real_workspace.parent != root or real_vault != real_workspace / "vault":
                handled.append({"vault": str(vault), "status": "skipped-symlink-escape",
                                "ok": False})
                continue
            # `.brain` is VM-writable too: a symlinked one would carry the
            # claim and the result file to a host directory (F6).
            if marker.parent.is_symlink():
                handled.append({"vault": str(vault), "status": "skipped-symlink-escape",
                                "ok": False})
                continue
            claim = marker.with_name(CLAIM_NAME)
            try:
                os.rename(marker, claim)  # atomic claim; racing drain loses cleanly
            except FileNotFoundError:
                continue
            # Re-verify after the claim and hand every later step the RESOLVED
            # path, so a swap of <workspace>/vault between the check above and
            # the provisioning below is refused instead of followed (F39).
            if (Path(os.path.realpath(workspace)) != real_workspace
                    or Path(os.path.realpath(vault)) != real_vault
                    or vault.is_symlink() or marker.parent.is_symlink()):
                handled.append({"vault": str(vault), "status": "skipped-symlink-escape",
                                "ok": False})
                continue
            vault = real_vault
            # `vault` is only a string the VM can re-point (F37): pin the directory. The real
            # `subprocess.run` becomes a watchdog that stops a running child on loss; a test fake is not watched.
            # A watched child leaves the drain's group, so a SIGTERM to the drain kills it first; SIGKILL, SIGHUP do not.
            still_claimed = pin_claim(real_vault)
            run = watched_run(still_claimed) if runner is subprocess.run else runner
            try:
                res = _provision_one(
                    vault, real_workspace, entries=entries,
                    registered_vaults=registered_vaults,
                    registry_path=registry_path, lock_path=lock_path,
                    runner=run, still_claimed=still_claimed)
                res["workspace"] = str(workspace)  # as found; every step acted on the resolved one
            except Exception as exc:  # noqa: BLE001 — report, never abort the fold
                res = {"vault": str(vault), "status": "error",
                       "ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if not still_claimed():  # swapped while a child ran: write nothing through it
                handled.append(refuse(res))
                continue  # the claim stays for inspection, like the re-check refusal above
            res["completed_at"] = _now_iso()
            result_file = vault / ".brain" / RESULT_NAME
            try:
                # Unpredictable O_EXCL temp name + rename: never writes
                # THROUGH a symlink planted at the result name (F6).
                from ..supersession.durability import _write_atomic_durable
                _write_atomic_durable(result_file,
                              (json.dumps(res, indent=2) + "\n").encode("utf-8"),
                              mode=0o644)
            except OSError:
                pass
            claim.unlink(missing_ok=True)
            handled.append(res)
    return {"action": "provision-drain", "handled": handled,
            "stuck_claims": stuck, "roots": [str(r) for r in roots]}
