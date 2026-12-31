"""Full initialization steps."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable


InitCallback = Callable[..., Any]


@dataclass(frozen=True)
class InitStepCallbacks:
    """Source callbacks used by full initialization."""

    discover_repo_root: InitCallback
    detect_client: InitCallback
    overlay_dir: InitCallback
    resolve_template_dir: InitCallback
    seed_sample_notes: InitCallback
    build_index: InitCallback
    scaffold_overlay: InitCallback
    validate_overlay: InitCallback
    provision_signing_key: InitCallback
    resolve_manifest_path: InitCallback
    load_registrar: InitCallback
    register_tasks: InitCallback


def _seed_step(
    callbacks: InitStepCallbacks,
    vault: str | os.PathLike[str] | None,
    client: str,
    seed_vault: bool,
) -> tuple[dict[str, Any], list[str]]:
    """Run the optional host vault seed."""
    seed_report: dict[str, Any]
    if seed_vault and client == "host":
        seed_report = callbacks.seed_sample_notes(vault)
    else:
        seed_report = {
            "performed": False,
            "reason": (
                "disabled (--no-seed-vault)"
                if not seed_vault
                else "seeding is host-only (vm role never writes directly "
                "into vault/brain/)"
            ),
            "created": [],
        }
    if seed_report["performed"]:
        steps = [f"vault seed: wrote {len(seed_report['created'])} sample note(s)"]
    elif seed_report.get("resumed"):
        steps = [f"vault seed: {seed_report['reason']}"]
        if seed_report["created"]:
            steps.append("vault seed: finished the interrupted write of "
                         + ", ".join(seed_report["created"]))
    else:
        steps = [f"vault seed: skipped ({seed_report['reason']})"]
    return seed_report, steps


RETRY = "run `brain init --full --apply` again to finish setup"


def _index_step(
    callbacks: InitStepCallbacks,
    vault: str | os.PathLike[str] | None,
    client: str,
    apply: bool,
    seed_report: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Build the seeded index when the install promises an applied host, then
    put the seeded notes in the audit chain (85ec832: a new vault was born
    with its seed notes outside the chain). Signing runs after the index
    build and only when it succeeded, because ``brain write`` indexes as it
    signs and has nothing to write into otherwise."""
    from . import init_samples, init_seed

    # The search proof asks for the welcome note, or for another sample when
    # the owner deleted it.
    present = [r for r in seed_report.get("pending", []) if r != "index.md"]
    probe = init_samples.WELCOME if init_samples.WELCOME in present or not present \
        else present[0]
    if apply and client == "host" and seed_report.get("resumed"):
        # A retry finishes only the known setup work an earlier run left.
        pending = init_seed._unfinished(
            vault, seed_report["pending"], seed_report["digests"])
        if not pending:
            # Every sample is signed; still prove search before saying done
            # (a lost index is not finished), and fall through to a rebuild
            # (signing nothing) when it fails.
            ready = init_seed._verify_ready(vault, probe)
            if ready["ok"]:
                init_samples.record_setup_ready(vault, True)
                reason = "already finished by an earlier `brain init`"
                return {"performed": False, "ok": True, "ready": ready,
                        "reason": reason}, {"performed": False, "reason": reason}, [
                    "index build: skipped (setup already finished)",
                    "ready: the sample note is found by search"]
        seed_report = {**seed_report, "created": pending}
    if apply and client == "host" and (
            seed_report["performed"] or seed_report.get("resumed")):
        # `brain rebuild` builds into a staging copy and swaps it in only when
        # complete (ADR 0007), so a failed retry keeps the last working index.
        # Drop an older proof first: a stop mid-run must not leave it behind.
        init_samples.record_setup_ready(vault, False)
        index_report = callbacks.build_index(vault)
        if index_report["ok"]:
            steps = ["index build: rebuilt (seeded notes are searchable)"]
        else:
            steps = [
                f"index build: FAILED ({index_report['reason']}) — {RETRY}"
            ]
        if index_report["ok"]:
            sign_report = init_seed._sign_seeded_notes(
                vault, seed_report["created"],
                digests=seed_report.get("digests"))
            steps.append(
                f"audit chain: signed {len(sign_report['signed'])} seeded note(s)"
                if sign_report["ok"] else
                f"audit chain: signed {len(sign_report['signed'])}, "
                f"{len(sign_report['failed'])} unsigned — `brain doctor` reports "
                "them; sign with `brain write` once a signing key is available")
            index_report = {**index_report,
                            "ready": init_seed._verify_ready(vault, probe)}
            ready = index_report["ready"]
            init_samples.record_setup_ready(vault, ready["ok"] and sign_report["ok"])
            steps.append(
                "ready: the sample note is found by search" if ready["ok"]
                else f"ready: NO ({ready['reason']}) — {RETRY}")
        else:
            # No proof this run: drop an older ready record so the guided
            # install retries instead of saying `already`.
            sign_report = {"performed": False,
                           "reason": "index build failed — nothing signed into"}
        return index_report, sign_report, steps
    return {
        "performed": False,
        "reason": "no seeded notes to index" if apply else "dry-run (no --apply)",
    }, {
        "performed": False,
        "reason": "no seeded notes to sign" if apply else "dry-run (no --apply)",
    }, []


