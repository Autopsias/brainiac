#!/usr/bin/env python3
"""WD-01 — the off-host watchdog of last resort's LOCAL check-logic.

If launchd itself dies (or its plists get wiped), the brain-nightly umbrella
— and the synthesis-heartbeat check running INSIDE it (WATCHDOG-01, commit
d28c0ce) — die with it. This script is the OTHER scheduling substrate's
runnable check: for every HOST vault registered in
``~/.brainiac/workspaces.json``, it reads the local health-history +
synthesis-state files (never mutates anything) and fires ONE macOS
notification if any vault has gone quiet — silent otherwise.

LOCAL-first (owner decision 2026-07-12): the off-host CLOUD leg (a Claude
`/schedule` routine reading this remotely, weekly) is DEFERRED — verified
via the `schedule` skill's own documentation that a cloud routine "cannot
access local files, local services, or local environment variables"; there
is no remote-export transport yet to get this data there. This script is
what a human runs periodically today (cron/manual/`/brainiac-health`-
adjacent habit) and is also exactly what the SPEC'd `/schedule` routine's
prompt would invoke once a remote-read channel exists — see
docs/operations/wd01-offhost-watchdog-spec.md.

Stdlib-only, mirrors the brainiac-health skill's repo-fallback import
pattern (works whether `brain` is pip/uv/pipx-installed, or only present as
a repo checkout) so it never hard-crashes just because it can't see the
package the "normal" way.

Usage:
    python3 scripts/offhost_watchdog_check.py                # every registered host vault
    python3 scripts/offhost_watchdog_check.py <vault> [...]   # override/add specific vaults
    python3 scripts/offhost_watchdog_check.py --json          # machine-readable, no notification side effect noise
    python3 scripts/offhost_watchdog_check.py --no-notify      # compute findings, never call osascript (dry-run/evidence)
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any


def _find_repo_src(start: Path) -> Path | None:
    cur = start.resolve()
    for _ in range(8):
        if (cur / "pyproject.toml").is_file() and (cur / "src" / "brain").is_dir():
            return cur / "src"
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _load_maintenance(repo_src: Path | None) -> Any | None:
    """Prefer a discoverable repo checkout (this script's own location is
    normally IN one); fall back to whatever `brain` is already importable
    from the ambient interpreter. Never raises — a caller degrades to
    "cannot check" rather than crashing."""
    if repo_src is not None:
        sys.path.insert(0, str(repo_src))
    try:
        import brain.maintenance as m  # noqa: PLC0415
    except ImportError:
        return None
    return m if hasattr(m, "offhost_watchdog_findings") else None


def _load_care_check() -> Any | None:
    """Load the sibling stdlib-only care monitor without importing `brain`."""
    sibling = Path(__file__).resolve().with_name("brainiac-care-check.py")
    if not sibling.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("brainiac_care_check", sibling)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod if hasattr(mod, "check_vault") else None
    except Exception:  # noqa: BLE001 — fail-open to engine check if sibling unreadable
        return None


def _registered_host_vaults(repo_src: Path | None) -> list[str]:
    home_override = os.environ.get("BRAINIAC_HOME", "").strip()
    if repo_src is not None and not home_override:
        tools_dir = repo_src.parent / "tools"
        if (tools_dir / "workspace_registry.py").is_file():
            sys.path.insert(0, str(tools_dir))
            try:
                import workspace_registry as _wr  # noqa: PLC0415  # ty: ignore[unresolved-import]

                return sorted({e["vault_path"] for e in _wr.list_entries(target="host")})
            except Exception:  # fail-open: registry import is optional; falls through to the JSON file  # noqa: BLE001 — falls through to reading the registry JSON file
                pass
    base = Path(home_override).expanduser() if home_override else Path.home() / ".brainiac"
    registry_path = base / "workspaces.json"
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("entries", []) if isinstance(data, dict) else []
    return sorted({e["vault_path"] for e in entries
                   if isinstance(e, dict) and e.get("target") == "host" and e.get("vault_path")})


def _care_findings_for_vault(
    care_mod: Any | None, vault: Path, *, dry_run: bool,
) -> tuple[list[str], list[tuple[Path, str | None, str]]]:
    """Return ``(all_findings, pending_care_notifications)`` for one vault."""
    if care_mod is None:
        return [], []
    res = care_mod.check_vault(vault, trigger="scheduled", dry_run=dry_run)
    status = res.get("status")
    if status == "incident":
        elapsed = res.get("awake_elapsed_seconds")
        elapsed_txt = (f"{elapsed}s" if elapsed is not None
                       else f">={res.get('awake_elapsed_min_seconds', '?')}s")
        inc = res.get("incident") or {}
        iid = inc.get("incident_id")
        label = iid or "care-monitor:job_stopped_stale"
        msg = f"{vault}: scheduled care stopped ({elapsed_txt} awake, incident {label})"
        pending = (
            [(vault, iid, msg)]
            if inc.get("status") == "open" and not inc.get("notified_at")
            else []
        )
        return [msg], pending
    if status == "degraded":
        msg = f"{vault}: care monitor state degraded ({res.get('reason_code')})"
        return [msg], [(vault, None, msg)]
    return [], []


def _deliver_notifications(
    m: Any | None,
    care_mod: Any | None,
    engine_notifiable: list[str],
    care_pending: list[tuple[Path, str | None, str]],
) -> None:
    if m is None:
        return
    claim_fn = getattr(care_mod, "claim_incident_notification", None) if care_mod is not None else None
    release_fn = getattr(care_mod, "release_incident_notification", None) if care_mod is not None else None
    claimed: list[tuple[Path, str, str | None]] = []
    care_msgs: list[str] = []
    for vp, iid, msg in care_pending:
        if iid and claim_fn is not None:
            token = claim_fn(vp, iid)
            if token is not None:
                claimed.append((vp, iid, token if isinstance(token, str) else None))
                care_msgs.append(msg)
        else:
            care_msgs.append(msg)
    notifiable = engine_notifiable + care_msgs
    if not notifiable:
        return
    text = notifiable[0] if len(notifiable) == 1 else f"{len(notifiable)} watchdog finding(s) — see logs"
    try:
        m.fire_notification(text, title="Brainiac off-host watchdog")
    except Exception:
        if release_fn is not None:
            for vp, iid, token in claimed:
                release_fn(vp, iid, claim_token=token)
        raise


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("vaults", nargs="*", help="override/add specific vault paths")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--no-notify", action="store_true",
                        help="compute findings only — never call osascript (dry-run/evidence)")
    parser.add_argument("--dry-run", action="store_true",
                        help="evaluate care monitor without writing incident state")
    args = parser.parse_args(argv[1:])

    repo_src = _find_repo_src(Path(__file__))  # fix [7]: resolve once, pass down
    m = _load_maintenance(repo_src)
    care_mod = _load_care_check()
    if m is None and care_mod is None:
        doc = {"status": "broken", "reason": "brain.maintenance and brainiac-care-check.py unavailable"}
        print(json.dumps(doc, indent=2) if args.json else f"BROKEN: {doc['reason']}")
        return 2

    vaults = args.vaults or _registered_host_vaults(repo_src)
    if not vaults:
        doc = {"status": "no-vaults", "reason": "no host vault registered in "
               "~/.brainiac/workspaces.json and none passed as an argument"}
        print(json.dumps(doc, indent=2) if args.json else f"NO-VAULTS: {doc['reason']}")
        return 0  # nothing to watch yet is not a breach

    all_findings: dict[str, list[str]] = {}
    engine_notifiable: list[str] = []
    care_pending: list[tuple[Path, str | None, str]] = []
    for v in vaults:
        vp = Path(v)
        engine_items = list(m.offhost_watchdog_findings(vp)) if m is not None else []
        care_items, care_notify = _care_findings_for_vault(care_mod, vp, dry_run=args.dry_run)
        all_findings[v] = engine_items + care_items
        engine_notifiable.extend(engine_items)
        care_pending.extend(care_notify)

    flat = [f for fs in all_findings.values() for f in fs]
    breached = bool(flat)
    # Fix [5]: --json implies no-notify (the help promises "no notification
    # side effect noise") — a machine-readable read must never also push a
    # macOS notification, and silent runs must not consume pending notifications.
    if not args.no_notify and not args.json and not args.dry_run:
        _deliver_notifications(m, care_mod, engine_notifiable, care_pending)

    if m is None and not breached:
        reason = "brain.maintenance unavailable; heartbeat and synthesis checks skipped"
        doc = {
            "status": "broken",
            "reason": reason,
            "engine_available": False,
            "findings": all_findings,
        }
        print(json.dumps(doc, indent=2) if args.json else f"BROKEN: {reason}")
        return 2

    if args.json:
        out: dict[str, Any] = {
            "status": "breach" if breached else "healthy",
            "findings": all_findings,
        }
        if m is None:
            out["engine_available"] = False
        print(json.dumps(out, indent=2))
    elif breached:
        print(f"BREACH — {len(flat)} finding(s):")
        for f in flat:
            print(f"  - {f}")
    else:
        print(f"HEALTHY — {len(vaults)} vault(s) checked, no findings")

    return 1 if breached else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
