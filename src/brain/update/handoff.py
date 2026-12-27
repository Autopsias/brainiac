"""Host-owned scheduled-job repair handoff with bounded lifetime and rollback retention (CARE-04).

Acyclic module order: ``transaction`` -> ``handoff`` -> ``rollback`` -> ``handoff_snapshot``.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Generator

from .. import config
from .._support.launch_jobs import reload_and_verify_mac_job
from .._support.vault_paths import vault_slug8
from ..lock import WriterLockBusy, vault_writer_lock, writer_lock
from . import rollback
from .handoff_snapshot import (
    DEFAULT_HANDOFF_TTL_SECONDS as DEFAULT_HANDOFF_TTL_SECONDS,
    HANDOFF_FILENAME as HANDOFF_FILENAME,
    HANDOFF_SCHEMA_VERSION as HANDOFF_SCHEMA_VERSION,
    JOB_SNAPSHOT_DIRNAME as JOB_SNAPSHOT_DIRNAME,
    JOB_SNAPSHOT_MANIFEST as JOB_SNAPSHOT_MANIFEST,
    JobSpec as JobSpec,
    LEDGER_FILENAME as LEDGER_FILENAME,
    MAX_HANDOFF_TTL_SECONDS as MAX_HANDOFF_TTL_SECONDS,
    PENDING_NAME,
    SchedulerAdapter as SchedulerAdapter,
    build_pending_handoff_payload,
    capture_job_snapshot as capture_job_snapshot,
    clear_pending_markers,
    ensure_host_dir,
    finalize_rollback_result,
    handoff_matches_journal,
    handoff_path as handoff_path,
    has_active_handoff as has_active_handoff,
    host_control_reason,
    inspect_all_handoff_targets,
    inspect_native_mac_job,
    is_off_mounts,
    job_snapshot_dir as job_snapshot_dir,
    ledger_path as ledger_path,
    observe_applied_targets,
    observe_host_completion,
    read_handoff as read_handoff,
    read_ledger,
    record_ledger_attempt,
    resolve_host_vaults,
    restore_job_snapshot as restore_job_snapshot,
    utc_iso,
    validate_handoff_record as validate_handoff_record,
    write_host_json_atomic,
)
from .host_lock import UPDATE_LOCK_FILENAME
from .scheduled import engine_release_digest

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _run_subprocess(cmd: list[str], *, env: dict[str, str] | None = None, cwd: str | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


class HostSchedulerAdapter:
    """Default host scheduler adapter using native job inspection and registrar."""

    def __init__(self, brainiac_home: Path, run: Callable[..., Any] | None = None):
        self.brainiac_home = brainiac_home
        self._custom_run = run
        self.run = run or _run_subprocess

    def inspect_job(self, vault: Path) -> tuple[str, JobSpec | None]:
        if sys.platform == "darwin":
            return inspect_native_mac_job(vault, run=self._custom_run)
        if sys.platform.startswith("linux"):
            from .._support.scheduler_adapters import inspect_linux_job
            st, spec = inspect_linux_job(vault, run=self._custom_run)
            return (st, JobSpec(**spec)) if (st == "installed" and spec is not None) else (st, None)
        if sys.platform == "win32":
            from .._support.scheduler_adapters import inspect_windows_job
            st, spec = inspect_windows_job(vault, run=self._custom_run)
            return (st, JobSpec(**spec)) if (st == "installed" and spec is not None) else (st, None)
        inst = rollback.job_installed(str(vault))
        if inst is False:
            return "not_installed", None
        return ("unknown", None) if inst is None else ("installed", None)

    def is_job_current(self, vault: Path, spec: JobSpec, target_release: dict[str, Any]) -> bool:
        if sys.platform == "darwin":
            from .._support.launch_jobs import hourly_job_current
            expected_script: Path | None = None
            if target_release.get("channel") == rollback.CHANNEL_VENV_WHEEL:
                scripts = list((self.brainiac_home / "venv").glob("lib/python*/site-packages/brain/_assets/scripts/brain-brief.sh"))
                if len(scripts) != 1:
                    return False
                expected_script = scripts[0]
            return hourly_job_current(str(vault), self.brainiac_home, expected_script=expected_script)
        return False

    def apply_job(
        self, vault: Path, spec: JobSpec, *, target_release: dict[str, Any],
        engine_env: Path | None, brain_bin: Path | None,
    ) -> dict[str, Any]:
        env = {k: v for k, v in os.environ.items() if k not in rollback._KEPT_BY_INSTALLER and k != "BRAIN_AUTO_UPDATE"}
        for k, v in rollback._plist_carried_env(str(vault)).items():
            env.setdefault(k, v)
        env["BRAIN_VAULT"] = str(vault)
        env["BRAIN_CARE_REPAIR"] = "1"
        if brain_bin:
            env["BRAIN_BIN"] = str(brain_bin)
        py_bin = rollback._env_python(engine_env) if engine_env else Path(sys.executable)
        flags = ["-I", "-c", rollback._REGISTER] if engine_env else ["-E", "-P", "-c", rollback._REGISTER]
        proc = self.run([str(py_bin), *flags], env=env, cwd=str(self.brainiac_home), timeout=600)
        report = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
        applied = report.get("apply_result")
        ok = isinstance(applied, dict) and applied.get("exit_code") == 0 and report.get("registered_after_apply") is True
        return {"ok": ok, "detail": "" if ok else str(report.get("error") or proc.stderr[-300:])}

    def reload_job(self, vault: Path, item: dict[str, Any]) -> dict[str, Any]:
        if sys.platform == "darwin":
            return reload_and_verify_mac_job(
                str(item["label"]), Path(str(item["definition_path"])),
                Path(str(item["runner_path"])), vault,
                expected_definition_sha256=str(item.get("definition_sha256") or ""),
                expected_runner_sha256=str(item.get("runner_sha256") or ""),
                previous_definition=item.get("_previous_definition"),
                previous_runner=item.get("_previous_runner"),
                run=self._custom_run,
            )
        if sys.platform.startswith("linux"):
            from .._support.scheduler_adapters import reload_linux_job
            return reload_linux_job(
                str(item["label"]), Path(str(item["definition_path"])), Path(str(item["runner_path"])), vault,
                expected_definition_sha256=str(item.get("definition_sha256") or ""),
                expected_runner_sha256=str(item.get("runner_sha256") or ""),
                run=self._custom_run,
            )
        if sys.platform == "win32":
            from .._support.scheduler_adapters import reload_windows_job
            return reload_windows_job(
                str(item["label"]), Path(str(item["definition_path"])), vault,
                expected_definition_sha256=str(item.get("definition_sha256") or ""),
                run=self._custom_run,
            )
        return {"ok": False, "detail": f"no native scheduler reload verifier for {sys.platform}"}

    def observe_native_run(
        self, vault: Path, *, after_epoch: float, expected_release: dict[str, Any] | None = None,
        attempt_id: str | None = None, now: float | None = None,
    ) -> dict[str, Any]:
        return observe_host_completion(
            vault, after_epoch=after_epoch, expected_release=expected_release, attempt_id=attempt_id, now=now)


@contextlib.contextmanager
def acquire_handoff_locks(
    brainiac_home: Path, vaults: list[Path], *, timeout: float = 30.0,
) -> Generator[None]:
    """Wait without deadlock until BOTH update.lock and every target vault's maintenance lock are free."""
    ensure_host_dir(brainiac_home)
    sorted_vaults = sorted({Path(v).expanduser().resolve() for v in vaults}, key=vault_slug8)
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(writer_lock(
                    brainiac_home / UPDATE_LOCK_FILENAME, verb="repair-handoff",
                    timeout=min(remaining, 0.25) if sorted_vaults else remaining,
                ))
                for v in sorted_vaults:
                    stack.enter_context(vault_writer_lock(v, verb="repair-handoff", timeout=0.0))
            except WriterLockBusy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05 + random.uniform(0.0, 0.05))
                continue
            yield
            return


