"""Keep a usable engine across an update (CARE-08, ADR-0005 Ruling 6).

Before an install, copy the engine's whole environment aside, so the previous
version can come back without a network. After the install, ask the engine on
disk to do a known read. When the install fails, or the new engine cannot do
the read the old one did, put the copy back. A journal on disk lets the next
update run finish a switch that a crash or a kill cut short.
"""
from __future__ import annotations

from contextvars import ContextVar
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import _rollback_compat as _rc, scheduled
from ._recovery_files import drop_aside, put_in_place, replace_file
from ..doctor import CHANNEL_PIPX, CHANNEL_PYPI_UV, CHANNEL_VENV_WHEEL

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

full_update = ContextVar('full_update', default=False)

ROLLBACK_DIRNAME = "engine-rollback"
JOURNAL_NAME = "journal.json"
JOURNAL_SCHEMA = "brain-rollback-journal-v1"
PROBE_TIMEOUT_S = 600  # a cold model load on a slow disk
DIST_NAME = "brainiac-cli"
# Python writes each bytecode cache as <name>.pyc.<number> and renames it into
# place; a running engine can rename one between copytree's listing and its
# copy, which failed the 0.25.7 deploy ("nothing installed"). Restore
# regenerates bytecode, so the copy never needs these.
_BYTECODE_TEMP = re.compile(r".+\.pyc\.\d+")


def _skip_bytecode_temps(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if _BYTECODE_TEMP.fullmatch(n)}


def rollback_dir(brainiac_home: Path) -> Path:
    return brainiac_home / ROLLBACK_DIRNAME


def _out(proc: Any) -> str:
    return (getattr(proc, "stdout", "") or "").strip()


class EnvUnknown(OSError):
    """A channel that has an environment of its own, but it could not be found.
    The caller installs nothing: an install without a kept copy has no way back."""


def engine_env_dir(channel: str, brainiac_home: Path, run: Runner) -> Optional[Path]:
    """The environment that holds the engine, or None when the channel has
    none of its own (pip --user shares the user site; an editable checkout is
    a developer's tree). Raises EnvUnknown when a channel that has one cannot
    name it, so a failed lookup never reads as "nothing to keep"."""
    try:
        if channel == CHANNEL_VENV_WHEEL:
            env = brainiac_home / "venv"
        elif channel == CHANNEL_PYPI_UV:
            env = Path(_out(run(["uv", "tool", "dir"], timeout=60))) / DIST_NAME
        elif channel == CHANNEL_PIPX:
            env = Path(_out(run(["pipx", "environment", "--value", "PIPX_LOCAL_VENVS"],
                                timeout=60))) / DIST_NAME
        else:
            return None
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvUnknown(f"could not find the {channel} environment: {type(exc).__name__}: {exc}")
    if not (env / "pyvenv.cfg").is_file():
        raise EnvUnknown(f"no engine environment at {env}")
    return env


def _run_json(run: Runner, cmd: list[str]) -> Optional[dict]:
    try:
        proc = run(cmd, timeout=PROBE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "")
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def probe_vault(brainiac_home: Optional[Path] = None) -> Optional[str]:
    """The vault the known read uses: BRAIN_VAULT, else the first host vault
    with an installed job (an attended `brain update` in a fresh terminal has
    no BRAIN_VAULT, and a start check alone proves nothing about the model)."""
    vault = os.environ.get("BRAIN_VAULT", "").strip()
    if vault and Path(vault).is_dir():
        return vault
    if brainiac_home is not None:
        for v in _registered_vaults(brainiac_home):
            if Path(v).is_dir():
                return v
    return None


def _search_probe(
    brain_bin: Path, run: Runner, base: list[str], target: dict[str, Any],
) -> tuple[bool, bool, Optional[dict[str, Any]]]:
    """Run one search probe with ``--`` before the query (security-findings #2)."""
    found = _run_json(
        run,
        [str(brain_bin), *base, "search", "--json", "--explain", "--", str(target["query"])],
    )
    if found is None or not isinstance(found.get("results"), list):
        return False, False, None
    hit = next((h for h in found.get("results") or []
                if h.get("id") == target["note_id"]), None)
    semantic = bool(hit and (hit.get("explain") or {}).get("dense"))
    return True, semantic, hit


def _pick_baseline_probe(
    brain_bin: Path, run: Runner, base: list[str], hits: list[dict[str, Any]],
) -> tuple[Optional[dict[str, Any]], bool, bool, Optional[dict[str, Any]]]:
    """Try up to 3 recent notes so baseline prefers one ranked semantically (Claude F7)."""
    first_ok: tuple[dict[str, Any], bool, dict[str, Any]] | None = None
    for row in hits[:3]:
        target = {"note_id": row.get("id"), "query": row.get("title") or row.get("id")}
        ok, semantic, hit = _search_probe(brain_bin, run, base, target)
        if not ok:
            return target, False, False, None
        if hit is not None and semantic:
            return target, True, True, hit
        if hit is not None and first_ok is None:
            first_ok = (target, False, hit)
    if first_ok is not None:
        return first_ok[0], True, False, first_ok[2]
    first = hits[0]
    target = {"note_id": first.get("id"), "query": first.get("title") or first.get("id")}
    return target, True, False, None


