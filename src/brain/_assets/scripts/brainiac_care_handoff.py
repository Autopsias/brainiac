#!/usr/bin/env python3
"""Host-owned stdlib dispatcher for pending Brainiac repair handoffs (CARE-05).

Runs outside the engine venv (imported by sibling ``brainiac-care-check.py``
using Python 3.9+ stdlib only). Bound to host-private state off all VM mounts,
enforces a strict per-attempt retry budget, strips ``BRAIN_AUTO_UPDATE``, and
falls back to the kept rollback engine copy if the upgraded runner is corrupt.
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA_VERSION = 1
MAX_JSON_BYTES = 65536
MAX_TOTAL_DISPATCHES = 6
MAX_FAILED_DISPATCHES = 2
DISPATCH_LEDGER_NAME = "repair-handoff-dispatch.json"
HANDOFF_NAME = "repair-handoff.json"


def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key in JSON object")
    return out


def _reject_json_const(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _real_key(path: str | Path) -> str:
    return unicodedata.normalize("NFC", os.path.realpath(os.path.expanduser(str(path))))


def _same_tree(a: Path, b: Path) -> bool:
    try:
        bs = b.stat()
    except OSError:
        return False
    for part in (a, *a.parents):
        with contextlib.suppress(OSError):
            if os.path.samestat(part.stat(), bs):
                return True
    return False


def _overlaps_any(candidate: Path, roots: Iterable[Path]) -> bool:
    cx = Path(_real_key(candidate))
    for root in roots:
        rx = Path(_real_key(root))
        if cx == rx or cx in rx.parents or rx in cx.parents or _same_tree(cx, rx) or _same_tree(rx, cx):
            return True
    return False


def _read_bounded_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        if path.is_symlink():
            return None, "unsafe_file"
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, ("unsafe_file" if exc.errno == getattr(errno, "ELOOP", -1) else "unreadable")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON_BYTES:
            return None, "unsafe_file"
        with os.fdopen(fd, "rb", closefd=False) as fh:
            buf = fh.read(MAX_JSON_BYTES + 1)
        if len(buf) > MAX_JSON_BYTES:
            return None, "unsafe_file"
        data = json.loads(buf.decode("utf-8"), object_pairs_hook=_no_dup_pairs, parse_constant=_reject_json_const)
        return (data, None) if isinstance(data, dict) else (None, "malformed")
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None, "malformed"
    finally:
        os.close(fd)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError("refusing symlink write")
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _verified_host_executable(path: Path | None, roots: Iterable[Path]) -> Path | None:
    if path is None:
        return None
    try:
        p = path.expanduser()
        if not p.is_absolute() or _overlaps_any(p, roots):
            return None
        p_parent_canon = p.parent.resolve(strict=True)
        if _overlaps_any(p_parent_canon, roots):
            return None
        p_parent_info = os.stat(p_parent_canon)
        canon = p.resolve(strict=True)
        if _overlaps_any(canon, roots):
            return None
        info = os.stat(canon)
        pinfo = os.stat(canon.parent)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not os.access(canon, os.X_OK):
        return None
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is not None:
        if info.st_uid not in (0, uid) or (info.st_mode & 0o022):
            return None
        if pinfo.st_uid not in (0, uid) or (pinfo.st_mode & 0o022):
            return None
        if p_parent_info.st_uid not in (0, uid) or (p_parent_info.st_mode & 0o022):
            return None
    # Keep the leaf symlink name inside its canonical parent so venv bin/python
    # symlinks preserve pyvenv.cfg lookup instead of resolving to base Python.
    return p_parent_canon / p.name


def _rollback_env_python(brainiac_home: Path, roots: Iterable[Path], py_rel: str) -> Path | None:
    """Locate the kept rollback interpreter under ``engine-rollback/`` (matching ``rollback.py``)."""
    rb_root = brainiac_home / "engine-rollback"
    if rb_root.is_symlink() or _overlaps_any(rb_root, roots):
        return None
    rb_real = Path(_real_key(rb_root))
    jdoc, jerr = _read_bounded_json(rb_root / "journal.json")
    candidates: list[Path] = []
    if jerr is None and jdoc is not None and isinstance(jdoc.get("copy"), str) and jdoc["copy"].strip():
        cp = Path(jdoc["copy"]).expanduser()
        if cp.is_absolute() and "\x00" not in str(cp) and not cp.is_symlink():
            with contextlib.suppress(ValueError):
                (Path(_real_key(cp.parent)) / cp.name).relative_to(rb_real)
                candidates.append(cp / py_rel)
    candidates.append(rb_root / "env" / py_rel)
    for cand in candidates:
        if (exe := _verified_host_executable(cand, roots)) is not None:
            return exe
    return None


def _candidate_commands(brainiac_home: Path, roots: Iterable[Path]) -> list[tuple[str, list[str]]]:
    cmds: list[tuple[str, list[str]]] = []
    bin_rel = "Scripts/brain.exe" if os.name == "nt" else "bin/brain"
    live_cand: Path | None = None
    if env_bin := os.environ.get("BRAIN_BIN", "").strip():
        live_cand = Path(env_bin)
    elif (brainiac_home / "venv" / bin_rel).exists():
        live_cand = brainiac_home / "venv" / bin_rel
    elif found := shutil.which("brain"):
        live_cand = Path(found)
    if (exe := _verified_host_executable(live_cand, roots)) is not None:
        cmds.append(("live", [str(exe), "update", "--consume-handoff", "--json"]))
    py_rel = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    rb_py = _rollback_env_python(brainiac_home, roots, py_rel)
    if rb_py is not None:
        cmds.append(("rollback_copy", [str(rb_py), "-I", "-m", "brain", "update", "--consume-handoff", "--json"]))
    return cmds


def _parse_json_stdout(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        doc = json.loads(raw, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_json_const)
        return doc if isinstance(doc, dict) else None
    except (ValueError, RecursionError):
        return None


def handoff_status(brainiac_home: Path, roots: Iterable[Path] = ()) -> dict[str, Any]:
    if not brainiac_home.is_absolute() or brainiac_home.is_symlink() or _overlaps_any(brainiac_home, roots):
        return {"pending": False, "state": "unsafe", "reason_code": "host_app_data_unsafe"}
    doc, err = _read_bounded_json(brainiac_home / HANDOFF_NAME)
    if err == "missing":
        return {"pending": False, "state": None, "reason_code": "no_handoff"}
    sv = doc.get("schema_version") if doc else None
    st = doc.get("state") if doc else None
    aid = doc.get("attempt_id") if doc else None
    active = isinstance(st, str) and st in ("pending", "claimed", "applied")
    bad_aid = (not isinstance(aid, str) or not aid.strip()) if active else (aid is not None and not isinstance(aid, str))
    if err or doc is None or isinstance(sv, bool) or sv != SCHEMA_VERSION or not isinstance(st, str) or bad_aid:
        return {"pending": True, "state": "corrupt", "reason_code": "handoff_malformed"}
    return {
        "pending": active,
        "state": st,
        "attempt_id": aid,
        "reason_code": str(doc.get("reason_code") or "repair_pending"),
    }


def _read_dispatch_counts(ledger_path: Path, aid: str) -> tuple[dict[str, Any], int, int] | None:
    ledger, lerr = _read_bounded_json(ledger_path)
    if lerr not in (None, "missing"):
        return None
    raw_attempts = (ledger or {}).get("attempts", {})
    if not isinstance(raw_attempts, dict):
        return None
    attempts_map = dict(raw_attempts)
    raw_rec = attempts_map.get(aid, {})
    if not isinstance(raw_rec, dict):
        return None
    raw_total, raw_failed = raw_rec.get("total", 0), raw_rec.get("failed", 0)
    if (isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0
            or isinstance(raw_failed, bool) or not isinstance(raw_failed, int) or raw_failed < 0):
        return None
    return attempts_map, raw_total, raw_failed


def _run_candidates(
    cmds: list[tuple[str, list[str]]], env: dict[str, str], cwd: str, runner: Callable[..., Any],
) -> tuple[str, dict[str, Any] | None, str]:
    last_err = ""
    for via, argv in cmds:
        try:
            proc = runner(argv, env=env, cwd=cwd, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            continue
        doc = _parse_json_stdout(getattr(proc, "stdout", "") or "")
        if doc is not None and "action" in doc:
            return via, doc, ""
        last_err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or f"exit {getattr(proc, 'returncode', 1)}")[-200:]
    return "", None, last_err


def dispatch_handoff(
    brainiac_home: Path,
    *,
    roots: Iterable[Path] = (),
    dry_run: bool = False,
    run: Callable[..., Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Invoke the verified host handoff consumer once under a bounded retry cap."""
    status = handoff_status(brainiac_home, roots)
    if not status.get("pending"):
        return {**status, "invoked": False, "ok": True, "action": "none"}
    if status.get("state") == "corrupt":
        return {**status, "invoked": False, "ok": False, "action": "refused"}
    if dry_run:
        return {**status, "invoked": False, "ok": True, "action": "dry_run"}

    aid = str(status.get("attempt_id") or "")
    ledger_path = brainiac_home / DISPATCH_LEDGER_NAME
    counts = _read_dispatch_counts(ledger_path, aid)
    if counts is None:
        return {**status, "invoked": False, "ok": False, "action": "refused", "reason_code": "dispatch_ledger_corrupt"}
    attempts_map, total, failed = counts
    if total >= MAX_TOTAL_DISPATCHES or failed >= MAX_FAILED_DISPATCHES:
        return {**status, "invoked": False, "ok": False, "action": "retry_budget_exhausted", "reason_code": "retry_budget_exhausted", "attempts": total}

    cmds = _candidate_commands(brainiac_home, roots)
    if not cmds:
        return {**status, "invoked": False, "ok": False, "action": "no_verified_engine", "reason_code": "install_identity_mismatch"}

    env = {k: v for k, v in os.environ.items() if k != "BRAIN_AUTO_UPDATE"}
    env["BRAINIAC_HOME"] = str(brainiac_home)
    runner = run or (lambda argv, **kw: subprocess.run(argv, capture_output=True, text=True, check=False, **kw))
    now_ep = time.time() if now is None else float(now)
    chosen_via, parsed, last_err = _run_candidates(cmds, env, str(brainiac_home), runner)

    total += 1
    if parsed is None:
        failed += 1
        attempts_map[aid] = {"total": total, "failed": failed, "last_epoch": now_ep, "last_error": last_err}
        _write_json_atomic(ledger_path, {"schema_version": SCHEMA_VERSION, "attempts": attempts_map})
        return {
            **status, "invoked": True, "ok": False, "action": "dispatch_failed",
            "reason_code": "runner_unavailable", "detail": last_err, "attempts": total,
        }

    ok = bool(parsed.get("ok"))
    action = str(parsed.get("action") or "")
    if not ok and action not in ("rolled_back", "refused"):
        failed += 1
    attempts_map[aid] = {"total": total, "failed": failed, "last_epoch": now_ep, "last_action": action, "via": chosen_via}
    _write_json_atomic(ledger_path, {"schema_version": SCHEMA_VERSION, "attempts": attempts_map})
    post = handoff_status(brainiac_home, roots)
    return {
        **post, "invoked": True, "via": chosen_via, "ok": ok, "action": action,
        "reason_code": str(parsed.get("reason_code") or post.get("reason_code") or ""),
        "attempts": total, "consumer_result": parsed,
    }