def create_handoff(
    brainiac_home: Path, *, from_version: str, to_version: str, engine_sha256: str,
    channel: str, vaults: list[str | Path], adapter: SchedulerAdapter | None = None,
    ttl_seconds: float = DEFAULT_HANDOFF_TTL_SECONDS, now: float | None = None,
) -> dict[str, Any]:
    """Create a host-owned, command-free, path-free repair handoff record (all-or-nothing)."""
    if not _HEX64_RE.fullmatch(engine_sha256 or ""):
        raise ValueError("verified 64-hex engine_sha256 is required")
    if not (0 < ttl_seconds <= MAX_HANDOFF_TTL_SECONDS):
        raise ValueError("ttl_seconds out of bounds")
    ensure_host_dir(brainiac_home)
    active_adapter = adapter or HostSchedulerAdapter(brainiac_home)
    now_ep = time.time() if now is None else float(now)
    target_hashes, fingerprints, resolved_vaults, insp_err = inspect_all_handoff_targets(vaults, adapter=active_adapter)
    if insp_err is not None or not target_hashes:
        raise ValueError(f"cannot create handoff ({insp_err or 'no_targets'})")
    capture_job_snapshot(brainiac_home, resolved_vaults, adapter=active_adapter, overwrite=False)
    release = {
        "from_version": str(from_version), "to_version": str(to_version),
        "engine_sha256": engine_sha256, "channel": str(channel),
    }
    record = build_pending_handoff_payload(
        attempt_id=secrets.token_hex(16), now_ep=now_ep, ttl_seconds=ttl_seconds,
        release=release, target_hashes=target_hashes, fingerprints=fingerprints,
    )
    write_host_json_atomic(brainiac_home / PENDING_NAME, {
        "version": str(to_version), "attempt_id": record["attempt_id"], "vault_hashes": target_hashes,
    })
    write_host_json_atomic(handoff_path(brainiac_home), record)
    return record