def _overlay_step(
    callbacks: InitStepCallbacks,
    active_overlay_dir: Any,
    resolved_template_dir: Any,
    scaffold: bool,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Scaffold and validate the active overlay."""
    overlay_report: dict[str, Any] = {"overlay_dir": str(active_overlay_dir)}
    if scaffold:
        scaffold_report = callbacks.scaffold_overlay(
            active_overlay_dir,
            resolved_template_dir,
        )
        if scaffold_report["performed"]:
            steps = [
                f"overlay scaffold: created {len(scaffold_report['created'])} file(s), "
                f"skipped {len(scaffold_report['skipped'])} filled category(ies)"
            ]
        else:
            steps = [f"overlay scaffold: skipped ({scaffold_report.get('reason')})"]
    else:
        scaffold_report = {
            "performed": False,
            "reason": "disabled (--no-scaffold-overlay)",
            "created": [],
            "skipped": [],
        }
        steps = ["overlay scaffold: disabled"]
    overlay_report["scaffold"] = scaffold_report
    validation = callbacks.validate_overlay(active_overlay_dir)
    overlay_report["validation"] = validation
    steps.append(f"overlay validation: {'valid' if validation['valid'] else 'INVALID'}")
    return overlay_report, validation, steps


def _key_step(
    callbacks: InitStepCallbacks,
    client: str,
    apply: bool,
) -> tuple[dict[str, Any], list[str]]:
    """Provision the host audit key when applying an install."""
    if client == "host" and apply:
        try:
            key_report = callbacks.provision_signing_key()
        except Exception as exc:  # noqa: BLE001 — reports the key as unavailable with the error and init continues
            key_report = {"status": "unavailable", "error": str(exc)}
        return key_report, [f"audit key: {key_report['status']}"]
    return {"status": "skipped (vm role or dry-run)"}, []


def _task_step(
    callbacks: InitStepCallbacks,
    client: str,
    repo_root: Any,
    vault: str | os.PathLike[str] | None,
    manifest: str | os.PathLike[str] | None,
    register_tasks: bool,
    apply: bool,
    save_cowork_prompt: str | os.PathLike[str] | None,
) -> tuple[dict[str, Any], list[str]]:
    """Register scheduled tasks through the selected client leg."""
    if not register_tasks:
        return {"registrar": "disabled", "state": "disabled"}, [
            "task registration: disabled (--no-register-tasks)"
        ]
    manifest_path = callbacks.resolve_manifest_path(manifest, repo_root, vault)
    registrar = callbacks.load_registrar(repo_root)
    # The registrar reads BRAIN_VAULT: give it the vault this init chose
    # (--vault wins over an inherited or absent variable), then restore it.
    before = os.environ.get("BRAIN_VAULT")
    if vault:
        os.environ["BRAIN_VAULT"] = os.path.realpath(os.path.expanduser(os.fspath(vault)))
    try:
        tasks_report = callbacks.register_tasks(
            client=client,
            registrar=registrar,
            manifest_path=manifest_path,
            apply=apply,
            save_cowork_prompt=save_cowork_prompt,
        )
    finally:
        if before is None:
            os.environ.pop("BRAIN_VAULT", None)
        else:
            os.environ["BRAIN_VAULT"] = before
    return tasks_report, [
        f"task registration ({client}): registrar={tasks_report.get('registrar')}"
    ]


def _init_backup_explanation() -> str:
    """Plain explanation of off-device backups and both recovery keys (never asserts keys copied)."""
    from ..runtime import backup_enrollment as enroll_state

    return enroll_state.explanation()


def _backup_decline_or_pending(
    resolved_vault: Any,
    apply: bool,
    *,
    backup_dest: str | os.PathLike[str] | None,
    keys_copied: bool,
    accept_same_device: bool,
    decline_backup: bool,
    enroll_state: Any,
) -> tuple[dict[str, Any], list[str]] | None:
    from pathlib import Path

    if backup_dest and decline_backup:
        return {
            "status": "refused", "ok": False,
            "error": "--backup-dest and --decline-backup cannot be used together",
        }, ["encrypted backup: refused"]
    if decline_backup:
        if not apply:
            return {"status": "would_decline", "ok": True, "prompt_again": False}, [
                "encrypted backup: would_decline"
            ]
        try:
            res = enroll_state.record_declined(resolved_vault)
            return {"status": "declined", "ok": True, **res}, ["encrypted backup: declined"]
        except ValueError as exc:
            return {"status": "refused", "ok": False, "error": str(exc)}, [
                "encrypted backup: refused"
            ]
    if backup_dest:
        if not keys_copied:
            return {
                "status": "refused", "ok": False,
                "error": "backups stay off until you confirm offline copies of both key files (--keys-copied)",
                "explanation": _init_backup_explanation(),
            }, ["encrypted backup: refused"]
        return {
            "status": "pending_consent", "ok": True,
            "dest": str(Path(backup_dest).expanduser()),
            "accept_same_device": accept_same_device,
            "keys_copied": keys_copied,
        }, ["encrypted backup: pending_consent"]
    return None


def _backup_step(
    vault: str | os.PathLike[str] | None,
    client: str,
    role: str,
    apply: bool,
    *,
    backup_dest: str | os.PathLike[str] | None = None,
    keys_copied: bool = False,
    accept_same_device: bool = False,
    decline_backup: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """One-time encrypted backup offer or decline (CONTROL-06, no folds/core import)."""
    from pathlib import Path

    from .. import config
    from ..runtime import backup_enrollment as enroll_state

    if client != "host":
        status = "refused" if (backup_dest or decline_backup) else "skipped"
        key = "error" if status == "refused" else "reason"
        return {
            "status": status, "ok": status != "refused",
            key: "backup enrollment is host-only (vm role never writes backup consent)",
        }, [f"encrypted backup: {status}"]
    resolved_vault: Path | None = Path(vault) if vault is not None else None
    if resolved_vault is None:
        try:
            resolved_vault = config.vault_root(None)
        except config.VaultNotFoundError:
            return {"status": "skipped", "ok": True, "reason": "no vault path resolved"}, [
                "encrypted backup: skipped"
            ]
    explicit = _backup_decline_or_pending(
        resolved_vault, apply,
        backup_dest=backup_dest, keys_copied=keys_copied,
        accept_same_device=accept_same_device, decline_backup=decline_backup,
        enroll_state=enroll_state,
    )
    if explicit is not None:
        return explicit
    cur = enroll_state.enrollment_state(resolved_vault)
    if cur["state"] in ("scheduled", "declined", "offered", "unscheduled"):
        return {
            "status": cur["state"], "ok": True,
            "prompt_again": False, "newly_offered": False, **cur,
        }, [f"encrypted backup: {cur['state']}"]
    if apply:
        enroll_state.record_offered(resolved_vault)
    return {
        "status": "offered", "ok": True, "prompt_again": False, "newly_offered": True,
        "explanation": _init_backup_explanation(),
        "enable_command": "brain backup --schedule --dest <off-device-folder> --keys-copied",
        "decline_command": "brain backup --decline",
    }, ["encrypted backup: offered"]


def run_full_init(
    *,
    vault: str | os.PathLike[str] | None,
    overlay_dir: str | os.PathLike[str] | None,
    role: str,
    scaffold: bool = True,
    template_dir: str | os.PathLike[str] | None = None,
    register_tasks: bool = True,
    apply: bool = False,
    manifest: str | os.PathLike[str] | None = None,
    save_cowork_prompt: str | os.PathLike[str] | None = None,
    seed_vault: bool = True,
    backup_dest: str | os.PathLike[str] | None = None,
    keys_copied: bool = False,
    accept_same_device: bool = False,
    decline_backup: bool = False,
    callbacks: InitStepCallbacks,
) -> dict[str, Any]:
    """Run the full initialization sequence."""
    repo_root = callbacks.discover_repo_root()
    client = callbacks.detect_client(role)
    active_overlay_dir = callbacks.overlay_dir(vault, overlay_dir)
    resolved_template_dir = callbacks.resolve_template_dir(template_dir, repo_root)
    steps: list[str] = [f"client detected: {client} (role={role})"]
    seed_report, seed_steps = _seed_step(callbacks, vault, client, seed_vault)
    steps.extend(seed_steps)
    # Before the key step, which needs the vault folder: with --no-seed-vault only this makes it.
    overlay_report, validation, overlay_steps = _overlay_step(
        callbacks,
        active_overlay_dir,
        resolved_template_dir,
        scaffold,
    )
    steps.extend(overlay_steps)
    # Before the index step, which signs the seeded notes: without a key they stay unsigned.
    key_report, key_steps = _key_step(callbacks, client, apply)
    steps.extend(key_steps)
    index_report, sign_report, index_steps = _index_step(
        callbacks,
        vault,
        client,
        apply,
        seed_report,
    )
    steps.extend(index_steps)
    # No usable key stops the install here: re-registering would rewrite and reload
    # the existing job, possibly dropping the only key it still carries.
    key_failed = key_report.get("status") in ("refused", "unavailable")
    if key_failed:
        tasks_report: dict[str, Any] = {"registrar": "skipped (audit key refused)"}
        task_steps = ["task registration: skipped (audit key refused)"]
    else:
        tasks_report, task_steps = _task_step(
            callbacks,
            client,
            repo_root,
            vault,
            manifest,
            register_tasks,
            apply,
            save_cowork_prompt,
        )
    steps.extend(task_steps)
    backup_report, backup_steps = _backup_step(
        vault,
        client,
        role,
        apply,
        backup_dest=backup_dest,
        keys_copied=keys_copied,
        accept_same_device=accept_same_device,
        decline_backup=decline_backup,
    )
    steps.extend(backup_steps)

    host_leg = tasks_report.get("host") or {}
    apply_result = host_leg.get("apply_result")
    task_hard_fail = (
        isinstance(apply_result, dict)
        and apply_result.get("exit_code") not in (0, None)
    )
    # A skipped build has no "ok"; a build that never ended has ok=False, performed=False.
    index_hard_fail = not (index_report.get("ok", True)
                           and index_report.get("ready", {}).get("ok", True))
    backup_hard_fail = backup_report.get("ok") is False
    ok = bool(validation["valid"]) and not (
        task_hard_fail or index_hard_fail or key_failed or backup_hard_fail
    )

    return {
        "action": "init-full",
        "ok": ok,
        "client": client,
        "role": role,
        "repo_root": str(repo_root) if repo_root else None,
        "seed": seed_report,
        "index": index_report,
        # Deliberately NOT folded into `ok`, unlike the index build above: an
        # empty index is silent (retrieval just returns nothing), whereas an
        # unsigned note is already reported loudly by `invariants.unsigned_notes`
        # and by `brain doctor`. A box with no signing key should still init.
        "audit_sign": sign_report,
        "overlay": overlay_report,
        "audit_key": key_report,
        "tasks": tasks_report,
        "backup": backup_report,
        "steps": steps,
    }


def _render_seed(report: dict[str, Any]) -> list[str]:
    """Render the seed section of an initialization report."""
    seed = report.get("seed") or {}
    if seed.get("performed"):
        lines = [f"seed: wrote {len(seed['created'])} sample note(s)"]
        for created in seed["created"]:
            lines.append(f"  + {created}")
    elif seed.get("resumed"):
        lines = [f"seed: {seed.get('reason')}"]
        lines += [f"  + {created} (finished an interrupted write)"
                  for created in seed["created"]]
    else:
        lines = [f"seed: not performed ({seed.get('reason')})"]
    return lines


def _render_import(report: dict[str, Any]) -> list[str]:
    """Render the optional import section of an initialization report."""
    import_report = report.get("import")
    if not import_report:
        return []
    lines = [f"import: {import_report['import_dir']}"]
    lines.append(
        f"  staged {import_report['staged']}/{import_report['file_count']} file(s), "
        f"{import_report['total_bytes']} bytes"
    )
    ingest = import_report.get("ingest", {})
    lines.append(
        f"  ingest: {len(ingest.get('processed', []))} processed, "
        f"{len(ingest.get('duplicates', []))} duplicate(s), "
        f"{len(ingest.get('quarantined', []))} quarantined"
    )
    return lines


def _render_overlay(report: dict[str, Any]) -> list[str]:
    """Render the overlay and validation sections of an initialization report."""
    lines = [f"overlay: {report['overlay']['overlay_dir']}"]
    scaffold_report = report["overlay"].get("scaffold", {})
    if scaffold_report.get("performed"):
        lines.append(
            f"  scaffold: +{len(scaffold_report['created'])} created, "
            f"{len(scaffold_report['skipped'])} category(ies) already filled"
        )
        for created in scaffold_report["created"]:
            lines.append(f"    + {created}")
    else:
        lines.append(f"  scaffold: not performed ({scaffold_report.get('reason')})")
    validation = report["overlay"]["validation"]
    lines.append(f"  valid: {validation['valid']}")
    for category, info in validation["categories"].items():
        status = "ok" if not info["issues"] else "ISSUES"
        lines.append(f"    {category}/: {status} ({info['file_count']} file(s))")
        for issue in info["issues"]:
            lines.append(f"      - {issue}")
    return lines


def _render_tasks(report: dict[str, Any]) -> list[str]:
    """Render the task registration section of an initialization report."""
    tasks = report["tasks"]
    lines = ["", f"tasks: registrar={tasks.get('registrar')}"]
    if tasks.get("manifest"):
        lines.append(f"  manifest: {tasks['manifest']}")
    if "host" in tasks:
        host = tasks["host"]
        lines.append(
            f"  host leg ({host.get('detected_os')}): task={host.get('task_id')} "
            f"action={host.get('action')} apply={tasks.get('apply')}"
        )
        lines.append(f"    already_registered: {host.get('already_registered')}")
        lines.append(f"    state: {host.get('state')}")
        lines.append(f"    result: {host.get('apply_result')}")
        synthesis = host.get("synthesis")
        if synthesis:
            lines.append(f"  host leg task 2/2: task={synthesis.get('task_id')}")
            lines.append(
                f"    already_registered: {synthesis.get('already_registered')} "
                f"({synthesis.get('probe_detail')})"
            )
    if "cowork" in tasks:
        cowork = tasks["cowork"]
        lines.append(
            f"  cowork leg: {len(cowork['vm_eligible_tasks'])} poke-only "
            f"trigger(s) to register: {', '.join(cowork['vm_eligible_tasks'])}"
        )
        if cowork.get("warning"):
            lines.append(f"    WARNING: {cowork['warning']}")
        if cowork.get("saved_to"):
            lines.append(f"    paste-prompt saved to: {cowork['saved_to']}")
        else:
            lines.append(
                "    (paste-prompt in the --json report; re-run with "
                "--save-cowork-prompt <path> to write it out)"
            )
    if tasks.get("hint"):
        lines.append(f"  hint: {tasks['hint']}")
    return lines


def _render_backup(report: dict[str, Any]) -> list[str]:
    """Render the optional one-time backup offer or enrollment section."""
    b = report.get("backup") or {}
    if not b:
        return []
    status = b.get("status", "skipped")
    lines = ["", f"backup: {status}"]
    if status == "offered" and b.get("newly_offered"):
        lines.append("  Encrypted backups are off. Choose an off-device folder and copy both recovery keys offline first.")
        lines.append(f"  Enable:  {b.get('enable_command')}")
        lines.append(f"  Decline: {b.get('decline_command')}")
    elif status == "offered":
        lines.append("  Encrypted backups were already offered for this vault (not prompting again).")
    elif status == "refused" and b.get("error"):
        lines.append(f"  refused: {b['error']}")
    elif status == "scheduled":
        lines.append(f"  destination: {b.get('dest')}")
        fb = b.get("first_backup") or {}
        if fb:
            lines.append(f"  first backup: {fb.get('status')}")
    return lines


def render_human(report: dict[str, Any]) -> str:
    """Render the human-readable initialization report."""
    lines = [
        f"brain init (full) — client={report['client']} role={report['role']}",
        f"ok: {report['ok']}",
        "",
    ]
    lines.extend(_render_seed(report))
    # the index build, signing and search proof: the cause and the retry
    lines.extend(f"  {step}" for step in report.get("steps", [])
                 if step.startswith(("index build:", "audit chain:", "ready:")))
    import_lines = _render_import(report)
    if import_lines:
        lines.append("")
        lines.extend(import_lines)
    lines.append("")
    lines.extend(_render_overlay(report))
    key = report.get("audit_key") or {}
    if key:
        why = key.get("reason") or key.get("error") or key.get("source")
        lines.append(f"audit key: {key.get('status')}" + (f" ({why})" if why else ""))
    lines.extend(_render_tasks(report))
    lines.extend(_render_backup(report))
    return "\n".join(lines)
