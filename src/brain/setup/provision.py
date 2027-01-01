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
  consume markers of registered vaults, report new ones. The owner's approval
  runs ``brain init --full --apply``, ``brain sync --publish``, model staging
  and the registry upsert.

Security rules. Decision C1 (2027-01-01) replaces the 2026-08-16 ruling
("automatic, no approval gate") for NEW vaults:

- A NEW vault waits for the owner. The unattended drain (hourly fold and
  ``brain provision-drain``) only reports it: the marker stays and nothing is
  created. The owner approves on the host with
  ``brain provision-local <vault> --workspace <dir>``; ``brain provision-drain`` and the
  exceptions page show that command (``provision_pending``).
- The vault path is derived from WHERE the marker sits, never from fields
  inside it — a forged marker cannot point the drain at an arbitrary path.
- Only direct children of registered-workspace parents are scanned, and a
  symlinked workspace that resolves elsewhere is skipped, reported.
- A request for an already-registered vault works as before (marker consumed,
  reported as ``already-registered``).
- Nothing is silent: each outcome and each waiting request is reported.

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
import unicodedata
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
from .provision_pending import REQUEST_NAME, registered, resolve_inside, waiting
from .provision_summary import _wire_summary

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
            "note": "a new vault waits for the owner's approval on the host: "
                    "`brain provision-drain` there shows the command. The outcome lands "
                    f"beside this marker as {RESULT_NAME}"}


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
    auto_fixed: list[dict[str, Any]],  # the fold never sets a vault up (C1)
    action_required: list[dict[str, Any]],
) -> None:
    """PRV-10 daily fold: drain pending requests and shape the outcomes into
    the maintain report (never silent). The caller wraps this in its own
    try/except → ``blocked``. Item shapes come from ``maintenance`` so the
    report renders like every other fold."""
    from .. import maintenance as maint

    res = drain()
    if not (res["handled"] or res["stuck_claims"] or res["waiting"]):
        return
    results["provision_drain"] = res
    for w in res["waiting"]:
        action_required.append(maint.action_required_item(
            "a new vault is waiting for your approval", w["text"],
            w["command"] or "rename the folder, then run `brain provision-drain`", w["vault"]))
    for h in res["handled"]:
        if not h.get("ok"):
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


def approve(vault: str | os.PathLike[str], workspace: str | os.PathLike[str], *,
            registry_path: Optional[Path] = None, lock_path: Optional[Path] = None,
            runner: Callable[..., Any] = subprocess.run) -> Optional[dict[str, Any]]:
    """The owner's approval, called by ``brain provision-local`` only.

    None when no new-vault request is involved. Otherwise the result of the
    claimed, pinned setup the drain runs for an approved vault; the status
    ``refused`` means the caller must not touch the path at all."""
    typed = Path(vault).expanduser().absolute()
    home = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
    entries = workspaces.list_entries(
        registry_path=registry_path or home / "workspaces.json")
    same_folder = real_key(typed.parent) == real_key(workspace)
    # Resolved ONCE: the sandbox can turn `vault` into a link to another waiting
    # vault after the check below, so nothing later may resolve it again.
    target = Path(real_key(typed.parent)) / typed.name
    # Before any look that follows a link: a link may point at a registered vault.
    # Where a sandbox request can come from, the workspace must resolve to its own
    # name. This judges `target` itself: a later is_symlink() can see a swap back.
    root = Path(real_key(typed.parent.parent))
    linked_workspace = (root in registered(entries)[0] and target.parent
                        != root / unicodedata.normalize("NFC", typed.parent.name))
    if same_folder and (linked_workspace or typed.is_symlink()
                        or (typed / ".brain").is_symlink()):
        return {"ok": False, "status": "refused", "reason":
                f"{str(typed)!r} is (or holds) a link the sandbox can point anywhere"}
    looked = target if same_folder else Path(real_key(typed))
    if looked in registered(entries)[1] or not request_path(looked).is_file():
        return None
    if not same_folder:
        return {"ok": False, "status": "refused", "reason":
                "a Cowork request waits here: --workspace must be the folder "
                "that holds the vault"}
    res = drain(registry_path=registry_path, lock_path=lock_path, runner=runner,
                approve=target)
    done = next((h for h in res["handled"]
                 if real_key(h["vault"]) == str(target)), None)
    if done and done.get("status") == "skipped-symlink-escape":
        return {**done, "status": "refused",
                "reason": "the vault folder changed into a link"}
    # A request that was here and is gone must not fall back to an unprotected setup.
    return done or {"ok": False, "status": "refused",
                    "reason": "the request changed during the approval; run `brain provision-drain`"}


def drain(*, registry_path: Optional[Path] = None,
          approve: Optional[Path] = None,
          lock_path: Optional[Path] = None,
          runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    """Scan registered-workspace parents for pending requests.

    A new vault is set up only when it is ``approve`` (the owner's command);
    every other one is listed in ``waiting``, untouched. Returns
    ``{"handled": [...], "waiting": [...], "stuck_claims": [...], "roots": [...]}``.
    """
    # Resolve from the ENVIRONMENT at call time, not the module-load-time
    # constants — test isolation (a monkeypatched $BRAINIAC_HOME/$HOME) must
    # bind, or a maintain test scans the developer's live registry.
    home = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
    registry_path = registry_path or home / "workspaces.json"
    lock_path = lock_path or home / "workspaces.lock"
    entries = workspaces.list_entries(registry_path=registry_path)
    roots, registered_vaults = registered(entries)

    handled: list[dict[str, Any]] = []
    stuck: list[str] = []
    waiting_list: list[dict[str, Any]] = []
    for root in sorted(roots):
        if not root.is_dir():
            continue
        # A claim left behind by a crashed drain would strand its vault
        # silently forever — surface it instead.
        stuck.extend(str(p) for p in root.glob(f"*/vault/.brain/{CLAIM_NAME}"))
        for marker in sorted(root.glob(f"*/vault/.brain/{REQUEST_NAME}")):
            vault = marker.parent.parent
            workspace = vault.parent
            paths = resolve_inside(marker, root)  # refuses a VM-planted link
            if paths is None:
                handled.append({"vault": str(vault), "status": "skipped-symlink-escape",
                                "ok": False})
                continue
            real_workspace, real_vault = paths
            # C1: a new vault is not claimed or touched without the owner.
            if (Path(real_key(real_vault)) not in registered_vaults
                    and (approve is None or Path(real_key(real_vault)) != approve)):
                waiting_list.append(waiting(real_vault, real_workspace))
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
            if res.get("ok") or Path(real_key(vault)) in registered(
                    workspaces.list_entries(registry_path=registry_path))[1]:
                claim.unlink(missing_ok=True)
            else:  # a failed approval keeps waiting, and stays visible
                os.replace(claim, marker)
            handled.append(res)
    return {"action": "provision-drain", "handled": handled, "waiting": waiting_list,
            "stuck_claims": stuck, "roots": [str(r) for r in roots]}