def _default_live_installation(brainiac_home: Path) -> dict[str, Any]:
    from ..doctor import detect_install_channel

    legacy_bin = brainiac_home / "venv" / ("Scripts/brain.exe" if os.name == "nt" else "bin/brain")
    which_brain = shutil.which("brain")
    brain_bin = legacy_bin if legacy_bin.is_file() else (Path(which_brain) if which_brain else None)
    channel = detect_install_channel(brain_bin) if brain_bin else "unknown"
    try:
        env_dir = rollback.engine_env_dir(channel, brainiac_home, _run_subprocess)
    except rollback.EnvUnknown:
        env_dir = None
    version = None
    if brain_bin and brain_bin.exists():
        try:
            proc = _run_subprocess([str(brain_bin), "--version"])
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and getattr(proc, "returncode", 1) == 0:
            txt = (proc.stdout or proc.stderr or "").strip()
            version = (txt.split() or [None])[-1]
    return {
        "version": version, "engine_sha256": engine_release_digest(env_dir, brain_bin),
        "env_dir": env_dir, "brain_bin": brain_bin, "channel": channel,
    }


def _check_consent_and_targets(
    brainiac_home: Path, record: dict[str, Any], by_slug: dict[str, Path],
    meta_by_slug: dict[str, dict[str, Any]], adapter: SchedulerAdapter,
) -> tuple[list[tuple[Path, JobSpec]] | None, str]:
    if config.is_managed():
        return None, "managed_by_admin"
    if os.environ.get("BRAIN_NO_AUTO_UPDATE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return None, "paused_by_owner"
    resolved: list[tuple[Path, JobSpec]] = []
    status_map = {"not_installed": "uninstalled_by_owner", "paused": "paused_by_owner", "redirected": "redirected_target"}
    for slug in record["target_vault_hashes"]:
        if (ctrl := host_control_reason(brainiac_home, slug)) is not None:
            return None, ctrl
        vault = by_slug.get(slug)
        if vault is None:
            return None, "uninstalled_by_owner"
        entry = meta_by_slug.get(slug) or {}
        if entry.get("paused") is True or entry.get("disabled") is True or entry.get("care_paused") is True:
            return None, "paused_by_owner"
        status, spec = adapter.inspect_job(vault)
        if status != "installed" or spec is None:
            return None, status_map.get(status, "scheduler_unknown")
        if spec.fingerprint != record["registration_fingerprints"][slug]:
            return None, "registration_changed"
        resolved.append((vault, spec))
    return resolved, "ok"


def _check_live_identity(record: dict[str, Any], live: dict[str, Any]) -> str | None:
    rel = record["release"]
    live_ver = str(live.get("version") or "").split()[-1] if live.get("version") else ""
    if not live_ver or live_ver != str(rel["to_version"]).split()[-1]:
        return "install_identity_mismatch"
    if not live.get("engine_sha256") or live["engine_sha256"] != rel["engine_sha256"]:
        return "install_identity_mismatch"
    return None


def _finish_rollback_ledger(
    brainiac_home: Path, attempt_id: str, back: dict[str, Any], *,
    ok_state: str, ok_reason: str, now_ep: float,
) -> bool:
    out = finalize_rollback_result(
        brainiac_home, back, attempt_id=attempt_id,
        ok_state=ok_state, ok_reason=ok_reason, now_ep=now_ep, cleanup_rollback=True,
    )
    return bool(out["recovered"])


def _finalize_or_rollback_applied(
    brainiac_home: Path, record: dict[str, Any], by_slug: dict[str, Path],
    meta_by_slug: dict[str, dict[str, Any]], adapter: SchedulerAdapter, *, now_ep: float,
) -> dict[str, Any]:
    applied_slugs = list(record.get("applied_vault_hashes") or [])
    statuses = observe_applied_targets(record, by_slug, adapter=adapter, now_ep=now_ep)
    any_failed = any(s["status"] == "failed" for s in statuses.values())
    if not any_failed and applied_slugs and all(s["status"] == "completed" for s in statuses.values()):
        ws_err = rollback.commit_verified_update(
            brainiac_home, attempt_id=record["attempt_id"], reason_code="repair_applied", now_ep=now_ep)
        if ws_err is not None:
            return {"action": "commit_failed", "ok": False, "reason_code": "workspace_commit_failed",
                    "detail": ws_err, "observations": statuses}
        return {"action": "verified", "ok": True, "reason_code": "repair_applied", "observations": statuses}
    if any_failed or now_ep > float(record["expires_epoch"]):
        back = rollback.rollback_pending_update(
            brainiac_home, include_jobs=True, adapter=adapter, by_slug=by_slug, meta_by_slug=meta_by_slug,
            allowed_slugs=set(applied_slugs), expected_fingerprints=record.get("applied_fingerprints") or {},
            original_fingerprints=record.get("registration_fingerprints") or {}, allow_corrupt_live=False,
            discard_on_ok=False,
        )
        ok = _finish_rollback_ledger(
            brainiac_home, record["attempt_id"], back,
            ok_state="rolled_back", ok_reason="repair_rolled_back", now_ep=now_ep,
        )
        return {
            "action": "rolled_back" if ok else "rollback_failed", "ok": False,
            "reason_code": "repair_rolled_back" if ok else "repair_rollback_failed",
            "trigger": "native_run_failed" if any_failed else "handoff_expired",
            "rollback": back, "observations": statuses,
        }
    return {"action": "awaiting_native_run", "ok": True, "reason_code": "repair_pending", "observations": statuses}


def _apply_claimed_handoff(
    brainiac_home: Path, record: dict[str, Any], targets: list[tuple[Path, JobSpec]],
    by_slug: dict[str, Path], meta_by_slug: dict[str, dict[str, Any]],
    live: dict[str, Any], adapter: SchedulerAdapter, *, now_ep: float,
) -> dict[str, Any]:
    attempt_id = record["attempt_id"]
    claimed = {**record, "state": "claimed", "reason_code": "repair_pending"}
    record_ledger_attempt(brainiac_home, attempt_id, state="claimed", reason_code="repair_pending", now_ep=now_ep)
    write_host_json_atomic(handoff_path(brainiac_home), claimed)
    capture_job_snapshot(brainiac_home, [v for v, _ in targets], adapter=adapter, overwrite=False)
    applied_slugs: list[str] = []
    applied_fps: dict[str, str] = {}
    untouched_slugs: list[str] = []
    attempted_slugs: set[str] = set()
    for vault, spec in targets:
        if adapter.is_job_current(vault, spec, record["release"]):
            untouched_slugs.append(spec.vault_slug)
            continue
        attempted_slugs.add(spec.vault_slug)
        try:
            res = adapter.apply_job(
                vault, spec, target_release=record["release"],
                engine_env=live.get("env_dir"), brain_bin=live.get("brain_bin"),
            )
            ok = bool(isinstance(res, dict) and res.get("ok"))
        except Exception as exc:  # noqa: BLE001 — any failure triggers atomic rollback
            res, ok = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}, False
        post_spec: JobSpec | None = None
        if ok:
            post_st, post_spec = adapter.inspect_job(vault)
            if post_st != "installed" or post_spec is None:
                res, ok = {"ok": False, "detail": f"post-apply inspection failed ({post_st})"}, False
        if not ok or post_spec is None:
            rollback_fps = dict(applied_fps)
            cur_st, cur_spec = adapter.inspect_job(vault)
            if cur_st == "installed" and cur_spec is not None:
                rollback_fps[spec.vault_slug] = cur_spec.fingerprint
            back = rollback.rollback_pending_update(
                brainiac_home, include_jobs=True, adapter=adapter, by_slug=by_slug, meta_by_slug=meta_by_slug,
                allowed_slugs=attempted_slugs, expected_fingerprints=rollback_fps,
                original_fingerprints=record.get("registration_fingerprints") or {}, allow_corrupt_live=True,
                discard_on_ok=False,
            )
            rb_ok = _finish_rollback_ledger(
                brainiac_home, attempt_id, back,
                ok_state="rolled_back", ok_reason="repair_rolled_back", now_ep=now_ep,
            )
            return {
                "action": "rolled_back" if rb_ok else "rollback_failed", "ok": False,
                "reason_code": "repair_rolled_back" if rb_ok else "repair_rollback_failed",
                "detail": str((res or {}).get("detail") or "scheduler apply failed"), "rollback": back,
            }
        applied_slugs.append(spec.vault_slug)
        applied_fps[spec.vault_slug] = post_spec.fingerprint
        claimed = {**claimed, "applied_vault_hashes": list(applied_slugs), "applied_fingerprints": dict(applied_fps)}
        write_host_json_atomic(handoff_path(brainiac_home), claimed)
    if not applied_slugs:
        ws_err = rollback.commit_verified_update(
            brainiac_home, attempt_id=attempt_id, reason_code="job_healthy", now_ep=now_ep)
        if ws_err is not None:
            return {"action": "commit_failed", "ok": False, "reason_code": "workspace_commit_failed", "detail": ws_err}
        return {"action": "untouched", "ok": True, "reason_code": "job_healthy", "untouched": untouched_slugs}
    done = {
        **claimed, "state": "applied", "applied_at": utc_iso(now_ep), "applied_epoch": now_ep,
        "applied_vault_hashes": applied_slugs, "applied_fingerprints": applied_fps,
        "outcome": "applied", "reason_code": "repair_pending",
    }
    record_ledger_attempt(brainiac_home, attempt_id, state="applied", reason_code="repair_pending", now_ep=now_ep)
    write_host_json_atomic(handoff_path(brainiac_home), done)
    return {"action": "applied", "ok": True, "reason_code": "repair_pending", "applied": applied_slugs, "untouched": untouched_slugs}


