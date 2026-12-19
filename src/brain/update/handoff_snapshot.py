"""Host-private I/O, handoff schema validation, and job-snapshot capture/restore for CARE-04.

Leaf module inside ``brain.update`` (imports zero sibling ``brain.update.*`` modules)
so ``rollback`` -> ``handoff_snapshot`` and ``handoff`` -> ``rollback`` stay acyclic.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import datetime
import hashlib
import json
import math
import os
from collections.abc import Sequence
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
from typing import Any, Protocol

from .. import config
from .._support.launch_jobs import inspect_mac_job, reload_and_verify_mac_job
from .._support.mount_rules import all_registered_vm_visible_roots, proven_off_all_mounts
from .._support.vault_paths import vault_slug8

HANDOFF_SCHEMA_VERSION = 1
ROLLBACK_DIRNAME = "engine-rollback"
PENDING_NAME = "job-refresh-pending.json"
HANDOFF_FILENAME = "repair-handoff.json"
LEDGER_FILENAME = "repair-handoff-ledger.json"
JOB_SNAPSHOT_DIRNAME = "job-snapshot"
JOB_SNAPSHOT_MANIFEST = "manifest.json"
DEFAULT_HANDOFF_TTL_SECONDS = 6 * 3600
MAX_HANDOFF_TTL_SECONDS = 24 * 3600
MAX_JSON_BYTES = 65536
MAX_LEDGER_ENTRIES = 256
FUTURE_SLACK = 300.0

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SLUG8_RE = re.compile(r"^[0-9a-f]{8}$")
_HANDOFF_STATES = frozenset({
    "pending", "claimed", "applied", "verified", "rolled_back", "rollback_failed", "refused", "expired",
})
_HANDOFF_KEYS = frozenset({
    "schema_version", "attempt_id", "created_at", "created_epoch", "expires_at",
    "expires_epoch", "ttl_seconds", "state", "release", "target_vault_hashes",
    "registration_fingerprints", "applied_at", "applied_epoch",
    "applied_vault_hashes", "applied_fingerprints", "outcome", "reason_code",
})
_RELEASE_KEYS = frozenset({"from_version", "to_version", "engine_sha256", "channel"})


@dataclass(frozen=True)
class JobSpec:
    """Trusted live job description resolved independently on the host."""

    vault_slug: str
    label: str
    definition_path: Path
    runner_path: Path
    definition_sha256: str
    runner_sha256: str
    fingerprint: str
    definition_mode: int = 0o644
    runner_mode: int = 0o755


class SchedulerAdapter(Protocol):
    """Host or disposable scheduler adapter for inspecting, applying, and observing jobs."""

    def inspect_job(self, vault: Path) -> tuple[str, JobSpec | None]: ...
    def is_job_current(self, vault: Path, spec: JobSpec, target_release: dict[str, Any]) -> bool: ...
    def apply_job(
        self, vault: Path, spec: JobSpec, *, target_release: dict[str, Any],
        engine_env: Path | None, brain_bin: Path | None,
    ) -> dict[str, Any]: ...
    def reload_job(self, vault: Path, item: dict[str, Any]) -> dict[str, Any]: ...
    def observe_native_run(self, vault: Path, *, after_epoch: float) -> dict[str, Any]: ...


def utc_iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def finite_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    num = float(val)
    return num if math.isfinite(num) else None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate JSON key")
    return out


def _reject_const(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def is_off_mounts(path: Path, vault: Path | None = None) -> bool:
    try:
        if path.is_symlink():
            return False
        resolved = proven_off_all_mounts(path, vault, what="handoff host path")
        roots = all_registered_vm_visible_roots(vault)
        return not any(resolved in r.parents or r in resolved.parents or resolved == r for r in roots)
    except (OSError, ValueError, config.HostPathUnsafe):
        return False


def ensure_host_dir(directory: Path, vault: Path | None = None) -> Path:
    if directory.is_symlink() or not is_off_mounts(directory, vault):
        raise OSError("refusing symlinked or mounted host directory")
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    return directory


def read_owned_regular_bytes(
    path: Path, *, max_bytes: int | None = None, vault: Path | None = None,
) -> tuple[bytes | None, int | None, str | None]:
    try:
        if path.is_symlink() or not is_off_mounts(path, vault):
            return None, None, "redirected_target"
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError:
        return None, None, "unreadable"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, None, "redirected_target"
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            return None, None, "untrusted_owner"
        if info.st_mode & 0o022:
            return None, None, "unsafe_permissions"
        if max_bytes is not None and info.st_size > max_bytes:
            return None, None, "oversized"
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read() if max_bytes is None else fh.read(max_bytes + 1)
        if max_bytes is not None and len(data) > max_bytes:
            return None, None, "oversized"
        return data, stat.S_IMODE(info.st_mode), None
    except OSError:
        return None, None, "unreadable"
    finally:
        os.close(fd)


def read_host_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    raw, _, err = read_owned_regular_bytes(path, max_bytes=MAX_JSON_BYTES)
    if err is not None or raw is None:
        return None, err
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup_pairs, parse_constant=_reject_const)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "malformed"
    return (data, None) if isinstance(data, dict) else (None, "malformed")


def write_host_bytes_atomic(path: Path, data: bytes, *, mode: int = 0o600, vault: Path | None = None) -> None:
    if path.is_symlink() or path.parent.is_symlink() or not is_off_mounts(path.parent, vault):
        raise OSError("refusing to write through redirected or mounted path")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def write_host_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_host_bytes_atomic(path, raw, mode=0o600)


def handoff_path(brainiac_home: Path) -> Path:
    return brainiac_home / HANDOFF_FILENAME


def ledger_path(brainiac_home: Path) -> Path:
    return brainiac_home / LEDGER_FILENAME


def job_snapshot_dir(brainiac_home: Path) -> Path:
    return brainiac_home / ROLLBACK_DIRNAME / JOB_SNAPSHOT_DIRNAME


def _validate_release(release: Any) -> str | None:
    if not isinstance(release, dict) or set(release.keys()) != _RELEASE_KEYS:
        return "invalid_release_schema"
    for k in ("from_version", "to_version", "channel"):
        if not isinstance(release.get(k), str) or not release[k].strip():
            return f"invalid_release_{k}"
    if not isinstance(release.get("engine_sha256"), str) or not _HEX64_RE.fullmatch(release["engine_sha256"]):
        return "invalid_release_digest"
    return None


def _validate_vault_fields(data: dict[str, Any]) -> str | None:
    targets = data.get("target_vault_hashes")
    if not isinstance(targets, list) or not targets:
        return "invalid_targets"
    if any(not isinstance(s, str) or not _SLUG8_RE.fullmatch(s) for s in targets) or len(set(targets)) != len(targets):
        return "invalid_targets"
    fps = data.get("registration_fingerprints")
    if not isinstance(fps, dict) or set(fps.keys()) != set(targets):
        return "invalid_fingerprints"
    if any(not isinstance(v, str) or not _HEX64_RE.fullmatch(v) for v in fps.values()):
        return "invalid_fingerprints"
    applied = data.get("applied_vault_hashes")
    if not isinstance(applied, list) or any(not isinstance(s, str) or s not in targets for s in applied):
        return "invalid_applied_targets"
    afps = data.get("applied_fingerprints")
    if not isinstance(afps, dict) or any(k not in applied for k in afps):
        return "invalid_applied_fingerprints"
    if any(not isinstance(v, str) or not _HEX64_RE.fullmatch(v) for v in afps.values()):
        return "invalid_applied_fingerprints"
    return None


def _validate_state_fields(data: dict[str, Any], created: float, now_ep: float) -> str | None:
    if not all(isinstance(data.get(k), str) and data[k].strip() for k in ("created_at", "expires_at", "reason_code")):
        return "invalid_metadata"
    if any(data.get(k) is not None and not isinstance(data.get(k), str) for k in ("applied_at", "outcome")):
        return "invalid_metadata"
    applied_ep, applied_list, state = data.get("applied_epoch"), data.get("applied_vault_hashes"), data["state"]
    afps = data.get("applied_fingerprints")
    if applied_ep is not None:
        num = finite_number(applied_ep)
        if num is None or num <= 0 or num > now_ep + FUTURE_SLACK:
            return "invalid_applied_epoch"
    if state == "pending" and (applied_ep is not None or data.get("applied_at") is not None or applied_list or afps):
        return "inconsistent_pending_state"
    if state == "applied":
        num = finite_number(applied_ep)
        if num is None or num < created - 1.0 or not isinstance(data.get("applied_at"), str) or not applied_list:
            return "inconsistent_applied_state"
        if not isinstance(afps, dict) or len(set(applied_list)) != len(applied_list) or set(afps.keys()) != set(applied_list):
            return "invalid_applied_targets"
    return None


def validate_handoff_record(data: Any, *, now: float | None = None) -> tuple[bool, str]:
    """Validate a host-owned handoff record against a closed allowlist (no commands or paths)."""
    if not isinstance(data, dict) or set(data.keys()) != _HANDOFF_KEYS:
        return False, "unexpected_or_missing_keys" if isinstance(data, dict) else "malformed"
    sv = data.get("schema_version")
    if isinstance(sv, bool) or sv != HANDOFF_SCHEMA_VERSION:
        return False, "unsupported_schema"
    if not isinstance(data.get("attempt_id"), str) or not _HEX32_RE.fullmatch(data["attempt_id"]):
        return False, "invalid_attempt_id"
    if not isinstance(data.get("state"), str) or data["state"] not in _HANDOFF_STATES:
        return False, "invalid_state"
    created, expires, ttl = (finite_number(data.get(k)) for k in ("created_epoch", "expires_epoch", "ttl_seconds"))
    if created is None or expires is None or ttl is None or created <= 0 or not (0 < ttl <= MAX_HANDOFF_TTL_SECONDS):
        return False, "invalid_lifetime"
    if abs(expires - (created + ttl)) > 1.0:
        return False, "inconsistent_expiry"
    now_ep = time.time() if now is None else now
    if created > now_ep + FUTURE_SLACK:
        return False, "future_timestamp"
    err = _validate_release(data.get("release")) or _validate_vault_fields(data)
    if err is None:
        err = _validate_state_fields(data, created, now_ep)
    return (False, err) if err is not None else (True, "ok")


def read_handoff(brainiac_home: Path, *, now: float | None = None) -> tuple[dict[str, Any] | None, str | None]:
    data, err = read_host_json(handoff_path(brainiac_home))
    if err is not None:
        return None, err
    ok, reason = validate_handoff_record(data, now=now)
    return (data, None) if ok else (None, reason)


def has_active_handoff(brainiac_home: Path) -> bool:
    path = handoff_path(brainiac_home)
    if not path.exists() and not path.is_symlink():
        return False
    rec, err = read_handoff(brainiac_home)
    return True if (err is not None or rec is None) else rec["state"] in ("pending", "claimed", "applied")


def read_ledger(brainiac_home: Path) -> tuple[dict[str, Any], str | None]:
    data, err = read_host_json(ledger_path(brainiac_home))
    if err == "missing":
        return {"schema_version": HANDOFF_SCHEMA_VERSION, "attempts": {}}, None
    if err is not None or data is None:
        return {}, err or "malformed"
    sv, attempts = data.get("schema_version"), data.get("attempts")
    if isinstance(sv, bool) or sv != HANDOFF_SCHEMA_VERSION or not isinstance(attempts, dict):
        return {}, "malformed"
    return data, None


def record_ledger_attempt(
    brainiac_home: Path, attempt_id: str, *, state: str, reason_code: str, now_ep: float,
) -> None:
    ledger, err = read_ledger(brainiac_home)
    if err is not None:
        raise OSError(f"cannot update corrupt handoff ledger: {err}")
    attempts: dict[str, Any] = dict(ledger.get("attempts") or {})
    raw_prior = attempts.get(attempt_id)
    prior: dict[str, Any] = raw_prior if isinstance(raw_prior, dict) else {}
    attempts[attempt_id] = {
        "state": state, "reason_code": reason_code,
        "first_seen_epoch": prior.get("first_seen_epoch", float(now_ep)),
        "updated_epoch": float(now_ep), "updated_at": utc_iso(now_ep),
    }
    if len(attempts) > MAX_LEDGER_ENTRIES:
        ordered = sorted(attempts.items(), key=lambda kv: float((kv[1] or {}).get("updated_epoch", 0.0)))
        attempts = dict(ordered[-MAX_LEDGER_ENTRIES:])
    write_host_json_atomic(ledger_path(brainiac_home), {
        "schema_version": HANDOFF_SCHEMA_VERSION, "attempts": attempts,
    })


def clear_pending_markers(brainiac_home: Path) -> None:
    (brainiac_home / PENDING_NAME).unlink(missing_ok=True)
    handoff_path(brainiac_home).unlink(missing_ok=True)


def resolve_host_vaults(brainiac_home: Path) -> tuple[dict[str, Path], dict[str, dict[str, Any]]]:
    """Independently map host vault_slug8 -> vault path from host registry."""
    from ..setup import workspaces

    reg_path = brainiac_home / "workspaces.json"
    by_slug: dict[str, Path] = {}
    meta_by_slug: dict[str, dict[str, Any]] = {}
    for entry in workspaces.list_entries(registry_path=reg_path, target="host"):
        vp = entry.get("vault_path")
        if isinstance(vp, str) and vp.strip() and Path(vp).is_dir():
            p = Path(vp).expanduser().resolve()
            slug = vault_slug8(p)
            by_slug[slug], meta_by_slug[slug] = p, entry
    if not reg_path.exists():
        env_vault = os.environ.get("BRAIN_VAULT", "").strip()
        if env_vault and Path(env_vault).is_dir():
            p = Path(env_vault).expanduser().resolve()
            by_slug.setdefault(vault_slug8(p), p)
    return by_slug, meta_by_slug


def host_control_reason(brainiac_home: Path, slug: str) -> str | None:
    """Return owner/admin halt reason from host-private control records, or None."""
    care_dir = config.app_data_base() / "autonomous-care"
    for path in (care_dir / f"control-{slug}.json", brainiac_home / "care-control.json"):
        doc, err = read_host_json(path)
        if err == "missing":
            continue
        if err is not None or doc is None:
            return "control_state_unreadable"
        st = doc.get("state")
        if doc.get("uninstalled") is True or st == "uninstalled":
            return "uninstalled_by_owner"
        if doc.get("managed_by_admin") is True or st == "managed_by_admin":
            return "managed_by_admin"
        if doc.get("paused") is True or doc.get("disabled") is True or st in ("paused", "disabled"):
            return "paused_by_owner"
    return None


def _completion_binding_mismatch(
    doc: dict[str, Any], *, expected_release: dict[str, Any] | None, attempt_id: str | None,
) -> bool:
    for key in ("trigger", "source"):
        val = doc.get(key)
        if isinstance(val, str) and val.strip().lower() in ("manual", "attended", "cli"):
            return True
    if attempt_id and doc.get("attempt_id") is not None and doc.get("attempt_id") != attempt_id:
        return True
    if expected_release:
        ver = doc.get("engine_version") if "engine_version" in doc else doc.get("version")
        expected_ver = str(expected_release.get("to_version") or "").split()[-1]
        if ver is not None and str(ver).split()[-1] != expected_ver:
            return True
        if doc.get("engine_sha256") is not None and doc.get("engine_sha256") != expected_release.get("engine_sha256"):
            return True
    return False


def observe_host_completion(
    vault: Path, *, after_epoch: float, expected_release: dict[str, Any] | None = None,
    attempt_id: str | None = None, now: float | None = None,
) -> dict[str, Any]:
    """Read ONLY off-mount host care completion receipts; never accept start-only or unrelated maintenance."""
    now_ep = time.time() if now is None else float(now)
    slug = vault_slug8(vault)
    comp_path = config.app_data_base() / "autonomous-care" / f"completion-{slug}.json"
    doc, err = read_host_json(comp_path)
    if err is not None or doc is None:
        return {"status": "pending", "epoch": None, "detail": "awaiting verified native run"}
    if _completion_binding_mismatch(doc, expected_release=expected_release, attempt_id=attempt_id):
        return {"status": "pending", "epoch": None, "detail": "unrelated maintenance evidence ignored"}
    finished_ep = finite_number(doc.get("finished_epoch"))
    started_ep = finite_number(doc.get("started_epoch"))
    if started_ep is not None and (started_ep > now_ep + FUTURE_SLACK or started_ep < after_epoch - 1.0):
        return {"status": "pending", "epoch": None, "detail": "run predates applied repair"}
    raw_status = doc.get("status")
    status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    rc = doc.get("exit_code")
    rc_int = rc if (isinstance(rc, int) and not isinstance(rc, bool)) else None
    if status in ("failed", "error") or (rc_int is not None and rc_int != 0):
        fail_ep = finished_ep if finished_ep is not None else started_ep
        if fail_ep is not None and after_epoch <= fail_ep <= now_ep + FUTURE_SLACK:
            return {"status": "failed", "epoch": fail_ep, "detail": str(doc.get("detail") or "native run failed")}
        return {"status": "pending", "epoch": None, "detail": "awaiting verified native run"}
    if finished_ep is None or not (after_epoch <= finished_ep <= now_ep + FUTURE_SLACK):
        return {"status": "pending", "epoch": None, "detail": "awaiting completed native run"}
    if started_ep is not None and finished_ep < started_ep:
        return {"status": "pending", "epoch": None, "detail": "inconsistent completion timestamps"}
    if status == "completed" and rc_int == 0:
        return {"status": "completed", "epoch": finished_ep, "detail": "host care completion verified"}
    return {"status": "pending", "epoch": None, "detail": "incomplete native run receipt"}


def inspect_native_mac_job(vault: Path, *, run: Any = None) -> tuple[str, JobSpec | None]:
    status, spec = inspect_mac_job(vault, run=run)
    if status == "installed" and spec is not None:
        return "installed", JobSpec(**spec)
    return status, None


def capture_job_snapshot(
    brainiac_home: Path,
    vaults: Sequence[str | Path],
    *,
    adapter: SchedulerAdapter | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Capture prior trusted scheduler definitions AND their executable runner bytes (all-or-nothing)."""
    snap_root = job_snapshot_dir(brainiac_home)
    manifest_path = snap_root / JOB_SNAPSHOT_MANIFEST
    entries: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    if manifest_path.is_file() and not overwrite:
        existing, err = read_host_json(manifest_path)
        if err is None and existing is not None and isinstance(existing.get("jobs"), list):
            entries = [e for e in existing["jobs"] if isinstance(e, dict)]
            seen_slugs = {str(e.get("vault_slug") or "") for e in entries if e.get("vault_slug")}
            wanted = {vault_slug8(Path(rv).expanduser().resolve()) for rv in vaults}
            if wanted <= seen_slugs:
                return existing
    ensure_host_dir(snap_root)
    if overwrite and snap_root.exists():
        shutil.rmtree(snap_root)
        ensure_host_dir(snap_root)
        entries, seen_slugs = [], set()
    existing_slugs = set(seen_slugs)
    for raw_vault in vaults:
        vault = Path(raw_vault).expanduser().resolve()
        if not vault.is_dir():
            raise OSError(f"vault directory missing during job snapshot capture: {vault}")
        status, spec = adapter.inspect_job(vault) if adapter is not None else inspect_native_mac_job(vault)
        if status != "installed" or spec is None:
            raise OSError(f"cannot capture untrusted or uninspected job ({status})")
        if spec.vault_slug in existing_slugs:
            continue
        if spec.vault_slug in seen_slugs:
            raise OSError(f"duplicate vault slug in job snapshot capture: {spec.vault_slug}")
        seen_slugs.add(spec.vault_slug)
        def_bytes, def_mode, def_err = read_owned_regular_bytes(spec.definition_path, vault=vault)
        run_bytes, run_mode, run_err = read_owned_regular_bytes(spec.runner_path, vault=vault)
        if def_err or run_err or def_bytes is None or run_bytes is None:
            raise OSError(f"cannot capture untrusted/unreadable job files ({def_err or run_err})")
        def_sha, run_sha = sha256_bytes(def_bytes), sha256_bytes(run_bytes)
        if def_sha != spec.definition_sha256 or run_sha != spec.runner_sha256:
            raise OSError("job files changed during snapshot capture")
        def_rel, run_rel = f"defs/{spec.vault_slug}.def", f"runners/{spec.vault_slug}.runner"
        write_host_bytes_atomic(snap_root / def_rel, def_bytes, mode=0o600, vault=vault)
        write_host_bytes_atomic(snap_root / run_rel, run_bytes, mode=0o600, vault=vault)
        entries.append({
            "vault_slug": spec.vault_slug, "label": spec.label, "fingerprint": spec.fingerprint,
            "definition_path": str(spec.definition_path.resolve()), "definition_file": def_rel,
            "definition_sha256": def_sha,
            "definition_mode": int(def_mode if def_mode is not None else spec.definition_mode),
            "runner_path": str(spec.runner_path.resolve()), "runner_file": run_rel,
            "runner_sha256": run_sha,
            "runner_mode": int(run_mode if run_mode is not None else spec.runner_mode),
        })
    manifest = {"schema_version": HANDOFF_SCHEMA_VERSION, "jobs": entries}
    write_host_json_atomic(manifest_path, manifest)
    return manifest


