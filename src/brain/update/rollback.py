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
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import scheduled
from ..doctor import CHANNEL_PIPX, CHANNEL_PYPI_UV, CHANNEL_VENV_WHEEL

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

full_update = ContextVar('full_update', default=False)

ROLLBACK_DIRNAME = "engine-rollback"
JOURNAL_NAME = "journal.json"
JOURNAL_SCHEMA = "brain-rollback-journal-v1"
PROBE_TIMEOUT_S = 600  # a cold model load on a slow disk
DIST_NAME = "brainiac-cli"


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
        egress = recent.get("egress") if isinstance(recent.get("egress"), dict) else {}
        withheld = egress.get("withheld") or recent.get("withheld")
        if not isinstance(hits, list) or recent.get("error") or (not hits and withheld):
            return {**out, "ok": False, "reason": "the read of the newest note gave no results list"}
        if not hits:
            out["read"] = "skipped: the vault has no note to read"
            return out
        target, search_ok, semantic, hit = _pick_baseline_probe(brain_bin, run, base, hits)
    else:
        search_ok, semantic, hit = _search_probe(brain_bin, run, base, target)
    if not search_ok:
        return {**out, "ok": False, "reason": "the search for the known note failed"}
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
    shutil.copytree(env_dir, copy, symlinks=True)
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
    }
    from ..atomic_temp import write_text_atomic
    write_text_atomic(_journal(brainiac_home), json.dumps(journal))
    return journal


def _inside(path: Path, folder: Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(folder))
        return True
    except ValueError:
        return False


def _replace_file(src: Path, dst: Path) -> None:
    """Write ``dst`` as a new exclusive temp file and swap it in (Codex H3)."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=dst.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.unlink()
        shutil.copy2(src, tmp, follow_symlinks=False)
        os.replace(tmp, dst)
    finally:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()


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
        _replace_file(Path(journal["launcher"]), dst)


def restore(brainiac_home: Path) -> dict[str, Any]:
    """Put the copied environment back where the engine runs from.

    Records ``phase = 'env_restored'`` durably before restoring the launcher so
    a failed launcher restore can resume on the next run (Codex H1).
    """
    from ..atomic_temp import write_text_atomic

    journal = read_journal(brainiac_home)
    if not journal:
        return {"restored": False, "reason": "no journal"}
    env_dir, copy = Path(journal["env_dir"]), Path(journal["copy"])
    if journal.get("phase") == "env_restored":
        _put_launcher_back(journal)
        discard(brainiac_home)
        return {"restored": True, "version": journal.get("from_version"), "how": "resumed launcher"}
    if not copy.is_dir():
        return {"restored": False, "reason": f"the kept copy is missing: {copy}"}
    aside = env_dir.with_name(env_dir.name + f".failed-{os.getpid()}")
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
        shutil.move(str(copy), str(env_dir))
        shutil.rmtree(aside, ignore_errors=True)
    # Persist phase before launcher restore so a locked launcher can retry cleanly.
    write_text_atomic(_journal(brainiac_home), json.dumps({**journal, "phase": "env_restored"}))
    _put_launcher_back(journal)
    discard(brainiac_home)
    out: dict[str, Any] = {"restored": True, "version": journal.get("from_version")}
    if how is not None:
        out["how"] = how
    return out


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
            _replace_file(src, dst)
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


def recover_full_update(home, journal):
    """A read alone cannot commit an interrupted multi-component update."""
    from . import workspace_switch
    committed = journal.get("phase") == "verified"
    try:
        workspace_switch.finish(home, commit=committed)
        if committed:
            discard(home)
            return {"interrupted": True, "recovered": True, "action": "kept the engine on disk"}
        result = restore(home)
    except (OSError, ValueError, RuntimeError) as exc:
        result = {"restored": False, "reason": str(exc)}
    return {**result, "interrupted": True, "recovered": bool(result["restored"]),
            "action": "restored the previous engine" if result["restored"] else "restore failed"}


def recover_interrupted(brainiac_home: Path, run: Runner) -> Optional[dict[str, Any]]:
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
    if journal.get("full_update"):
        return recover_full_update(brainiac_home, journal)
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
        if check.get("version") and journal.get("from_version") and (
                check["version"] != journal["from_version"] and not scheduled.same_job_inputs(journal, brainiac_home, job_vaults)):
            mark_job_refresh(brainiac_home, check["version"])
        discard(brainiac_home)
        return {"interrupted": True, "recovered": True,
                "action": "kept the engine on disk", "check": check}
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
    from ..config import vault_slug8
    import hashlib
    # The installers name the job after this vault's path; the Windows one
    # hashes the path as typed, without resolving it.
    slugs = {vault_slug8(vault),
             hashlib.sha256(str(vault).rstrip("\\").encode()).hexdigest()[:8]}
    prefix = ("brain-daily-brief-" if os.name == "nt" else "com.brainiac.nightly."
              if sys.platform == "darwin" else "brainiac-nightly-")
    if label not in {prefix + s for s in slugs}:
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
        from ..config import nightly_plist_path
        plist_path = nightly_plist_path(vault)
        if not plist_path.is_file():
            return {}
        data = plistlib.loads(plist_path.read_bytes())
        ev = data.get("EnvironmentVariables") or {}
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
                 python_executable: Optional[str] = None) -> dict[str, Any]:
    """Run the new engine's registrar again for each vault, so the installed
    job matches the engine. The pending record is written FIRST and dropped
    only when every vault succeeded, so a failure is retried by the next
    `brain update`. The scheduled job itself only records it: it cannot
    replace the job it runs in."""
    from ..atomic_temp import write_text_atomic
    pending = brainiac_home / PENDING_NAME
    try:
        vaults = job_vaults(brainiac_home)
    except JobStateUnknown as exc:
        write_text_atomic(pending, json.dumps({"version": version, "vaults": exc.vaults}))
        return {"status": "pending", "unknown": exc.vaults,
                "reason": "the scheduler could not say whether these jobs exist"}
    if not vaults:
        pending.unlink(missing_ok=True)
        return {"status": "skipped", "reason": "no vault with an installed job"}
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
            # Security-findings #1: isolated mode (-I) for venvs; -E -P for pip --user /
            # editable (env_dir is None) so USER_SITE stays importable without cwd on path.
            if env_dir is None:
                py_bin = Path(python_executable or sys.executable)
                py_flags = (
                    ["-E", "-P", "-c", _REGISTER]
                    if sys.version_info >= (3, 11)
                    else ["-E", "-c", _REGISTER]
                )
            else:
                py_bin = _env_python(env_dir)
                py_flags = ["-I", "-c", _REGISTER]
            proc = run(
                [str(py_bin), *py_flags],
                env=env,
                cwd=str(brainiac_home),
                timeout=600,
            )
            report = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            proc, report = None, {"error": f"{type(exc).__name__}: {exc}"}
        applied = report.get("apply_result")
        ok = (isinstance(applied, dict) and applied.get("exit_code") == 0
              and report.get("registered_after_apply") is True)
        results.append({"vault": vault, "ok": ok, "state": report.get("state"),
                        "detail": (report.get("error") or (applied if not ok else "")
                                   or (proc.stderr[-300:] if proc is not None else ""))})
    if all(r["ok"] for r in results):
        pending.unlink(missing_ok=True)
        return {"status": "done", "vaults": results}
    return {"status": "failed", "vaults": results,
            "reason": "kept pending: the next `brain update` tries again"}


def job_refresh_pending(brainiac_home: Path) -> bool:
    return (brainiac_home / PENDING_NAME).is_file()