def _handle_pending_handoff(
    brainiac_home: Path, record: dict[str, Any], ledger: dict[str, Any],
    *, by_slug: dict[str, Path], meta_by_slug: dict[str, dict[str, Any]],
    adapter: SchedulerAdapter, live_resolver: Callable[[Path], dict[str, Any]], now_ep: float,
) -> dict[str, Any]:
    attempt_id = record["attempt_id"]
    if attempt_id in (ledger.get("attempts") or {}):
        return {"action": "refused", "ok": False, "reason_code": "replay_rejected"}
    if now_ep > float(record["expires_epoch"]):
        # Pending handoff never touched any scheduled job: NEVER overwrite/recreate jobs.
        back = rollback.rollback_pending_update(brainiac_home, include_jobs=False, discard_on_ok=False)
        _finish_rollback_ledger(
            brainiac_home, attempt_id, back,
            ok_state="expired", ok_reason="handoff_expired", now_ep=now_ep,
        )
        return {"action": "refused", "ok": False, "reason_code": "handoff_expired", "rollback": back}
    live = live_resolver(brainiac_home)
    if (id_err := _check_live_identity(record, live)) is not None:
        record_ledger_attempt(brainiac_home, attempt_id, state="refused", reason_code=id_err, now_ep=now_ep)
        return {"action": "refused", "ok": False, "reason_code": id_err}
    targets, c_reason = _check_consent_and_targets(brainiac_home, record, by_slug, meta_by_slug, adapter)
    if targets is None:
        record_ledger_attempt(brainiac_home, attempt_id, state="refused", reason_code=c_reason, now_ep=now_ep)
        return {"action": "refused", "ok": False, "reason_code": c_reason}
    return _apply_claimed_handoff(
        brainiac_home, record, targets, by_slug, meta_by_slug, live, adapter, now_ep=now_ep)


