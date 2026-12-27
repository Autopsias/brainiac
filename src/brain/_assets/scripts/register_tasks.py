#!/usr/bin/env python3
"""register_tasks.py — idempotent cross-client scheduled-task registrar (CUT-04 / s07).

Reads routines/manifest.json and emits per-client registration steps for the
two task classes the persistence budget (routines/manifest.json locked_counts)
allows:

  HOST leg  — the ONE locked OS-scheduled task (`brain-nightly`, manifest id
              "brain-nightly", command `brain maintain --json`). Registers via
              macOS launchd or Windows Task Scheduler, reusing the existing
              installer scripts (Linux: a systemd user timer,
              install-brief-linux.sh). list-then-create-or-update: never blindly
              re-registers without first checking what's there.

  COWORK leg — the manifest's vm_eligible ON-INVOKE tasks (promotion-scan,
              ingestion-digest-weekly's on-demand form). autoresearch-cascade
              moved to host-only in AUT-04/s11 (needs the dev repo's eval/ +
              src/, not something a Cowork VM session can run).
              These are NEVER auto-firing: routines/manifest.json locked_counts locks the
              Cowork/VM OS-scheduled-task count at exactly 0, so this leg
              never emits a cron_expression. It emits ONE paste-ready prompt
              a human pastes into a Cowork chat session; the prompt itself
              instructs the agent inside Cowork to register POKE-ONLY
              triggers (list_scheduled_tasks -> create_scheduled_task only if
              absent, else update_scheduled_task to adopt -- never
              delete_scheduled_task, retire via enabled:false).

Default mode is --dry-run: read-only on the host (a `launchctl list` /
`schtasks` probe is harmless) and the Cowork leg is ALWAYS just printed text
-- this script has no way to reach Cowork's MCP tools from the Mac host, so
"apply" for that leg is "paste the printed prompt into a Cowork chat
yourself". --apply only changes behaviour for the HOST leg (it invokes the
existing idempotent installer script).

Usage:
    python3 scripts/register_tasks.py --dry-run                  # default-safe report
    python3 scripts/register_tasks.py --apply --client host      # actually install
    python3 scripts/register_tasks.py --dry-run --client cowork  # just print the prompt
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MANIFEST = REPO_ROOT / "routines" / "manifest.json"

LEGACY_MAC_LABEL = "com.profile-a-brain.daily-brief"  # pre-per-vault SHARED label; install-brief-mac.sh migrates away from it
WIN_TASK_NAME = "brain-daily-brief"
SYNTHESIS_MAC_LABEL = "com.brainiac.synthesis"  # ONE per host (not per vault) — brain-synthesis.sh iterates every registered vault
CARE_MAC_LABEL = "com.brainiac.care"  # ONE per host, opt-in only — independent stdlib care monitor & handoff runner
CARE_LINUX_UNIT = "brainiac-care"
CARE_WIN_TASK_NAME = "brain-care-monitor"


def _vault_slug8(vault: str | None) -> str | None:
    """8-hex per-vault id. Prefers brain.config.vault_slug8 (source of truth);
    falls back to the same sha256(realpath)[:8] if brain isn't importable."""
    if not vault:
        return None
    try:
        from brain.config import vault_slug8
        return vault_slug8(vault)
    except Exception:  # noqa: BLE001 — computes the same sha256(realpath)[:8] slug locally
        import hashlib
        import os
        return hashlib.sha256(
            os.path.realpath(os.path.expanduser(vault)).encode()
        ).hexdigest()[:8]


def mac_label(vault: str | None) -> str:
    """Preserve an existing per-vault label, including one from before a move."""
    if vault:
        try:
            from brain.config import nightly_label
            return nightly_label(vault)
        except ImportError:
            pass
    slug = _vault_slug8(vault)
    return f"com.brainiac.nightly.{slug}" if slug else "com.brainiac.nightly.<BRAIN_VAULT-unset>"