def _inside_dir(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def _safe_restore_mode(raw: Any, default: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("invalid snapshot file mode")
    mode = raw & 0o7777
    if mode & 0o6022 or (mode & 0o400) == 0:
        raise ValueError("unsafe snapshot file mode")
    return mode or default


def _restore_one_file(src_rel: Any, dst_raw: Any, expected_sha: Any, raw_mode: Any, default_mode: int, snap_root: Path) -> None:
    if not isinstance(src_rel, str) or not isinstance(dst_raw, str) or not isinstance(expected_sha, str):
        raise ValueError("invalid job snapshot entry")
    rel_p = Path(src_rel)
    if rel_p.is_absolute() or ".." in rel_p.parts or len(expected_sha) != 64:
        raise OSError("invalid job snapshot source or digest")
    dst = Path(dst_raw)
    if not dst.is_absolute() or not is_off_mounts(dst):
        raise OSError("refusing to restore job file to redirected or mounted destination")
    src = snap_root / rel_p
    if src.is_symlink() or not _inside_dir(src, snap_root):
        raise OSError("job snapshot source escapes snapshot directory")
    data, _, err = read_owned_regular_bytes(src)
    if err or data is None or sha256_bytes(data) != expected_sha:
        raise OSError(f"job snapshot integrity check failed for {src.name}")
    mode = _safe_restore_mode(raw_mode, default_mode)
    write_host_bytes_atomic(dst, data, mode=mode)
    verify, _, v_err = read_owned_regular_bytes(dst)
    if v_err or verify is None or sha256_bytes(verify) != expected_sha:
        raise OSError(f"restored file verification failed for {dst.name}")


def _check_restore_ownership(
    brainiac_home: Path, item: dict[str, Any], *, by_slug: dict[str, Path],
    meta_by_slug: dict[str, dict[str, Any]], adapter: SchedulerAdapter | None,
    expected_fingerprints: dict[str, str] | None, original_fingerprints: dict[str, str] | None,
    allow_corrupt_live: bool,
) -> tuple[str, Path | None]:
    """Verify current host ownership/registration before restoring a job snapshot entry."""
    slug = str(item.get("vault_slug") or "")
    vault = by_slug.get(slug)
    if vault is None:
        return "skip:unregistered", None
    if config.is_managed() or host_control_reason(brainiac_home, slug) is not None:
        return "skip:control_state", vault
    entry = meta_by_slug.get(slug) or {}
    if entry.get("paused") is True or entry.get("disabled") is True or entry.get("care_paused") is True:
        return "skip:paused", vault
    status, spec = adapter.inspect_job(vault) if adapter is not None else inspect_native_mac_job(vault)
    if status in ("not_installed", "paused"):
        return f"skip:{status}", vault
    if status == "redirected":
        return "fail:redirected_target", vault
    if status == "installed" and spec is not None:
        allowed_fps = {
            fp for fp in (
                item.get("fingerprint"),
                (original_fingerprints or {}).get(slug),
                (expected_fingerprints or {}).get(slug),
            )
            if isinstance(fp, str) and fp
        }
        if allowed_fps and spec.fingerprint not in allowed_fps:
            return "skip:owner_modified", vault
        return "restore", vault
    if allow_corrupt_live:
        def_raw = item.get("definition_path")
        if isinstance(def_raw, str):
            data, _, err = read_owned_regular_bytes(Path(def_raw), vault=vault)
            if err is None and data is not None:
                return "restore", vault
    return f"fail:live_status_{status}", vault


def _capture_live_file(path_raw: Any, vault: Path | None) -> tuple[bytes, int, str] | None:
    if not isinstance(path_raw, str) or not path_raw:
        return None
    data, mode, err = read_owned_regular_bytes(Path(path_raw), vault=vault)
    if err is not None or data is None or mode is None:
        return None
    return data, mode, sha256_bytes(data)


def _reload_restored_job(vault: Path, item: dict[str, Any], adapter: SchedulerAdapter | None) -> dict[str, Any]:
    if adapter is not None:
        return adapter.reload_job(vault, item)
    if sys.platform == "darwin":
        return reload_and_verify_mac_job(
            str(item["label"]), Path(str(item["definition_path"])),
            Path(str(item["runner_path"])), vault,
            expected_definition_sha256=str(item.get("definition_sha256") or ""),
            expected_runner_sha256=str(item.get("runner_sha256") or ""),
            previous_definition=item.get("_previous_definition"),
            previous_runner=item.get("_previous_runner"),
        )
    return {"ok": False, "detail": f"no native scheduler reload verifier for {sys.platform}"}


def _restore_and_reload_item(
    item: dict[str, Any], vault: Path | None, snap_root: Path,
    adapter: SchedulerAdapter | None, reload_jobs: bool,
) -> str | None:
    prev_def = _capture_live_file(item.get("definition_path"), vault) if reload_jobs else None
    prev_run = _capture_live_file(item.get("runner_path"), vault) if reload_jobs else None
    runner_written = False
    try:
        _restore_one_file(
            item.get("runner_file"), item.get("runner_path"), item.get("runner_sha256"),
            item.get("runner_mode", 0o755), 0o755, snap_root,
        )
        runner_written = True
        _restore_one_file(
            item.get("definition_file"), item.get("definition_path"), item.get("definition_sha256"),
            item.get("definition_mode", 0o644), 0o644, snap_root,
        )
    except (OSError, KeyError, TypeError, ValueError) as exc:
        if runner_written and prev_run is not None and isinstance(item.get("runner_path"), str):
            with contextlib.suppress(OSError, ValueError):
                write_host_bytes_atomic(Path(item["runner_path"]), prev_run[0], mode=prev_run[1], vault=vault)
        return str(exc)
    if not reload_jobs:
        return None
    if vault is None:
        return "cannot reload scheduler without resolved vault"
    reload_item = (
        {**item, "_previous_definition": prev_def, "_previous_runner": prev_run}
        if (prev_def is not None or prev_run is not None) else item
    )
    reloaded = _reload_restored_job(vault, reload_item, adapter)
    if isinstance(reloaded, dict) and reloaded.get("ok"):
        return None
    detail = (reloaded or {}).get("detail", "reload failed") if isinstance(reloaded, dict) else "reload failed"
    return f"scheduler reload failed: {detail}"


def missing_snapshot_slugs(brainiac_home: Path, required_slugs: set[str] | None) -> list[str]:
    """Return sorted required vault slugs absent from a valid job snapshot manifest."""
    if not required_slugs:
        return []
    manifest, err = read_host_json(job_snapshot_dir(brainiac_home) / JOB_SNAPSHOT_MANIFEST)
    if err or manifest is None or not isinstance(manifest.get("jobs"), list):
        return sorted(required_slugs)
    present = {str(item.get("vault_slug") or "") for item in manifest["jobs"] if isinstance(item, dict)}
    return sorted(s for s in required_slugs if s not in present)


def snapshot_fingerprints(brainiac_home: Path) -> dict[str, str]:
    """Return ``{vault_slug: fingerprint}`` recorded in the job snapshot manifest, if valid."""
    manifest, err = read_host_json(job_snapshot_dir(brainiac_home) / JOB_SNAPSHOT_MANIFEST)
    if err or manifest is None or not isinstance(manifest.get("jobs"), list):
        return {}
    return {
        str(item["vault_slug"]): str(item["fingerprint"])
        for item in manifest["jobs"]
        if isinstance(item, dict) and isinstance(item.get("vault_slug"), str) and isinstance(item.get("fingerprint"), str)
    }


def inspect_vault_fingerprints(
    vaults: Sequence[str | Path], *, adapter: SchedulerAdapter | None = None,
) -> dict[str, str]:
    """Return live ``{vault_slug: fingerprint}`` for inspectable installed jobs."""
    if adapter is None and sys.platform != "darwin":
        return {}
    out: dict[str, str] = {}
    for raw_v in vaults:
        vp = Path(raw_v).expanduser().resolve()
        if not vp.is_dir():
            continue
        st, spec = adapter.inspect_job(vp) if adapter is not None else inspect_native_mac_job(vp)
        if st == "installed" and spec is not None:
            out[spec.vault_slug] = spec.fingerprint
    return out


def prepare_legacy_attended_refresh(
    brainiac_home: Path, vaults: list[str], journal: dict[str, Any], *, adapter: SchedulerAdapter | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Snapshot inspectable jobs before attended refresh and return updated journal fields."""
    prior_slugs = [str(s) for s in (journal.get("attended_refresh_slugs") or []) if isinstance(s, str) and s]
    new_slugs = [vault_slug8(Path(v).expanduser().resolve()) for v in vaults]
    all_slugs = list(dict.fromkeys([*prior_slugs, *new_slugs]))
    if adapter is not None or sys.platform == "darwin":
        if missing_snapshot_slugs(brainiac_home, set(new_slugs)):
            try:
                capture_job_snapshot(brainiac_home, vaults, adapter=adapter, overwrite=False)
            except (OSError, ValueError) as exc:
                return journal, f"cannot snapshot jobs before attended refresh: {exc}"
    orig_fps = {**(journal.get("attended_original_fingerprints") or {}), **snapshot_fingerprints(brainiac_home)}
    updated = {
        **journal, "attended_refresh_attempted": True, "attended_refresh_slugs": all_slugs,
        "attended_original_fingerprints": orig_fps,
    }
    return updated, None


def _load_restore_manifest(snap_root: Path, allowed_slugs: set[str] | None) -> tuple[list[Any] | None, dict[str, Any] | None]:
    manifest_path = snap_root / JOB_SNAPSHOT_MANIFEST
    if not manifest_path.exists():
        if allowed_slugs:
            return None, {"restored": False, "jobs_restored": 0, "skipped": {},
                          "reason": f"missing job snapshot for modified vault(s): {', '.join(sorted(allowed_slugs))}"}
        return None, {"restored": True, "jobs_restored": 0, "skipped": {}, "reason": "no job snapshot"}
    manifest, err = read_host_json(manifest_path)
    if err or manifest is None or not isinstance(manifest.get("jobs"), list):
        return None, {"restored": False, "jobs_restored": 0, "reason": f"invalid job snapshot manifest ({err})"}
    if allowed_slugs:
        present = {str(item.get("vault_slug") or "") for item in manifest["jobs"] if isinstance(item, dict)}
        missing = sorted(s for s in allowed_slugs if s not in present)
        if missing:
            return None, {"restored": False, "jobs_restored": 0, "skipped": {},
                          "reason": f"missing job snapshot for modified vault(s): {', '.join(missing)}"}
    return manifest["jobs"], None


def missing_snapshot_result(missing: list[str]) -> dict[str, Any]:
    reason = f"missing job snapshot for modified vault(s): {', '.join(missing)}"
    return {"ok": False, "restored": False, "workspace": {"ok": False, "reason": "skipped"},
            "engine": {"restored": False, "reason": "skipped"},
            "jobs": {"restored": False, "jobs_restored": 0, "reason": reason}, "reason": reason}


def updated_attended_failure_journal(
    journal: dict[str, Any], ref: dict[str, Any], *, adapter: SchedulerAdapter | None = None,
) -> dict[str, Any]:
    touched = [str(r["vault"]) for r in (ref.get("vaults") or []) if isinstance(r, dict) and r.get("vault")]
    fps = {**(journal.get("attended_applied_fingerprints") or {}),
           **inspect_vault_fingerprints(touched, adapter=adapter)}
    return {**journal, "attended_applied_fingerprints": fps}


def restore_job_snapshot(
    brainiac_home: Path, *, adapter: SchedulerAdapter | None = None,
    by_slug: dict[str, Path] | None = None, meta_by_slug: dict[str, dict[str, Any]] | None = None,
    allowed_slugs: set[str] | None = None, expected_fingerprints: dict[str, str] | None = None,
    original_fingerprints: dict[str, str] | None = None, verify_ownership: bool = True,
    allow_corrupt_live: bool = False, reload_jobs: bool = True,
) -> dict[str, Any]:
    """Restore prior trusted definitions/runner bytes with ownership check and scheduler reload verification."""
    snap_root = job_snapshot_dir(brainiac_home)
    jobs, early = _load_restore_manifest(snap_root, allowed_slugs)
    if early is not None or jobs is None:
        return early or {"restored": False, "jobs_restored": 0, "reason": "invalid job snapshot manifest"}
    if by_slug is None or meta_by_slug is None:
        res_by, res_meta = resolve_host_vaults(brainiac_home)
        by_slug = res_by if by_slug is None else by_slug
        meta_by_slug = res_meta if meta_by_slug is None else meta_by_slug
    restored_count, skipped = 0, {}
    for item in jobs:
        if not isinstance(item, dict):
            return {"restored": False, "jobs_restored": restored_count, "reason": "malformed job snapshot item"}
        slug = str(item.get("vault_slug") or "")
        if allowed_slugs is not None and slug not in allowed_slugs:
            skipped[slug] = "not_applied"
            continue
        vault = by_slug.get(slug)
        if verify_ownership:
            verdict, vault = _check_restore_ownership(
                brainiac_home, item, by_slug=by_slug, meta_by_slug=meta_by_slug, adapter=adapter,
                expected_fingerprints=expected_fingerprints, original_fingerprints=original_fingerprints,
                allow_corrupt_live=allow_corrupt_live,
            )
            if verdict.startswith("skip:"):
                skipped[slug] = verdict.split(":", 1)[1]
                continue
            if verdict.startswith("fail:"):
                return {"restored": False, "jobs_restored": restored_count, "skipped": skipped,
                        "reason": verdict.split(":", 1)[1]}
        if (err_msg := _restore_and_reload_item(item, vault, snap_root, adapter, reload_jobs)) is not None:
            return {"restored": False, "jobs_restored": restored_count, "skipped": skipped, "reason": err_msg}
        restored_count += 1
    return {"restored": True, "jobs_restored": restored_count, "skipped": skipped}


def handoff_matches_journal(record: dict[str, Any], journal: dict[str, Any]) -> tuple[bool, str]:
    """Bind a handoff record's attempt_id, release identity, and target set strictly to the journal."""
    expected_aid = journal.get("handoff_attempt_id")
    if not isinstance(expected_aid, str) or not expected_aid or record.get("attempt_id") != expected_aid:
        return False, "handoff_attempt_mismatch"
    expected_rel = journal.get("handoff_release")
    if isinstance(expected_rel, dict):
        if record.get("release") != expected_rel:
            return False, "handoff_release_mismatch"
    else:
        rec_rel = record.get("release") or {}
        if journal.get("from_version") and rec_rel.get("from_version") != str(journal["from_version"]):
            return False, "handoff_release_mismatch"
        if journal.get("to_version") and str(rec_rel.get("to_version") or "").split()[-1] != str(journal["to_version"]).split()[-1]:
            return False, "handoff_release_mismatch"
    expected_targets = journal.get("handoff_target_hashes")
    if isinstance(expected_targets, list) and set(record.get("target_vault_hashes") or []) != set(expected_targets):
        return False, "handoff_targets_mismatch"
    return True, "ok"


def inspect_all_handoff_targets(
    vaults: Sequence[str | Path] | None, *, adapter: SchedulerAdapter | None,
) -> tuple[list[str], dict[str, str], list[Path], str | None]:
    """All-or-nothing inspection: never silently drops missing, uninspected, or colliding vaults."""
    if not vaults:
        return [], {}, [], "vault_list_unavailable"
    seen_paths: set[Path] = set()
    unique_vaults: list[Path] = []
    for raw_v in vaults:
        p = Path(raw_v).expanduser().resolve()
        if p not in seen_paths:
            seen_paths.add(p)
            unique_vaults.append(p)
    target_hashes: list[str] = []
    fps: dict[str, str] = {}
    for v in unique_vaults:
        if not v.is_dir():
            return [], {}, [], "vault_directory_missing"
        st, spec = adapter.inspect_job(v) if adapter is not None else inspect_native_mac_job(v)
        if st != "installed" or spec is None:
            return [], {}, [], f"inspection_{st}"
        if spec.vault_slug in fps:
            return [], {}, [], "vault_slug_collision"
        target_hashes.append(spec.vault_slug)
        fps[spec.vault_slug] = spec.fingerprint
    return target_hashes, fps, unique_vaults, None


def build_native_journal(
    journal: dict[str, Any], *, attempt_id: str, to_version: str, engine_sha: str,
    channel: str, now_ep: float, ttl: float, target_hashes: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    release = {"from_version": str(journal.get("from_version") or "unknown"),
               "to_version": str(to_version or journal.get("to_version") or "unknown"),
               "engine_sha256": engine_sha, "channel": channel}
    updated = {**journal, "phase": "pending_schedule_refresh", "handoff_mode": "native",
               "handoff_attempt_id": attempt_id, "handoff_release": release,
               "handoff_created_epoch": now_ep, "handoff_expires_epoch": now_ep + ttl,
               "handoff_target_hashes": target_hashes}
    return updated, release


def build_legacy_journal(
    journal: dict[str, Any], *, now_ep: float, ttl: float, fallback_reason: str | None,
) -> dict[str, Any]:
    return {**journal, "phase": "pending_schedule_refresh", "handoff_mode": "legacy_attended",
            "handoff_attempt_id": None, "handoff_created_epoch": now_ep,
            "handoff_expires_epoch": now_ep + ttl, "handoff_fallback_reason": fallback_reason}


def legacy_expiry_epoch(journal: dict[str, Any]) -> float:
    exp = finite_number(journal.get("handoff_expires_epoch"))
    return float(journal.get("started") or 0.0) + DEFAULT_HANDOFF_TTL_SECONDS if exp is None else exp


def finish_terminal_rollback_cleanup(brainiac_home: Path, lstate: str) -> dict[str, Any]:
    """Complete cleanup after the host ledger already recorded a terminal rollback or expiry."""
    shutil.rmtree(brainiac_home / ROLLBACK_DIRNAME, ignore_errors=True)
    clear_pending_markers(brainiac_home)
    return {
        "interrupted": True, "recovered": True, "restored": True,
        "action": "restored the previous engine",
        "reason": f"finished cleanup after ledger {lstate}",
    }


def ledger_attempt_state(brainiac_home: Path, attempt_id: str | None) -> tuple[str | None, str | None]:
    ledger, lerr = read_ledger(brainiac_home)
    if lerr is not None:
        return None, lerr
    state = ((ledger.get("attempts") or {}).get(attempt_id or "") or {}).get("state")
    return (state if isinstance(state, str) else None), None


def journal_handoff_mode(journal: dict[str, Any]) -> str:
    return str(journal.get("handoff_mode") or ("native" if journal.get("handoff_attempt_id") else "legacy_attended"))


def build_pending_handoff_payload(
    *, attempt_id: str, now_ep: float, ttl_seconds: float, release: dict[str, Any],
    target_hashes: list[str], fingerprints: dict[str, str],
) -> dict[str, Any]:
    return {
        "schema_version": HANDOFF_SCHEMA_VERSION, "attempt_id": attempt_id,
        "created_at": utc_iso(now_ep), "created_epoch": now_ep,
        "expires_at": utc_iso(now_ep + ttl_seconds), "expires_epoch": now_ep + ttl_seconds,
        "ttl_seconds": float(ttl_seconds), "state": "pending", "release": release,
        "target_vault_hashes": target_hashes, "registration_fingerprints": fingerprints,
        "applied_at": None, "applied_epoch": None, "applied_vault_hashes": [],
        "applied_fingerprints": {}, "outcome": None, "reason_code": "repair_pending",
    }


def observe_applied_targets(
    record: dict[str, Any], by_slug: dict[str, Path], *, adapter: SchedulerAdapter | None, now_ep: float,
) -> dict[str, dict[str, Any]]:
    after_ep = float(record.get("applied_epoch") or record["created_epoch"])
    obs: dict[str, dict[str, Any]] = {}
    for slug in list(record.get("applied_vault_hashes") or []):
        vault = by_slug.get(slug)
        if vault is None:
            obs[slug] = {"status": "failed", "detail": "vault no longer registered"}
        elif adapter is not None:
            observe_fn: Any = adapter.observe_native_run
            try:
                obs[slug] = observe_fn(
                    vault, after_epoch=after_ep, expected_release=record["release"],
                    attempt_id=record["attempt_id"], now=now_ep,
                )
            except TypeError:
                obs[slug] = adapter.observe_native_run(vault, after_epoch=after_ep)
        else:
            obs[slug] = observe_host_completion(
                vault, after_epoch=after_ep, expected_release=record["release"],
                attempt_id=record["attempt_id"], now=now_ep,
            )
    return obs


def finalize_rollback_result(
    brainiac_home: Path, back: dict[str, Any], *, attempt_id: str | None,
    ok_state: str, ok_reason: str, now_ep: float, trigger: str | None = None,
    observations: dict[str, Any] | None = None, cleanup_rollback: bool = False,
) -> dict[str, Any]:
    """Record ledger FIRST, then discard rollback material, then clear pending markers."""
    ok = bool(back.get("ok"))
    reason = str(back.get("reason") or "")
    if attempt_id:
        try:
            record_ledger_attempt(
                brainiac_home, attempt_id,
                state=ok_state if ok else "rollback_failed",
                reason_code=ok_reason if ok else "repair_rollback_failed",
                now_ep=now_ep,
            )
        except OSError as exc:
            ok = False
            reason = f"{reason}; {exc}" if reason else str(exc)
    if ok:
        if cleanup_rollback:
            rb_dir = brainiac_home / ROLLBACK_DIRNAME
            if (rb_dir / "journal.json").exists():
                shutil.rmtree(rb_dir, ignore_errors=True)
            else:
                shutil.rmtree(job_snapshot_dir(brainiac_home), ignore_errors=True)
        clear_pending_markers(brainiac_home)
    out: dict[str, Any] = {
        "interrupted": True, "recovered": ok, "restored": ok, "rollback": back,
        "action": "restored the previous engine" if ok else "restore failed",
    }
    if reason:
        out["reason"] = reason
    if trigger is not None:
        out["trigger"] = trigger
    if observations is not None:
        out["observations"] = observations
    return out