def _finish_verified_commit(
    brainiac_home: Path, journal: dict[str, Any] | None, attempt_id: str, now_ep: float,
) -> dict[str, Any]:
    ws_err = rollback.commit_verified_update(brainiac_home, journal=journal, attempt_id=attempt_id, now_ep=now_ep)
    if ws_err is not None:
        return {"action": "commit_failed", "ok": False, "reason_code": "workspace_commit_failed", "detail": ws_err}
    return {"action": "verified", "ok": True, "reason_code": "repair_applied"}


def _check_journal_and_terminal(
    brainiac_home: Path, record: dict[str, Any], ledger: dict[str, Any], now_ep: float,
) -> dict[str, Any] | None:
    aid = record["attempt_id"]
    lstate = ((ledger.get("attempts") or {}).get(aid) or {}).get("state")
    journal = rollback.read_journal(brainiac_home)
    if journal and journal.get("phase") == "verified" and journal.get("handoff_attempt_id") == aid:
        return _finish_verified_commit(brainiac_home, journal, aid, now_ep)
    if journal and journal.get("phase") == "pending_schedule_refresh":
        jmode = journal.get("handoff_mode") or ("native" if journal.get("handoff_attempt_id") else "legacy_attended")
        if jmode != "native":
            return {"action": "refused", "ok": False, "reason_code": "handoff_mode_mismatch"}
        matched, mismatch_reason = handoff_matches_journal(record, journal)
        if not matched:
            return {"action": "refused", "ok": False, "reason_code": mismatch_reason}
        if lstate == "verified":
            return _finish_verified_commit(brainiac_home, journal, aid, now_ep)
        if lstate in ("rolled_back", "expired"):
            rollback.discard(brainiac_home)
            clear_pending_markers(brainiac_home)
            return {"action": "refused", "ok": False, "reason_code": "replay_rejected"}
    elif record["state"] in ("applied", "claimed") and not rollback.journal_present(brainiac_home):
        if lstate == "verified":
            return _finish_verified_commit(brainiac_home, journal, aid, now_ep)
        if lstate in ("rolled_back", "expired"):
            clear_pending_markers(brainiac_home)
            return {"action": "refused", "ok": False, "reason_code": "replay_rejected"}
    if journal and journal.get("env_restored") is True:
        return {"action": "refused", "ok": False, "reason_code": "rollback_in_progress"}
    return None