def win_task_name(vault: str | None) -> str:
    """Per-vault Windows task name (same clobber fix as the macOS label)."""
    slug = _vault_slug8(vault)
    return f"{WIN_TASK_NAME}-{slug}" if slug else WIN_TASK_NAME


def load_manifest(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        d = json.load(f)
    locked = d.get("locked_counts", {})
    # THE LOCK, amended 2026-07-11 and 2026-07-20 (owner ruling): host budget is 3 --
    # brain-nightly (maintenance umbrella) + brain-synthesis-weekly (weekly
    # model-backed kb-curator session) + opt-in brain-care (independent stdlib
    # care monitor & repair-handoff runner). VM stays 0.
    if locked.get("host_os_scheduled") != 3 or locked.get("vm_os_scheduled") != 0:
        raise SystemExit(
            "manifest locked_counts do not match THE LOCK "
            f"(host=3, vm=0) -- got {locked}. Refusing to register against an "
            "unratified budget. Amend routines/manifest.json locked_counts first."
        )
    return d


def find_task(manifest: dict, task_id: str) -> dict:
    for t in manifest["tasks"]:
        if t["id"] == task_id:
            return t
    raise SystemExit(f"manifest has no task id={task_id!r}")


# --------------------------------------------------------------------------
# HOST leg
# --------------------------------------------------------------------------

def host_probe_mac(label: str) -> tuple[bool, str]:
    """Return (already_registered, detail) by listing this vault's per-vault
    launchd label, read-only."""
    if not shutil.which("launchctl"):
        return False, "launchctl not found (not on macOS, or PATH issue)"
    try:
        out = subprocess.run(
            ["launchctl", "list", label],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as exc:  # pragma: no cover - defensive  # noqa: BLE001 — returns not-registered with the probe error as detail
        return False, f"launchctl probe failed: {exc}"
    if out.returncode == 0:
        return True, out.stdout.strip() or "(label found, no detail)"
    return False, f"label {label!r} not currently loaded"


def host_probe_windows(task_name: str) -> tuple[bool, str]:
    """Return (already_registered, detail) by listing this vault's per-vault
    Task Scheduler task, read-only."""
    if not shutil.which("schtasks") and not shutil.which("powershell"):
        return False, "schtasks/powershell not found (not on Windows, or PATH issue)"
    cmd = ["schtasks", "/Query", "/TN", task_name] if shutil.which("schtasks") else [
        "powershell", "-NonInteractive", "-Command",
        f"Get-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue",
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except Exception as exc:  # pragma: no cover - defensive  # noqa: BLE001 — returns not-registered with the probe error as detail
        return False, f"Task Scheduler probe failed: {exc}"
    if out.returncode == 0 and out.stdout.strip():
        return True, out.stdout.strip().splitlines()[0]
    return False, f"task {task_name!r} not currently registered"


def linux_unit(vault: str | None) -> str:
    """Per-vault systemd user unit name (timer + service), same slug as macOS."""
    slug = _vault_slug8(vault)
    return f"brainiac-nightly-{slug}" if slug else "brainiac-nightly-<BRAIN_VAULT-unset>"


def host_probe_linux(unit: str) -> tuple[bool | None, str]:
    """(already_registered, detail); None = no systemd user manager (unsupported)."""
    if not shutil.which("systemctl"):
        return None, "systemctl not found (no systemd user service manager)"
    try:
        env = subprocess.run(["systemctl", "--user", "show-environment"],
                             capture_output=True, text=True, timeout=10)
        if env.returncode != 0:
            return None, f"no systemd user service manager: {env.stderr.strip() or 'systemctl --user failed'}"
        enabled = subprocess.run(["systemctl", "--user", "is-enabled", f"{unit}.timer"],
                                 capture_output=True, text=True, timeout=10)
        active = subprocess.run(["systemctl", "--user", "is-active", f"{unit}.timer"],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"systemctl probe failed: {exc}"
    if enabled.returncode == 0 and active.returncode == 0:
        return True, f"{unit}.timer enabled and active"
    return False, (f"timer {unit}.timer is {enabled.stdout.strip() or 'not enabled'}"
                   f" / {active.stdout.strip() or 'not active'}")


def care_state(vault: str | None, registered: bool) -> str:
    """ready | pending-first-run | not-registered for a supported host.

    `ready` needs a success that `brain alerts` counts too (this computer's own
    records first, then the vault's), never the probe alone."""
    if not registered:
        return "not-registered"
    if not vault:
        return "pending-first-run"
    try:
        from brain.alerts.scheduled import counted_success
        ready = counted_success(Path(vault))[0] is not None
    except Exception:  # noqa: BLE001 — no proof of a success, so never "ready"
        ready = False
    return "ready" if ready else "pending-first-run"


def _stamp_enrollment(vault: str) -> None:
    """The same stamp on this computer's own enrollment, which a VM cannot write.
    It never looks at the mounted record, so nothing there can prevent it."""
    import stat
    import time
    try:
        from brain._support.launch_jobs import _atomic_write_owned
        from brain.alerts.scheduled import _care_record_path, _number, _read_plain_json, clock_stamp
        path = _care_record_path(Path(vault), "enrollment")
        data = _read_plain_json(path) if path is not None else None
        if path is None or data is None or "awake_clock" in data:
            return
        epoch = _number(data.get("registered_epoch"))
        if epoch is None or abs(time.time() - epoch) >= 300:
            return
        data["awake_clock"] = clock_stamp(now=epoch)
        if data["awake_clock"] is not None:  # Windows has no awake clock
            payload = (json.dumps(data, sort_keys=True) + "\n").encode("utf-8")
            _atomic_write_owned(path, payload, stat.S_IMODE(path.stat().st_mode), vault)
    except (ImportError, OSError, ValueError):
        return


def stamp_registration(vault: str | None) -> None:
    """Add the awake clock to the registration records the installer just wrote,
    so `brain alerts` can count awake time exactly from it (sleep before
    registration no longer hides the alert). Best effort: without it the alert
    counts wall time from the enrollment, or its lower bound from the mounted record."""
    import secrets
    import time
    if vault:
        _stamp_enrollment(vault)
    path = Path(vault or "", ".brain", "scheduled-registration.json")
    try:
        from brain.alerts.scheduled import clock_stamp
        data = json.loads(path.read_text(encoding="utf-8"))
        fresh = abs(time.time() - float(data["registered_epoch"])) < 300
        if not vault or "awake_clock" in data or not fresh:
            return
        data["awake_clock"] = clock_stamp(now=float(data["registered_epoch"]))
        tmp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
        tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
        tmp.replace(path)
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        return


def _synthesis_declined() -> bool:
    import os
    home = os.environ.get("BRAINIAC_HOME") or str(Path.home() / ".brainiac")
    return Path(home, "synthesis-declined").is_file()


def _care_monitor_enrolled() -> bool:
    import os
    home = os.environ.get("BRAINIAC_HOME") or str(Path.home() / ".brainiac")
    marker = Path(home, "care-monitor-enrolled")
    return marker.is_file() and not marker.is_symlink()


def care_monitor_host_report(manifest: dict, system: str) -> dict:
    """Probe/report the THIRD locked host task (opt-in brain-care monitor &
    repair-handoff runner, host_os_scheduled=3 under owner ruling 2026-07-20).
    Requires explicit enrollment (BRAIN_CARE_MONITOR=on); existing installs
    without consent stay opt-in-not-enrolled."""
    care = find_task(manifest, "brain-care")
    enrolled = _care_monitor_enrolled()
    rep: dict = {
        "task_id": care["id"],
        "command": care["command"],
        "opt_in": True,
        "enrolled": enrolled,
    }
    if system == "Darwin":
        rep["label"] = CARE_MAC_LABEL
        already, detail = host_probe_mac(CARE_MAC_LABEL)
        rep["already_registered"] = already
        rep["probe_detail"] = detail
        rep["install_script"] = str(REPO_ROOT / "scripts" / "install-brief-mac.sh")
        rep["runtime_script"] = str(REPO_ROOT / "scripts" / "brainiac-care-check.py")
    elif system == "Linux":
        rep["label"] = CARE_LINUX_UNIT
        already, detail = host_probe_linux(CARE_LINUX_UNIT)
        rep["already_registered"] = already
        rep["probe_detail"] = detail
        rep["install_script"] = str(REPO_ROOT / "scripts" / "install-brief-linux.sh")
        rep["runtime_script"] = str(REPO_ROOT / "scripts" / "brainiac-care-check.py")
    elif system == "Windows":
        rep["label"] = CARE_WIN_TASK_NAME
        already, detail = host_probe_windows(CARE_WIN_TASK_NAME)
        rep["already_registered"] = already
        rep["probe_detail"] = detail
        rep["install_script"] = str(REPO_ROOT / "scripts" / "install-brief-windows.ps1")
        rep["runtime_script"] = str(REPO_ROOT / "scripts" / "brainiac-care-check.py")
    else:
        rep["already_registered"] = None
        rep["probe_detail"] = f"unsupported host OS {system!r} for care monitor"
    if not enrolled and not rep.get("already_registered"):
        rep["state"] = "opt-in-not-enrolled"
    elif rep.get("already_registered"):
        rep["state"] = "registered"
    else:
        rep["state"] = "not-registered"
    return rep


def synthesis_host_report(manifest: dict, system: str) -> dict:
    """Probe/report the SECOND locked host task (brain-synthesis-weekly,
    launchd label com.brainiac.synthesis). install-brief-mac.sh installs BOTH
    tasks in one run, so there is no separate apply step here — this block
    exists so a dry-run visibly accounts for the full host budget (THE LOCK,
    host=2), never just the nightly."""
    synthesis = find_task(manifest, "brain-synthesis-weekly")
    rep: dict = {
        "task_id": synthesis["id"],
        "command": synthesis["command"],
    }
    if system == "Darwin":
        rep["label"] = SYNTHESIS_MAC_LABEL
        already, detail = host_probe_mac(SYNTHESIS_MAC_LABEL)
        rep["already_registered"] = already
        rep["probe_detail"] = detail
        rep["install_script"] = str(REPO_ROOT / "scripts" / "install-brief-mac.sh")
        rep["runtime_script"] = str(REPO_ROOT / "scripts" / "brain-synthesis.sh")
        rep["note"] = "installed by the same install-brief-mac.sh run as brain-nightly"
        if _synthesis_declined() and not already:
            rep["state"] = "disabled"  # the owner said no to paid synthesis (BRAIN_SYNTHESIS=off)
    else:
        rep["already_registered"] = None
        rep["probe_detail"] = (
            f"no synthesis registration leg for host OS {system!r} yet "
            "(macOS launchd only; run scripts/brain-synthesis.sh via your scheduler by hand)"
        )
    return rep


def _register_linux(report: dict, *, apply: bool) -> None:
    """The Linux (systemd user timer) part of register_host_leg."""
    vault = subprocess_env_brain_vault()
    # Resolve before the installer runs with cwd=REPO_ROOT: a relative or ~ path
    # would otherwise name a different vault there.
    vault = os.path.realpath(os.path.expanduser(vault)) if vault else vault
    report["vault"] = vault
    unit = linux_unit(vault)
    report["label"] = unit
    already, detail = host_probe_linux(unit)
    report["already_registered"] = already
    report["probe_detail"] = detail
    report["install_script"] = str(REPO_ROOT / "scripts" / "install-brief-linux.sh")
    if already is None:
        report["state"] = "unsupported"
        report["action"] = "n/a"
        report["apply_result"] = "SKIPPED — " + detail
    else:
        report["action"] = "update (re-install)" if already else "create"
        if not apply:
            report["apply_result"] = "DRY-RUN — would run: bash " + report["install_script"]
        elif not vault:
            report["apply_result"] = "SKIPPED — BRAIN_VAULT not set; export BRAIN_VAULT=<path> and re-run --apply"
        else:
            env = {**_os_environ(), "BRAIN_VAULT": vault}
            # relative folders mean the caller's directory, not the cwd below
            for name in ("BRAIN_APP_DATA_DIR", "BRAIN_INDEX_DIR", "BRAINIAC_HOME", "BRAIN_LOG_DIR"):
                if env.get(name):
                    env[name] = os.path.abspath(os.path.expanduser(env[name]))
            proc = subprocess.run(
                ["bash", report["install_script"]],
                cwd=REPO_ROOT, env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
            )
            report["apply_result"] = {
                "exit_code": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }


def register_host_leg(manifest: dict, *, apply: bool) -> dict:
    nightly = find_task(manifest, "brain-nightly")
    system = platform.system()  # "Darwin" | "Windows" | "Linux"
    report: dict = {
        "task_id": nightly["id"],
        "command": nightly["command"],
        "detected_os": system,
        "apply": apply,
        # ALL locked host tasks (host_os_scheduled=3): nightly stays flat,
        # weekly synthesis and opt-in care monitor are reported alongside.
        "synthesis": synthesis_host_report(manifest, system),
        "care_monitor": care_monitor_host_report(manifest, system),
    }

    if system == "Darwin":
        vault = subprocess_env_brain_vault()
        report["vault"] = vault
        label = mac_label(vault)
        report["label"] = label
        already, detail = host_probe_mac(label)
        report["already_registered"] = already
        report["probe_detail"] = detail
        report["action"] = "update (re-install, picks up the new `brain maintain` body)" if already else "create"
        report["install_script"] = str(REPO_ROOT / "scripts" / "install-brief-mac.sh")
        if apply:
            if not vault:
                report["apply_result"] = "SKIPPED — BRAIN_VAULT not set; export BRAIN_VAULT=<path> and re-run --apply"
            else:
                proc = subprocess.run(
                    ["bash", report["install_script"]],
                    cwd=REPO_ROOT, env={**_os_environ(), "BRAIN_VAULT": vault},
                    capture_output=True, text=True, timeout=60,
                )
                report["apply_result"] = {
                    "exit_code": proc.returncode,
                    "stdout": proc.stdout.strip(),
                    "stderr": proc.stderr.strip(),
                }
        else:
            report["apply_result"] = "DRY-RUN — would run: bash " + report["install_script"]

    elif system == "Windows":
        vault = subprocess_env_brain_vault()
        report["vault"] = vault
        task_name = win_task_name(vault)
        report["label"] = task_name
        already, detail = host_probe_windows(task_name)
        report["already_registered"] = already
        report["probe_detail"] = detail
        report["action"] = "update (Register-ScheduledTask -Force is idempotent — re-running re-points the task at the new `brain maintain` body)" if already else "create"
        report["install_script"] = str(REPO_ROOT / "scripts" / "install-brief-windows.ps1")
        # Symmetric with the Darwin leg above: we are ON Windows here
        # (platform.system() said so), so --apply must actually register the
        # task. It previously only ever printed a command -- and one carrying
        # a Mac-authored excuse ("cannot be driven from this Mac host") plus a
        # repo-relative path that a PyPI install does not have, so a Windows
        # user was told to run a file they had no copy of and ended up with no
        # scheduled task at all (enterprise pilot, 2026-07-29).
        # -ExecutionPolicy Bypass scopes to THIS process only; it never
        # changes the machine or user policy. Task Scheduler registration in
        # the user context needs no elevation.
        argv = [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", report["install_script"], "-VaultPath", vault or "",
        ]
        if apply:
            if not vault:
                report["apply_result"] = (
                    "SKIPPED - BRAIN_VAULT not set; set BRAIN_VAULT=<path> and re-run --apply")
            else:
                try:
                    proc = subprocess.run(
                        argv, cwd=REPO_ROOT, env=_os_environ(),
                        capture_output=True, text=True, timeout=120,
                    )
                    report["apply_result"] = {
                        "exit_code": proc.returncode,
                        "stdout": proc.stdout.strip(),
                        "stderr": proc.stderr.strip(),
                    }
                except (OSError, subprocess.SubprocessError) as exc:
                    report["apply_result"] = {
                        "exit_code": 1, "stdout": "",
                        "stderr": f"{type(exc).__name__}: {exc}",
                    }
        else:
            report["apply_result"] = "DRY-RUN - would run: " + " ".join(argv)

    elif system == "Linux":
        _register_linux(report, apply=apply)

    else:
        report["state"] = "unsupported"
        report["already_registered"] = None
        report["probe_detail"] = f"unsupported/undetected host OS for this leg: {system}"
        report["action"] = "n/a"
        report["apply_result"] = "SKIPPED — host leg targets macOS (launchd), Windows (Task Scheduler) or Linux (systemd user timer) only"

    if system in ("Darwin", "Windows") or (system == "Linux" and report.get("already_registered") is not None):
        result = report.get("apply_result")
        registered = bool(report.get("already_registered"))
        if isinstance(result, dict):
            # An install ran: only a fresh probe proves the job is loaded now.
            probe = {"Darwin": host_probe_mac, "Windows": host_probe_windows}.get(system, host_probe_linux)
            registered = bool(result.get("exit_code") == 0 and probe(report["label"])[0])
            report["registered_after_apply"] = registered
            if result.get("exit_code") == 0:
                stamp_registration(report.get("vault"))
        report["state"] = care_state(report.get("vault"), registered)
    return report


def subprocess_env_brain_vault() -> str | None:
    import os
    return os.environ.get("BRAIN_VAULT")


def _os_environ() -> dict:
    import os
    return dict(os.environ)


# --------------------------------------------------------------------------
# COWORK leg — paste-ready, idempotent, POKE-ONLY (never cron — budget=0)
# --------------------------------------------------------------------------

def cowork_task_block(task: dict) -> str:
    trigger_name = f"brain-{task['id']}"
    cmd = task["command"].strip()
    return f"""### `{trigger_name}` — {task['id']}

**Manifest source:** routines/manifest.json id `{task['id']}` (disposition: {task['disposition']}, cadence: {task['cadence']})

Idempotent registration steps for this trigger:
1. Call `list_scheduled_tasks` and search for a task/trigger named `{trigger_name}`.
2. If ABSENT: call `create_scheduled_task` with name=`{trigger_name}`. Do **NOT**
   set a cron/schedule expression — leave it poke-only / fire-on-demand. The
   locked persistence budget (routines/manifest.json locked_counts, THE LOCK) caps
   Cowork/VM OS-scheduled-task count at exactly **0**; this trigger exists only
   so the prompt below can be re-fired by name instead of retyped.
3. If PRESENT: call `update_scheduled_task` on the existing entry to adopt /
   refresh its prompt body to the block below (do not create a duplicate).
4. **Never call `delete_scheduled_task`.** To retire this trigger later, call
   `update_scheduled_task(enabled=false)` instead.
5. **#29022 caveat:** `create_scheduled_task` is sometimes not injected by the
   MCP layer (silently no-ops). After step 2, re-run `list_scheduled_tasks`
   and confirm `{trigger_name}` now appears. If it does not, fall back to the
   Cowork Schedule UI and register the same prompt body manually.

**Trigger prompt body (what `{trigger_name}` runs when manually fired):**

```
{cmd}
```

PF-02 export-egress gate (docs/operations/egress-provider-posture.md) — already satisfied
by this block: every `brain` call above carries `--max-tier Internal`; no
personal names appear (role-title only); this is a read/draft operation, not a
`brain project`-style export, so no `brain snapshot` step is required before it
— but if you extend this trigger to ship results outside the Cowork session
(an email, a doc, a paste to another tool), run `brain snapshot` first and
record the gate evidence per export-egress-gate.md Step D before doing so.
"""


def build_cowork_prompt(manifest: dict) -> str:
    vm_tasks = [t for t in manifest["tasks"] if t.get("vm_eligible")]
    blocks = "\n".join(cowork_task_block(t) for t in vm_tasks)
    return f"""# Paste-ready Cowork registrar prompt — brain on-invoke VM tasks (s07 / TSK-04)

Paste this entire block into a Cowork chat session that has the
scheduled-tasks MCP tools available (`list_scheduled_tasks`,
`create_scheduled_task`, `update_scheduled_task`). It registers
{len(vm_tasks)} POKE-ONLY triggers — none of them auto-fire on a cron, so
this paste never increases the Cowork/VM OS-scheduled-task count above the
locked **0** (routines/manifest.json locked_counts). They exist purely so the
analyst can re-fire a named, idempotently-registered prompt instead of
retyping it.

Before registering anything, confirm `BRAIN_VAULT` (or the projected
`brain --vault` path the Cowork sandbox uses) is set in the trigger's own
command lines, not assumed from the session environment — Cowork sessions are
ephemeral and do not inherit a persistent shell profile.

For EACH of the {len(vm_tasks)} tasks below, run the 5-step idempotent
sequence (list -> create-if-absent / update-if-present -> never delete):

{blocks}
---
**Summary you should report back after running this:** which of the
{len(vm_tasks)} triggers were CREATED vs UPDATED (adopted), and whether the
#29022 verify-after-create check passed for each, or required the Schedule UI
fallback.
"""


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    p.add_argument("--client", choices=["host", "cowork", "all"], default="all")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="default: report-only, no mutation (host leg probe is read-only; Cowork leg is always just printed text)")
    mode.add_argument("--apply", action="store_true", help="HOST leg only: actually invoke the installer script. Cowork leg is unaffected (this script cannot reach Cowork's MCP tools)")
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON instead of human text")
    p.add_argument("--save-cowork-prompt", default=None, help="also write the Cowork paste-prompt to this file path")
    args = p.parse_args(argv)

    apply = bool(args.apply)  # dry-run is the default whenever --apply is absent

    manifest = load_manifest(Path(args.manifest))

    out: dict = {"manifest": args.manifest, "apply": apply, "client": args.client}

    if args.client in ("host", "all"):
        out["host"] = register_host_leg(manifest, apply=apply)

    if args.client in ("cowork", "all"):
        prompt = build_cowork_prompt(manifest)
        out["cowork"] = {
            "vm_eligible_tasks": [t["id"] for t in manifest["tasks"] if t.get("vm_eligible")],
            "prompt": prompt,
        }
        if args.save_cowork_prompt:
            dest = Path(args.save_cowork_prompt)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(prompt, encoding="utf-8")
            out["cowork"]["saved_to"] = str(dest)

    if args.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        print(f"=== register_tasks.py — mode={'APPLY' if apply else 'DRY-RUN'} client={args.client} ===\n")
        if "host" in out:
            h = out["host"]
            print(f"-- HOST leg ({h['detected_os']}) --")
            print(f"  task: {h['task_id']}  command: {h['command']}")
            print(f"  already_registered: {h.get('already_registered')}  ({h.get('probe_detail')})")
            print(f"  action: {h.get('action')}")
            print(f"  state: {h.get('state')}")
            print(f"  apply_result: {h.get('apply_result')}")
            s = h.get("synthesis")
            if s:
                print(f"  task: {s['task_id']}  command: {s['command']}")
                print(f"  already_registered: {s.get('already_registered')}  ({s.get('probe_detail')})")
            print()
        if "cowork" in out:
            c = out["cowork"]
            print(f"-- COWORK leg — {len(c['vm_eligible_tasks'])} on-invoke task(s): {', '.join(c['vm_eligible_tasks'])} --")
            print(c["prompt"])
            if c.get("saved_to"):
                print(f"(prompt also saved to {c['saved_to']})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