def known_read(brain_bin: Optional[Path], run: Runner, *, vault: Optional[str],
               baseline: Optional[dict] = None) -> dict[str, Any]:
    """Ask the engine on disk to start and, with a vault, to find a note."""
    if brain_bin is None or not Path(brain_bin).exists():
        return {"ok": False, "reason": "no engine on disk"}
    try:
        version = run([str(brain_bin), "--version"], timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "reason": f"engine did not start: {type(exc).__name__}"}
    if version.returncode != 0:
        return {"ok": False, "reason": f"engine did not start: exit {version.returncode}"}
    out: dict[str, Any] = {"ok": True, "version": _out(version) or (version.stderr or "").strip()}
    if not vault:
        out["read"] = "skipped: no vault to read"
        return out
    base = ["--vault", vault]
    target = baseline if baseline and baseline.get("found") else None
    if target is None:
        recent = _run_json(run, [str(brain_bin), *base, "recent", "--json"])
        if recent is None:
            return {**out, "ok": False, "reason": "the read of the newest note failed"}
        hits = recent.get("results")
        raw_egress = recent.get("egress")
        egress: dict[str, Any] = raw_egress if isinstance(raw_egress, dict) else {}
        withheld = egress.get("withheld") or recent.get("withheld")
        if not isinstance(hits, list) or recent.get("error") or (not hits and withheld):
            return {**out, "ok": False, "reason": "the read of the newest note gave no results list"}
        if not hits:
            out["read"] = "skipped: the vault has no note to read"
            return out
        target, search_ok, semantic, hit = _pick_baseline_probe(brain_bin, run, base, hits)
    else:
        search_ok, semantic, hit = _search_probe(brain_bin, run, base, target)
    if not search_ok or target is None:
        return {**out, "ok": False, "reason": "the search for the known note failed"}
    assert target is not None
    out.update(note_id=target["note_id"], query=target["query"],
               found=hit is not None, semantic=semantic, model_checked=semantic)
    if hit is None:
        out.update(ok=False, reason=f"the known note {target['note_id']} was not found")
    elif baseline and baseline.get("semantic") and not semantic:
        out.update(ok=False, reason=("the known note was found by words only: "
                                     "the semantic search (model) failed"))
    return out


def _journal(brainiac_home: Path) -> Path:
    return rollback_dir(brainiac_home) / JOURNAL_NAME


def journal_present(brainiac_home: Path) -> bool:
    """A journal file exists, readable or not: its copy may be the last working engine."""
    return _journal(brainiac_home).exists()