def _consume_under_locks(
    brainiac_home: Path, *, by_slug: dict[str, Path], meta_by_slug: dict[str, dict[str, Any]],
    adapter: SchedulerAdapter, live_resolver: Callable[[Path], dict[str, Any]], now_ep: float,
) -> dict[str, Any]:
    record, err = read_handoff(brainiac_home, now=now_ep)
    if err == "missing":
        return {"action": "none", "ok": True, "reason_code": "no_handoff"}
    if err is not None or record is None:
        return {"action": "refused", "ok": False, "reason_code": err or "malformed"}
    ledger, lerr = read_ledger(brainiac_home)
    if lerr is not None:
        return {"action": "refused", "ok": False, "reason_code": "ledger_corrupt"}
    if (early := _check_journal_and_terminal(brainiac_home, record, ledger, now_ep)) is not None:
        return early
    state = record["state"]
    if state == "applied":
        return _finalize_or_rollback_applied(
            brainiac_home, record, by_slug, meta_by_slug, adapter, now_ep=now_ep)
    if state == "claimed":
        back = rollback.rollback_pending_update(
            brainiac_home, include_jobs=True, adapter=adapter, by_slug=by_slug, meta_by_slug=meta_by_slug,
            allowed_slugs=set(record["target_vault_hashes"]),
            expected_fingerprints=record.get("applied_fingerprints") or {},
            original_fingerprints=record.get("registration_fingerprints") or {}, allow_corrupt_live=True,
            discard_on_ok=False,
        )
        ok = _finish_rollback_ledger(
            brainiac_home, record["attempt_id"], back,
            ok_state="rolled_back", ok_reason="repair_rolled_back", now_ep=now_ep,
        )
        return {
            "action": "rolled_back" if ok else "rollback_failed", "ok": False,
            "reason_code": "repair_rolled_back" if ok else "repair_rollback_failed",
            "trigger": "interrupted_consumer", "rollback": back,
        }
    if state != "pending":
        return {"action": "noop", "ok": True, "reason_code": str(record.get("reason_code") or state)}
    return _handle_pending_handoff(
        brainiac_home, record, ledger, by_slug=by_slug, meta_by_slug=meta_by_slug,
        adapter=adapter, live_resolver=live_resolver, now_ep=now_ep,
    )


def consume_handoff(
    brainiac_home: Path, *, adapter: SchedulerAdapter | None = None,
    resolve_live_installation: Callable[[Path], dict[str, Any]] | None = None,
    resolve_vaults: Callable[[Path], tuple[dict[str, Path], dict[str, dict[str, Any]]]] | None = None,
    lock_timeout: float = 30.0, now: float | None = None,
) -> dict[str, Any]:
    """Consume a host-owned repair handoff under both update and maintenance locks."""
    now_ep = time.time() if now is None else float(now)
    if not is_off_mounts(brainiac_home):
        return {"action": "refused", "ok": False, "reason_code": "redirected_target"}
    vault_resolver = resolve_vaults or resolve_host_vaults
    active_adapter = adapter or HostSchedulerAdapter(brainiac_home)
    live_resolver = resolve_live_installation or _default_live_installation
    deadline = time.monotonic() + max(0.0, lock_timeout)
    while True:
        by_slug, _ = vault_resolver(brainiac_home)
        pre_rec, pre_err = read_handoff(brainiac_home, now=now_ep)
        if pre_err == "missing":
            return {"action": "none", "ok": True, "reason_code": "no_handoff"}
        if pre_err is not None or pre_rec is None:
            return {"action": "refused", "ok": False, "reason_code": pre_err or "malformed"}
        lock_vaults = sorted({by_slug[s] for s in pre_rec["target_vault_hashes"] if s in by_slug}, key=vault_slug8)
        remaining = max(0.0, deadline - time.monotonic())
        try:
            with acquire_handoff_locks(brainiac_home, lock_vaults, timeout=remaining):
                by_slug, meta_by_slug = vault_resolver(brainiac_home)
                cur_rec, cur_err = read_handoff(brainiac_home, now=now_ep)
                if cur_err is None and cur_rec is not None:
                    needed = {by_slug[s] for s in cur_rec["target_vault_hashes"] if s in by_slug}
                    if not needed.issubset(set(lock_vaults)):
                        if time.monotonic() < deadline:
                            continue
                        return {"action": "deferred", "ok": False, "reason_code": "locks_busy", "detail": "handoff targets changed"}
                return _consume_under_locks(
                    brainiac_home, by_slug=by_slug, meta_by_slug=meta_by_slug,
                    adapter=active_adapter, live_resolver=live_resolver, now_ep=now_ep,
                )
        except WriterLockBusy as exc:
            return {"action": "deferred", "ok": False, "reason_code": "locks_busy", "detail": str(exc)}


def confirm_or_rollback_pending(
    brainiac_home: Path, *, adapter: SchedulerAdapter | None = None,
    resolve_vaults: Callable[[Path], tuple[dict[str, Path], dict[str, dict[str, Any]]]] | None = None,
    lock_timeout: float = 30.0, now: float | None = None,
) -> dict[str, Any]:
    """Check whether an applied handoff completed a verified native run, or roll back on failure."""
    return consume_handoff(
        brainiac_home, adapter=adapter, resolve_vaults=resolve_vaults,
        lock_timeout=lock_timeout, now=now,
    )


def reconcile_pending_refresh(
    brainiac_home: Path, journal: dict[str, Any], *, adapter: SchedulerAdapter | None = None,
    resolve_vaults: Callable[[Path], tuple[dict[str, Path], dict[str, dict[str, Any]]]] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Delegate directly to ``rollback.reconcile_pending_refresh`` (single reconciliation source)."""
    return rollback.reconcile_pending_refresh(
        brainiac_home, journal, adapter=adapter, resolve_vaults=resolve_vaults, now=now,
    )