def _valid_journal(data: Any, brainiac_home: Path) -> bool:
    """Validate journal schema and required fields before acting on it (Codex H4)."""
    if not isinstance(data, dict):
        return False
    for key in ("env_dir", "copy", "from_version"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            return False
    if not isinstance(data.get("baseline"), dict):
        return False
    if data.get("brain_bin") is not None and not isinstance(data.get("brain_bin"), str):
        return False
    return _inside(Path(data["copy"]), rollback_dir(brainiac_home))


def read_journal(brainiac_home: Path) -> Optional[dict]:
    try:
        data = json.loads(_journal(brainiac_home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if _valid_journal(data, brainiac_home) else None


def _inside_lexical(path: Path, folder: Path) -> bool:
    """True when ``path`` sits lexically inside ``folder`` WITHOUT following a
    symlink on ``path`` itself (Codex H2: external symlink -> env_dir is external)."""
    try:
        parent_real = Path(os.path.realpath(path.parent))
        folder_real = Path(os.path.realpath(folder))
        (parent_real / path.name).relative_to(folder_real)
        return True
    except ValueError:
        return False


def take_snapshot(env_dir: Path, brainiac_home: Path, *, from_version: str,
                  baseline: dict, brain_bin: Optional[Path],
                  vault: Optional[str] = None, to_version: Optional[str] = None,
                  job_adapter: Any = None,
                  ) -> dict[str, Any]:
    """Copy the working environment aside and journal it. Raises OSError when
    the copy cannot be made, so the caller installs nothing. An unfinished
    journal is never overwritten: its copy may be the last working engine."""
    root = rollback_dir(brainiac_home)
    if journal_present(brainiac_home):
        raise OSError("an earlier switch is not finished; its kept copy stays")
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    copy = root / "env"
    shutil.copytree(env_dir, copy, symlinks=True, ignore=_skip_bytecode_temps)
    launcher = None
    launcher_symlink = None
    if brain_bin and os.path.lexists(brain_bin) and not _inside_lexical(Path(brain_bin), env_dir):
        if Path(brain_bin).is_symlink():
            # Preserve external symlink target (uv/pipx) independently of env_dir.
            launcher_symlink = os.readlink(brain_bin)
        elif Path(brain_bin).is_file():
            # Windows uv tool / pipx copy brain.exe outside the environment: keep it too.
            launcher = root / "launcher"
            shutil.copy2(brain_bin, launcher)
    journal = {
        "full_update": full_update.get(),
        "schema": JOURNAL_SCHEMA,
        "phase": "snapshot",
        "env_dir": str(env_dir),
        "copy": str(copy),
        "from_version": from_version,
        "to_version": to_version,
        "launcher": str(launcher) if launcher else None,
        "launcher_symlink": launcher_symlink,
        "baseline": baseline,
        "brain_bin": str(brain_bin) if brain_bin else None,
        "vault": vault,
        "started": time.time(),
        **_rc.snapshot_compatibility_fields(copy, baseline, brainiac_home),
    }
    from ..atomic_temp import write_text_atomic
    write_text_atomic(_journal(brainiac_home), json.dumps(journal))
    _capture_prior_jobs(brainiac_home, job_adapter=job_adapter)
    return journal


def _capture_prior_jobs(brainiac_home: Path, *, job_adapter: Any = None) -> None:
    """Capture prior trusted definitions and executable runner bytes alongside the engine copy."""
    from . import handoff_snapshot
    try:
        real_vaults = [v for v in job_vaults(brainiac_home) if Path(v).is_dir()]
    except JobStateUnknown:
        return
    if not real_vaults:
        return
    try:
        handoff_snapshot.capture_job_snapshot(brainiac_home, real_vaults, adapter=job_adapter, overwrite=False)
    except OSError:
        if job_adapter is not None:
            raise


def _inside(path: Path, folder: Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(folder))
        return True
    except ValueError:
        return False


def _put_launcher_back(journal: dict) -> None:
    if not journal.get("brain_bin"):
        return
    dst = Path(journal["brain_bin"])
    if journal.get("launcher_symlink"):
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=dst.parent)
        os.close(fd)
        tmp = Path(tmp_name)
        tmp.unlink()
        try:
            os.symlink(journal["launcher_symlink"], tmp)
            os.replace(tmp, dst)
        finally:
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
    elif journal.get("launcher"):
        dst.parent.mkdir(parents=True, exist_ok=True)
        replace_file(Path(journal["launcher"]), dst)


def _finish_restore(
    brainiac_home: Path, journal: dict[str, Any], *, include_jobs: bool, discard_after: bool,
    how: Optional[str] = None, job_restore_kw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from . import handoff_snapshot
    _put_launcher_back(journal)
    if include_jobs and not (job_res := handoff_snapshot.restore_job_snapshot(brainiac_home, **(job_restore_kw or {}))).get("restored"):
        return {"restored": False, "version": journal.get("from_version"), "reason": job_res.get("reason") or "job restore failed"}
    if discard_after:
        discard(brainiac_home)
    out: dict[str, Any] = {"restored": True, "version": journal.get("from_version")}
    return {**out, "how": how} if how is not None else out


def restore(
    brainiac_home: Path, *, include_jobs: bool = False, discard_after: bool = True,
    job_restore_kw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Put the copied environment, launcher, and (when requested) prior job definitions/runner back.

    Records ``phase = 'env_restored'`` durably before restoring the launcher so
    a failed launcher or job restore can resume on the next run (Codex H1).
    """
    from ..atomic_temp import write_text_atomic

    journal = read_journal(brainiac_home)
    if not journal:
        return {"restored": False, "reason": "no journal"}
    env_dir, copy = Path(journal["env_dir"]), Path(journal["copy"])
    if _rc.env_is_restored(journal):
        drop_aside(journal, env_dir)  # an interrupted clean-up
        return _finish_restore(
            brainiac_home, journal, include_jobs=include_jobs,
            discard_after=discard_after, how="resumed launcher", job_restore_kw=job_restore_kw,
        )
    if not copy.is_dir():
        return {"restored": False, "reason": f"the kept copy is missing: {copy}"}
    if not (compat := _rc.check_rollback_compatibility(brainiac_home, journal)).get("compatible"):
        return {"restored": False, "held": True, "reason_code": compat["reason_code"], "reason": compat["reason"]}
    aside, earlier = env_dir.with_name(env_dir.name + f".failed-{os.getpid()}-{time.time_ns()}"), journal
    journal = {**journal, "moving_back": str(aside)}
    write_text_atomic(_journal(brainiac_home), json.dumps(journal))
    how: Optional[str] = None
    if env_dir.exists() or env_dir.is_symlink():
        try:
            os.replace(env_dir, aside)
        except OSError:
            # Windows: the running job holds files of this environment open, so
            # the folder cannot move. Put the kept bytes back file by file.
            _sync_back(copy, env_dir)
            how = "file by file"
    if how is None:
        put_in_place(copy, env_dir)
    # Persist env_restored without clobbering pending_schedule_refresh so retries still reconcile jobs.
    next_phase = "pending_schedule_refresh" if journal.get("phase") == "pending_schedule_refresh" else "env_restored"
    write_text_atomic(_journal(brainiac_home), json.dumps({**journal, "phase": next_phase, "env_restored": True}))
    for moved in (journal, earlier):  # slow, so only after the journal knows that the old program is back
        drop_aside(moved, env_dir)
    return _finish_restore(
        brainiac_home, journal, include_jobs=include_jobs,
        discard_after=discard_after, how=how, job_restore_kw=job_restore_kw,
    )


def _same(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_size == b.stat().st_size and a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _is_link(p: Path) -> bool:
    return p.is_symlink() or bool(getattr(p, "is_junction", lambda: False)())


def _unlink_links_on_the_way(env_dir: Path, dst: Path) -> None:
    """A link (or Windows junction) inside the environment, on the way to
    ``dst``, would send a restored file outside it. Remove the link itself
    (never its target), so the write lands inside ``env_dir``."""
    cur = env_dir
    for part in dst.relative_to(env_dir).parts:
        cur = cur / part
        if _is_link(cur):
            if cur.is_dir() and not cur.is_symlink():
                os.rmdir(cur)  # a junction: rmdir removes the link, not the target
            else:
                cur.unlink()


def _sync_back(copy: Path, env_dir: Path) -> None:
    """Make ``env_dir`` hold exactly the files of ``copy``. Refuses if
    ``env_dir`` itself is a symlink/junction (Codex H3)."""
    if _is_link(env_dir):
        raise OSError(f"refusing file-by-file restore into linked environment root: {env_dir}")
    failed: list[str] = []
    kept = set()
    for src in copy.rglob("*"):
        rel = src.relative_to(copy)
        kept.add(rel)
        dst = env_dir / rel
        try:
            _unlink_links_on_the_way(env_dir, dst if src.is_symlink() or not src.is_dir()
                                     else dst / "_")  # a kept link replaces dst itself
        except OSError:
            failed.append(str(rel))
            continue
        if src.is_dir() and not src.is_symlink():
            dst.mkdir(parents=True, exist_ok=True)
            continue
        if dst.is_file() and not _is_link(dst) and _same(src, dst):
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            replace_file(src, dst)
        except OSError:
            failed.append(str(rel))
    for extra in sorted(env_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if extra.relative_to(env_dir) in kept:
            continue
        try:
            if extra.is_dir() and not extra.is_symlink():
                extra.rmdir()
            else:
                extra.unlink()
        except OSError:
            failed.append(str(extra.relative_to(env_dir)))
    if failed:
        raise OSError(f"{len(failed)} file(s) could not be put back, first: {failed[:3]}")


def discard(brainiac_home: Path) -> None:
    shutil.rmtree(rollback_dir(brainiac_home), ignore_errors=True)


def schedule_refresh_targets(brainiac_home: Path, journal: dict[str, Any], *, same_inputs_fn: Callable[..., bool] | None = None) -> tuple[bool, list[str] | None]:
    """Return ``(needs_refresh, vaults_or_None_if_unknown)``. Unchanged jobs or zero jobs need none."""
    if (same_inputs_fn or scheduled.same_job_inputs)(journal, brainiac_home, job_vaults):
        return False, []
    try:
        vaults = job_vaults(brainiac_home)
    except JobStateUnknown:
        return True, None
    return (True, vaults) if vaults else (False, [])


def rollback_pending_update(
    brainiac_home: Path, *, include_jobs: bool, adapter: Any = None,
    by_slug: dict[str, Path] | None = None, meta_by_slug: dict[str, dict[str, Any]] | None = None,
    allowed_slugs: set[str] | None = None, expected_fingerprints: dict[str, str] | None = None,
    original_fingerprints: dict[str, str] | None = None, allow_corrupt_live: bool = False,
    discard_on_ok: bool = True,
) -> dict[str, Any]:
    """Unified fail-closed rollback of workspaces, engine, and (when modified) ownership-checked jobs."""
    from . import handoff_snapshot, workspace_switch
    if include_jobs and allowed_slugs and (missing := handoff_snapshot.missing_snapshot_slugs(brainiac_home, allowed_slugs)):
        return handoff_snapshot.missing_snapshot_result(missing)
    has_engine = journal_present(brainiac_home)
    if (hold := _rc.pre_pending_rollback_hold(brainiac_home, read_journal(brainiac_home) if has_engine else None, present=has_engine)) is not None:
        return hold
    ws_res: dict[str, Any] = {"ok": True}
    try:
        workspace_switch.finish(brainiac_home, commit=False)
    except (OSError, ValueError, RuntimeError) as exc:
        ws_res = {"ok": False, "reason": f"workspace rollback failed: {exc}"}
    engine_res: dict[str, Any] = {"restored": True, "reason": "no engine snapshot"}
    if has_engine:
        try:
            engine_res = restore(brainiac_home, include_jobs=False, discard_after=False)
        except OSError as exc:
            engine_res = {"restored": False, "reason": str(exc)}
    job_res = (
        handoff_snapshot.restore_job_snapshot(
            brainiac_home, adapter=adapter, by_slug=by_slug, meta_by_slug=meta_by_slug, allowed_slugs=allowed_slugs,
            expected_fingerprints=expected_fingerprints, original_fingerprints=original_fingerprints,
            verify_ownership=True, allow_corrupt_live=allow_corrupt_live, reload_jobs=True)
        if include_jobs else {"restored": True, "jobs_restored": 0, "skipped": {}, "reason": "jobs untouched"}
    )
    ok = bool(ws_res["ok"]) and bool(engine_res.get("restored")) and bool(job_res.get("restored"))
    if ok and discard_on_ok:
        discard(brainiac_home) if has_engine else shutil.rmtree(handoff_snapshot.job_snapshot_dir(brainiac_home), ignore_errors=True)
    parts = [ws_res.get("reason"), None if engine_res.get("restored") else engine_res.get("reason"),
             None if job_res.get("restored") else job_res.get("reason")]
    return {"ok": ok, "restored": ok, "workspace": ws_res, "engine": engine_res, "jobs": job_res,
            "reason": "" if ok else "; ".join(str(r) for r in parts if r)}

def commit_verified_update(
    brainiac_home: Path, *, journal: dict[str, Any] | None = None,
    attempt_id: str | None = None, reason_code: str = "repair_applied", now_ep: float = 0.0,
) -> str | None:
    """Monotonic commit: workspaces -> journal phase='verified' -> ledger -> discard -> clear markers."""
    from ..atomic_temp import write_text_atomic
    from . import handoff_snapshot, workspace_switch
    try:
        workspace_switch.finish(brainiac_home, commit=True)
        active = read_journal(brainiac_home) if journal is None else journal
        if active is not None and active.get("phase") != "verified":
            write_text_atomic(_journal(brainiac_home), json.dumps({**active, "phase": "verified"}))
        aid = attempt_id or (active.get("handoff_attempt_id") if isinstance(active, dict) else None)
        if isinstance(aid, str) and aid:
            handoff_snapshot.record_ledger_attempt(brainiac_home, aid, state="verified", reason_code=reason_code, now_ep=now_ep)
    except (OSError, ValueError, RuntimeError) as exc:
        return str(exc)
    discard(brainiac_home)
    handoff_snapshot.clear_pending_markers(brainiac_home)
    return None

def _pending_result(detail: str, **extra: Any) -> dict[str, Any]:
    return {"interrupted": True, "recovered": False, "action": "pending_schedule_refresh", "detail": detail, **extra}

def _commit_result(brainiac_home: Path, *, journal: dict[str, Any] | None = None, attempt_id: str | None = None, now_ep: float = 0.0, **extra: Any) -> dict[str, Any]:
    if (err := commit_verified_update(brainiac_home, journal=journal, attempt_id=attempt_id, now_ep=now_ep)) is not None:
        return {"interrupted": True, "recovered": False, "action": "workspace_commit_failed", "detail": err, **extra}
    return {"interrupted": True, "recovered": True, "action": "kept the engine on disk", **extra}

def _run_rollback(
    brainiac_home: Path, *, include_jobs: bool, attempt_id: str | None, ok_state: str, ok_reason: str,
    now_ep: float, trigger: str, adapter: Any = None, resolve_vaults: Callable[..., Any] | None = None,
    by_slug: dict[str, Path] | None = None, meta_by_slug: dict[str, dict[str, Any]] | None = None,
    observations: dict[str, Any] | None = None, **rb_kw: Any,
) -> dict[str, Any]:
    from . import handoff_snapshot
    if include_jobs and (by_slug is None or meta_by_slug is None):
        by_slug, meta_by_slug = (resolve_vaults or handoff_snapshot.resolve_host_vaults)(brainiac_home)
    back = rollback_pending_update(brainiac_home, include_jobs=include_jobs, adapter=adapter, by_slug=by_slug, meta_by_slug=meta_by_slug, discard_on_ok=False, **rb_kw)
    return handoff_snapshot.finalize_rollback_result(brainiac_home, back, attempt_id=attempt_id, ok_state=ok_state, ok_reason=ok_reason, now_ep=now_ep, trigger=trigger, observations=observations, cleanup_rollback=True)

def _reconcile_legacy_attended(
    brainiac_home: Path, journal: dict[str, Any], *, run: Runner | None,
    adapter: Any = None, resolve_vaults: Callable[..., Any] | None = None, now_ep: float,
) -> dict[str, Any]:
    from ..atomic_temp import write_text_atomic
    from . import handoff_snapshot
    attempted = {str(s) for s in (journal.get("attended_refresh_slugs") or []) if isinstance(s, str) and s}
    if journal.get("env_restored") is True or now_ep > handoff_snapshot.legacy_expiry_epoch(journal):
        touched = bool(attempted or journal.get("attended_refresh_attempted"))
        return _run_rollback(
            brainiac_home, include_jobs=touched, attempt_id=None, ok_state="expired", ok_reason="handoff_expired",
            now_ep=now_ep, trigger="handoff_expired", adapter=adapter, resolve_vaults=resolve_vaults,
            allowed_slugs=attempted if touched else None, allow_corrupt_live=True,
            expected_fingerprints=journal.get("attended_applied_fingerprints") or {},
            original_fingerprints=journal.get("attended_original_fingerprints") or {})
    if os.environ.get("BRAIN_AUTO_UPDATE") == "1" or run is None:
        return _pending_result("awaiting attended job refresh; rollback copy retained")
    try:
        vaults = job_vaults(brainiac_home)
    except JobStateUnknown as exc:
        return _pending_result(f"job state unknown for {exc.vaults}")
    if not vaults:
        return _commit_result(brainiac_home, journal=journal, now_ep=now_ep, job_refresh={"status": "skipped"})
    updated, prep_err = handoff_snapshot.prepare_legacy_attended_refresh(brainiac_home, vaults, journal, adapter=adapter)
    if prep_err is not None:
        return _pending_result(prep_err)
    write_text_atomic(_journal(brainiac_home), json.dumps(updated))
    ref = refresh_jobs(brainiac_home, Path(journal["env_dir"]) if journal.get("env_dir") else None,
                       Path(journal["brain_bin"]) if journal.get("brain_bin") else None, run,
                       version=str(journal.get("to_version") or ""), target_vaults=vaults)
    if ref.get("status") in ("done", "skipped"):
        return _commit_result(brainiac_home, journal=updated, now_ep=now_ep, job_refresh=ref)
    if ref.get("status") == "failed":
        write_text_atomic(_journal(brainiac_home), json.dumps(handoff_snapshot.updated_attended_failure_journal(updated, ref, adapter=adapter)))
    return _pending_result(ref.get("reason") or "attended job refresh failed", job_refresh=ref)

def _reconcile_applied_record(
    brainiac_home: Path, journal: dict[str, Any], record: dict[str, Any], *, adapter: Any,
    resolve_vaults: Callable[..., Any] | None, now_ep: float, rollback_started: bool = False,
) -> dict[str, Any]:
    from . import handoff_snapshot
    by_slug, meta_by_slug = (resolve_vaults or handoff_snapshot.resolve_host_vaults)(brainiac_home)
    obs = handoff_snapshot.observe_applied_targets(record, by_slug, adapter=adapter, now_ep=now_ep)
    any_failed = any(o["status"] == "failed" for o in obs.values())
    if not rollback_started and not any_failed and obs and all(o["status"] == "completed" for o in obs.values()):
        return _commit_result(brainiac_home, journal=journal, attempt_id=record["attempt_id"], now_ep=now_ep, observations=obs)
    if not rollback_started and not any_failed and now_ep <= float(record["expires_epoch"]):
        return _pending_result("awaiting verified native run", observations=obs)
    return _run_rollback(
        brainiac_home, include_jobs=True, attempt_id=record["attempt_id"], ok_state="rolled_back",
        ok_reason="repair_rolled_back", now_ep=now_ep, adapter=adapter, by_slug=by_slug, meta_by_slug=meta_by_slug,
        trigger="native_run_failed" if any_failed else "handoff_expired", observations=obs,
        allowed_slugs=set(record.get("applied_vault_hashes") or []), allow_corrupt_live=False,
        expected_fingerprints=record.get("applied_fingerprints") or {},
        original_fingerprints=record.get("registration_fingerprints") or {})

def _terminal_ledger_outcome(brainiac_home: Path, journal: dict[str, Any], attempt_id: str | None, lstate: str | None, now_ep: float, hs: Any) -> dict[str, Any] | None:
    if lstate == "verified":
        return _commit_result(brainiac_home, journal=journal, attempt_id=attempt_id, now_ep=now_ep)
    return hs.finish_terminal_rollback_cleanup(brainiac_home, lstate) if lstate in ("rolled_back", "expired") else None

def reconcile_pending_refresh(
    brainiac_home: Path, journal: dict[str, Any], *, run: Runner | None = None,
    adapter: Any = None, resolve_vaults: Callable[..., Any] | None = None, now: float | None = None,
) -> dict[str, Any]:
    """Single canonical reconciliation for ``pending_schedule_refresh`` journals."""
    from . import handoff_snapshot as hs
    now_ep, rb_started = (time.time() if now is None else float(now)), (journal.get("env_restored") is True)
    if hs.journal_handoff_mode(journal) != "native":
        return _reconcile_legacy_attended(brainiac_home, journal, run=run, adapter=adapter, resolve_vaults=resolve_vaults, now_ep=now_ep)
    expected_aid = journal.get("handoff_attempt_id") if isinstance(journal.get("handoff_attempt_id"), str) else None
    lstate, lerr = hs.ledger_attempt_state(brainiac_home, expected_aid)
    if lerr is not None:
        return {"interrupted": True, "recovered": False, "action": "ledger_corrupt", "detail": f"ledger {lerr}"}
    record, err = hs.read_handoff(brainiac_home, now=now_ep)
    if err is not None or record is None:
        if (term := _terminal_ledger_outcome(brainiac_home, journal, expected_aid, lstate, now_ep, hs)) is not None:
            return term
        touched = lstate in ("claimed", "applied", "rollback_failed")
        return _run_rollback(
            brainiac_home, include_jobs=touched, attempt_id=expected_aid, ok_state="rolled_back", ok_reason="repair_rolled_back",
            now_ep=now_ep, trigger=f"handoff_{err or 'malformed'}", adapter=adapter, resolve_vaults=resolve_vaults,
            allow_corrupt_live=lstate == "claimed", allowed_slugs=(set(journal.get("handoff_target_hashes") or []) or None) if touched else None)
    matched, mismatch_reason = hs.handoff_matches_journal(record, journal)
    if not matched:
        return {"interrupted": True, "recovered": False, "action": "handoff_mismatch", "reason_code": mismatch_reason, "detail": "handoff record does not match journal attempt or release"}
    # Host ledger terminal states are monotonic across ALL record states (including replayed pending).
    if (term := _terminal_ledger_outcome(brainiac_home, journal, record["attempt_id"], lstate, now_ep, hs)) is not None:
        return term
    in_flight_ledger = lstate in ("claimed", "applied", "rollback_failed")
    if record["state"] == "applied":
        return _reconcile_applied_record(brainiac_home, journal, record, adapter=adapter, resolve_vaults=resolve_vaults, now_ep=now_ep, rollback_started=(rb_started or lstate == "rollback_failed"))
    if record["state"] == "pending" and not in_flight_ledger:
        if not rb_started and now_ep <= float(record["expires_epoch"]):
            return _pending_result("handoff pending consumer execution")
        return _run_rollback(brainiac_home, include_jobs=False, attempt_id=record["attempt_id"], ok_state="expired", ok_reason="handoff_expired", now_ep=now_ep, trigger="handoff_expired")
    return _run_rollback(
        brainiac_home, include_jobs=(record["state"] == "claimed" or in_flight_ledger), attempt_id=record["attempt_id"], ok_state="rolled_back", ok_reason="repair_rolled_back",
        now_ep=now_ep, trigger="replayed_pending_after_claim" if record["state"] == "pending" else "interrupted_consumer",
        adapter=adapter, resolve_vaults=resolve_vaults, allowed_slugs=set(record["target_vault_hashes"]),
        expected_fingerprints=record.get("applied_fingerprints") or {}, original_fingerprints=record.get("registration_fingerprints") or {},
        allow_corrupt_live=(record["state"] == "claimed" or lstate == "claimed"))

def record_pending_schedule_refresh(
    brainiac_home: Path, journal: dict[str, Any], *, to_version: str, vaults: list[str] | None,
    channel: str = CHANNEL_VENV_WHEEL, adapter: Any = None,
) -> dict[str, Any]:
    """Record ``pending_schedule_refresh`` (journal -> marker -> handoff) while retaining rollback."""
    import secrets
    from ..atomic_temp import write_text_atomic
    from . import handoff_snapshot as hs
    now_ep, ttl = time.time(), float(hs.DEFAULT_HANDOFF_TTL_SECONDS)
    engine_sha = scheduled.engine_release_digest(
        Path(journal["env_dir"]) if journal.get("env_dir") else None,
        Path(journal["brain_bin"]) if journal.get("brain_bin") else None)
    target_hashes, fps, kept_vaults, insp_err = hs.inspect_all_handoff_targets(vaults, adapter=adapter)
    hp = hs.handoff_path(brainiac_home)
    reason = insp_err or (None if engine_sha else "engine_digest_unavailable") or ("handoff_path_occupied" if os.path.lexists(hp) else None)
    if reason is None and engine_sha is not None:
        attempt_id, publishing, published = "", False, False
        try:
            hs.ensure_host_dir(brainiac_home)
            hs.capture_job_snapshot(brainiac_home, kept_vaults, adapter=adapter, overwrite=False)
            attempt_id = secrets.token_hex(16)
            updated, release = hs.build_native_journal(journal, attempt_id=attempt_id, to_version=to_version, engine_sha=engine_sha, channel=channel, now_ep=now_ep, ttl=ttl, target_hashes=target_hashes)
            # Journal and advisory marker precede repair-handoff.json (SINGLE atomic publish point).
            write_text_atomic(_journal(brainiac_home), json.dumps(updated))
            hs.write_host_json_atomic(brainiac_home / PENDING_NAME, {"version": str(to_version), "attempt_id": attempt_id, "vault_hashes": target_hashes})
            rec = hs.build_pending_handoff_payload(attempt_id=attempt_id, now_ep=now_ep, ttl_seconds=ttl, release=release, target_hashes=target_hashes, fingerprints=fps)
            publishing = True
            hs.write_host_json_atomic(hp, rec)
            published = True
            return {"status": "pending", "mode": "native", "rollback_retained": True, "attempt_id": attempt_id}
        except (OSError, ValueError) as exc:
            if published or (publishing and attempt_id and hp.is_file() and not hp.is_symlink()):
                return {"status": "pending", "mode": "native", "rollback_retained": True, "attempt_id": attempt_id}
            reason = f"handoff_publish_failed:{type(exc).__name__}"
    legacy = hs.build_legacy_journal(journal, now_ep=now_ep, ttl=ttl, fallback_reason=reason)
    write_text_atomic(_journal(brainiac_home), json.dumps(legacy))
    write_text_atomic(brainiac_home / PENDING_NAME, json.dumps({"version": str(to_version), "vaults": []}))
    return {"status": "pending", "mode": "legacy_attended", "rollback_retained": True, "reason": reason}


def recover_full_update(
    home, journal, *, run: Runner | None = None, adapter: Any = None,
    resolve_vaults: Callable[..., Any] | None = None, now: float | None = None,
):
    """A read alone cannot commit an interrupted multi-component update."""
    from . import workspace_switch
    if journal.get("phase") == "verified":
        return _commit_result(home, journal=journal, now_ep=time.time() if now is None else float(now))
    if journal.get("phase") == "pending_schedule_refresh":
        return reconcile_pending_refresh(home, journal, run=run, adapter=adapter, resolve_vaults=resolve_vaults, now=now)
    if (hold := _rc.pre_full_rollback_hold(home, journal)) is not None:
        return hold
    try:
        workspace_switch.finish(home, commit=False)
        result = restore(home)
    except (OSError, ValueError, RuntimeError) as exc:
        result = {"restored": False, "reason": str(exc)}
    return {**result, "interrupted": True, "recovered": bool(result["restored"]),
            "action": "restored the previous engine" if result["restored"] else "restore failed"}


def _finish_verified_recovery(
    brainiac_home: Path, journal: dict[str, Any], check: dict[str, Any],
) -> dict[str, Any]:
    if check.get("version") and journal.get("from_version") and check["version"] != journal["from_version"]:
        needs_refresh, target_vaults = schedule_refresh_targets(brainiac_home, journal)
        if needs_refresh:
            info = record_pending_schedule_refresh(
                brainiac_home, journal, to_version=check["version"], vaults=target_vaults)
            return {"interrupted": True, "recovered": True,
                    "action": "kept the engine on disk", "job_refresh": info, "check": check}
    discard(brainiac_home)
    return {"interrupted": True, "recovered": True,
            "action": "kept the engine on disk", "check": check}


def recover_interrupted(
    brainiac_home: Path, run: Runner, *, adapter: Any = None,
    resolve_vaults: Callable[..., Any] | None = None, now: float | None = None,
) -> Optional[dict[str, Any]]:
    """Finish a switch that an earlier run left half done.

    Call it only while holding the host update lock: then a journal on disk
    means its writer is gone. The engine on disk keeps its place only when it
    repeats the journal's own read, on the journal's own vault; otherwise the
    kept copy goes back. ``recovered`` is True only when the engine on disk is
    one that passed a read (kept) or the kept copy is back in place.
    """
    journal = read_journal(brainiac_home)
    if journal is None:
        if journal_present(brainiac_home):
            # Damaged or unreadable: never guess, never drop the copy.
            return {"interrupted": True, "recovered": False, "action": "kept the copy",
                    "detail": f"the switch journal cannot be read; {WAY_OUT.format(rollback_dir(brainiac_home))}"}
        if rollback_dir(brainiac_home).exists():
            discard(brainiac_home)  # a copy cut short before its journal: never used
        return None
    if journal.get("phase") in ("verified", "pending_schedule_refresh") or journal.get("full_update"):
        return recover_full_update(
            brainiac_home, journal, run=run, adapter=adapter, resolve_vaults=resolve_vaults, now=now)
    if isinstance(journal.get("moving_back"), str) or _rc.env_is_restored(journal):  # finish the way back, whatever the engine says
        return _resume_restore(brainiac_home, {"ok": False, "reason": "an earlier rollback was cut short"})
    vault, baseline = journal.get("vault"), journal.get("baseline")
    if (vault and not Path(vault).is_dir()) or (not vault and (baseline or {}).get("found")):
        # The original read cannot be repeated (a moved vault): hold the engine
        # on disk to a fresh read of another vault this host has.
        vault, baseline = probe_vault(brainiac_home), None
        if vault is None:
            return {"interrupted": True, "recovered": False, "action": "kept the copy",
                    "detail": (f"no vault is left to test the engine with; "
                               f"{WAY_OUT.format(rollback_dir(brainiac_home))}")}
    bin_path = Path(journal["brain_bin"]) if journal.get("brain_bin") else None
    check = known_read(bin_path, run, vault=vault, baseline=baseline)
    target = journal.get("to_version")
    if check["ok"] and target and (check.get("version", "").split() or [""])[-1] != target:
        check = {**check, "ok": False,
                 "reason": f"the engine on disk is {check.get('version')!r}, not the release {target}"}
    if check["ok"]:
        return _finish_verified_recovery(brainiac_home, journal, check)
    return _resume_restore(brainiac_home, check)


def _resume_restore(brainiac_home: Path, check: dict[str, Any]) -> dict[str, Any]:
    try:
        restored = restore(brainiac_home)
    except OSError as exc:
        restored = {"restored": False, "reason": f"{type(exc).__name__}: {exc}"}
    if not restored.get("restored"):
        return {"interrupted": True, "recovered": False, "action": "restore failed",
                "check": check, **restored}
    return {"interrupted": True, "recovered": True,
            "action": "restored the previous engine", "check": check, **restored}


# ---------------------------------------------------------------------------
# The scheduled job after a verified upgrade
# ---------------------------------------------------------------------------

PENDING_NAME = "job-refresh-pending.json"
WAY_OUT = ("updates stay off until it is cleared. To clear it, move the folder {} "
           "somewhere else (it holds the previous engine), then run `brain update`")


def mark_job_refresh(brainiac_home: Path, version: str) -> None:
    """Record the job refresh BEFORE the copy goes, so a crash in between still
    leaves the obligation on disk."""
    from ..atomic_temp import write_text_atomic
    pending = brainiac_home / PENDING_NAME
    if not pending.exists():
        write_text_atomic(pending, json.dumps({"version": version, "vaults": []}))
#: Left unset for the registrar, so each installer keeps the value the
#: installed job already carries; an empty value would clear it.
_KEPT_BY_INSTALLER = ("BRAIN_WORKSPACE_SWEEP_DIRS", "BRAIN_APP_DATA_DIR", "BRAIN_NO_AUTO_UPDATE")
# The NEW engine's own registrar renders the job, so its body matches the engine.
_REGISTER = (
    "import json; from brain.setup.init import discover_repo_root, load_registrar;"
    "root = discover_repo_root(); reg = load_registrar(root);"
    "out = reg.register_host_leg(reg.load_manifest(root / 'routines' / 'manifest.json'),"
    " apply=True); print(json.dumps(out, default=str))")


def _env_python(env_dir: Path) -> Path:
    return env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _registration(vault: str) -> Path:
    return Path(vault) / ".brain" / "scheduled-registration.json"


def _registered_vaults(brainiac_home: Path) -> list[str]:
    """Registered vaults with a receipt or a host-owned hourly Mac job."""
    from ..setup import workspaces
    from .._support.launch_jobs import matching_jobs
    found = [e.get("vault_path") for e in workspaces.list_entries(
        registry_path=brainiac_home / "workspaces.json", target="host")]
    vaults: list[str] = []
    for v in [os.environ.get("BRAIN_VAULT", "").strip(), *found]:
        if (v and (_registration(v).is_file() or matching_jobs(v))
                and os.path.realpath(v) not in map(os.path.realpath, vaults)):
            vaults.append(v)
    return vaults


def _job_labels(vault: str) -> set[str]:
    """The names an installer gives this vault's job; the Windows one hashes the path as typed."""
    from ..config import vault_slug8
    import hashlib
    prefix = ("brain-daily-brief-" if os.name == "nt" else "com.brainiac.nightly."
              if sys.platform == "darwin" else "brainiac-nightly-")
    return {prefix + s for s in (vault_slug8(vault), hashlib.sha256(str(vault).rstrip("\\").encode()).hexdigest()[:8])}


def job_installed(vault: str) -> Optional[bool]:
    """Is the vault's job in the scheduler NOW? A registration record outlives
    an uninstall and travels with a copied vault, so it alone proves nothing.
    None: the check could not tell."""
    from .._support.launch_jobs import matching_jobs
    matches = matching_jobs(vault)
    if matches:
        return True if len(matches) == 1 else None
    try:
        label = json.loads(_registration(vault).read_text(encoding="utf-8")).get("label")
    except (OSError, ValueError, AttributeError):
        return None
    if not label:
        return None
    if label not in _job_labels(vault):
        return False  # the record came with a copied vault: that job is another vault's
    if os.name == "nt":
        try:
            proc = subprocess.run(["schtasks", "/Query", "/TN", label], capture_output=True,
                                  text=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode == 0:
            return True
        err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).lower()
        # Distinguish confirmed task absence from access/service errors (Codex M9).
        if any(m in err for m in ("cannot find", "does not exist")):
            return False
        return None
    if sys.platform == "darwin":
        agents = os.environ.get("BRAIN_LAUNCH_AGENTS_DIR") or str(
            Path.home() / "Library" / "LaunchAgents")
        path = Path(agents) / f"{label}.plist"
        return None if path.exists() or path.is_symlink() else False
    units = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
    return (units / f"{label}.service").is_file()


class JobStateUnknown(RuntimeError):
    """The scheduler could not say whether a vault's job exists."""

    def __init__(self, vaults: list[str]):
        super().__init__(f"job state unknown for {vaults}")
        self.vaults = vaults


def job_vaults(brainiac_home: Path) -> list[str]:
    """Every vault whose job is installed now, so an update never creates or
    brings back a job the person does not have. Raises JobStateUnknown when a
    probe cannot tell: that is no proof the job is gone."""
    states = {v: job_installed(v) for v in _registered_vaults(brainiac_home)}
    unknown = [v for v, s in states.items() if s is None]
    if unknown:
        raise JobStateUnknown(unknown)
    return [v for v, s in states.items() if s]


def _plist_carried_env(vault: str) -> dict[str, str]:
    """Read preserved opt-out/keychain vars from an existing macOS plist (Claude F2)."""
    if sys.platform != "darwin":
        return {}
    try:
        from .._support.launch_jobs import _launch_agents_root
        from ..config import nightly_label, nightly_plist_path
        plist_path, agents = nightly_plist_path(vault), _launch_agents_root()
        # nightly_label: a vault that moved keeps its first label, once the plist itself names this vault.
        if plist_path not in {agents / f"{s}.plist" for s in (nightly_label(vault), *_job_labels(vault))} or not plist_path.is_file():
            return {}
        ev = plistlib.loads(plist_path.read_bytes()).get("EnvironmentVariables") or {}
        if not isinstance(ev, dict):
            return {}
        carry_keys = (
            "BRAIN_NO_AUTO_UPDATE",
            "BRAIN_AUDIT_KEYCHAIN_SERVICE",
            "BRAIN_AUDIT_KEYCHAIN_ACCOUNT",
            "BRAIN_ENCRYPTION_KEYCHAIN_SERVICE",
            "BRAIN_ENCRYPTION_KEYCHAIN_ACCOUNT",
        )
        return {k: str(ev[k]) for k in carry_keys if ev.get(k)}
    except Exception:  # noqa: BLE001 — unreadable plist falls back to installer defaults
        return {}


def refresh_jobs(brainiac_home: Path, env_dir: Optional[Path], brain_bin: Optional[Path],
                 run: Runner, *, version: str,
                 python_executable: Optional[str] = None,
                 target_vaults: Optional[list[str]] = None) -> dict[str, Any]:
    """Run the new engine's registrar again for each vault, so the installed
    job matches the engine. The pending record is written FIRST and dropped
    only when every vault succeeded, so a failure is retried by the next
    `brain update`. The scheduled job itself only records it: it cannot
    replace the job it runs in."""
    from ..atomic_temp import write_text_atomic
    pending = brainiac_home / PENDING_NAME
    if target_vaults is not None:
        vaults = list(target_vaults)
    else:
        try:
            vaults = job_vaults(brainiac_home)
        except JobStateUnknown as exc:
            write_text_atomic(pending, json.dumps({"version": version, "vaults": exc.vaults}))
            return {"status": "pending", "unknown": exc.vaults, "reason": "the scheduler could not say whether these jobs exist"}
    if not vaults:
        pending.unlink(missing_ok=True)
        return {"status": "skipped", "reason": "no vault with an installed job"}
    from . import handoff_snapshot
    if os.environ.get("BRAIN_AUTO_UPDATE") == "1" and handoff_snapshot.has_active_handoff(brainiac_home):
        return {"status": "pending", "vaults": vaults,
                "reason": "the running job cannot replace itself; an active repair handoff is pending"}
    write_text_atomic(pending, json.dumps({"version": version, "vaults": vaults}))
    if os.environ.get("BRAIN_AUTO_UPDATE") == "1":
        return {"status": "pending", "vaults": vaults,
                "reason": "the running job cannot replace itself; the next attended "
                          "`brain update` refreshes it"}
    results = []
    for vault in vaults:
        env = {k: v for k, v in os.environ.items() if k not in _KEPT_BY_INSTALLER}
        for k, v in _plist_carried_env(vault).items():
            env.setdefault(k, v)
        env["BRAIN_VAULT"] = vault
        if brain_bin:
            env["BRAIN_BIN"] = str(brain_bin)
        try:
            # Isolated mode (-I) for venvs; -E -P for pip --user / editable so USER_SITE stays importable.
            if env_dir is None:
                py_bin = Path(python_executable or sys.executable)
                py_flags = ["-E", "-P", "-c", _REGISTER] if sys.version_info >= (3, 11) else ["-E", "-c", _REGISTER]
            else:
                py_bin, py_flags = _env_python(env_dir), ["-I", "-c", _REGISTER]
            proc = run([str(py_bin), *py_flags], env=env, cwd=str(brainiac_home), timeout=600)
            report = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            proc, report = None, {"error": f"{type(exc).__name__}: {exc}"}
        applied = report.get("apply_result")
        ok = isinstance(applied, dict) and applied.get("exit_code") == 0 and report.get("registered_after_apply") is True
        detail = report.get("error") or (applied if not ok else "") or (proc.stderr[-300:] if proc is not None else "")
        results.append({"vault": vault, "ok": ok, "state": report.get("state"), "detail": detail})
    if all(r["ok"] for r in results):
        pending.unlink(missing_ok=True)
        return {"status": "done", "vaults": results}
    return {"status": "failed", "vaults": results,
            "reason": "kept pending: the next `brain update` tries again"}


def job_refresh_pending(brainiac_home: Path) -> bool:
    from . import handoff_snapshot
    return (brainiac_home / PENDING_NAME).is_file() or handoff_snapshot.has_active_handoff(brainiac_home)
