"""ACCEPT-12 — Autonomous-care monthly counts, status separation, and HTML rendering.

Privacy boundary: NEVER reads or emits note IDs, titles, bodies, vault paths,
vault names, backup destination paths, prompt text, exception payloads, host
or machine identifiers, or user names.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

from . import brief as brief_mod
from .. import config as _config
from ..alerts import care as care_mod
from ..maintenance import care_log as clog
from ..update import state as update_state

_BACKUP_GRACE_DAYS = 7
_TRUST_FAILURE_CODES = care_mod.TRUST_FAILURE_REASON_CODES - frozenset({"feed_expired"})


def _safe_iso_ts(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        dt = datetime.datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith("Z") else text
        )
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_iso_date(raw: Any) -> str | None:
    if not isinstance(raw, str) or len(raw.strip()) < 10:
        return None
    candidate = raw.strip()[:10]
    try:
        return datetime.date.fromisoformat(candidate).isoformat()
    except ValueError:
        return None


def _summarize_notice_incidents(events: list[dict[str, Any]]) -> dict[str, int]:
    """Count unique incident episodes and repeated notices using s01 incident tokens."""
    per_incident: dict[str, int] = {}
    unkeyed = 0
    for ev in events:
        if ev.get("event_type") != "notice_emitted":
            continue
        cnt = int(ev.get("count") or 1)
        tok = ev.get("incident_token")
        if isinstance(tok, str) and tok:
            per_incident[tok] = per_incident.get(tok, 0) + cnt
        else:
            unkeyed += cnt
    repeated = sum(max(0, c - 1) for c in per_incident.values())
    total = sum(per_incident.values()) + unkeyed
    return {
        "total_notices": total,
        "unique_incidents": len(per_incident),
        "repeated_notices": repeated,
        "unkeyed_notices": unkeyed,
    }


def _sum_events(events: list[dict[str, Any]], event_type: str) -> int:
    return sum(
        int(ev.get("count") or 1)
        for ev in events
        if ev.get("event_type") == event_type
    )


def _collect_update_freshness(brainiac_home: Path) -> dict[str, Any]:
    """Read update freshness from host-private state without exposing paths or error text."""
    lookup = update_state.read_lookup_state(brainiac_home)
    ustate = update_state.read_update_state(brainiac_home)
    repeated_failures = 0
    escalated = False
    if isinstance(ustate, dict):
        att = ustate.get("attempts")
        if isinstance(att, int) and not isinstance(att, bool) and att > 0:
            repeated_failures = att
        escalated = bool(ustate.get("escalated"))

    if lookup is None:
        return {
            "status": "unobserved",
            "last_trusted_check_at": None,
            "last_attempt_at": None,
            "reason_code": "unobserved",
            "repeated_failures": repeated_failures,
            "escalated": escalated,
        }
    if lookup.get("corrupt"):
        return {
            "status": "corrupt",
            "last_trusted_check_at": None,
            "last_attempt_at": None,
            "reason_code": "lookup_malformed",
            "repeated_failures": repeated_failures,
            "escalated": escalated,
        }
    cf = lookup.get("consecutive_failures")
    if isinstance(cf, int) and not isinstance(cf, bool) and cf > repeated_failures:
        repeated_failures = cf
    outcome = str(lookup.get("outcome") or "unobserved")
    if outcome not in ("current", "update_available", "lookup_failed"):
        outcome = "unobserved"
    return {
        "status": outcome,
        "last_trusted_check_at": _safe_iso_ts(lookup.get("last_trusted_at")),
        "last_attempt_at": _safe_iso_ts(lookup.get("checked_at")),
        "reason_code": clog.sanitize_reason_code(lookup.get("reason_code")),
        "repeated_failures": repeated_failures,
        "escalated": escalated,
    }


def _collect_trust_status(
    brainiac_home: Path,
    *,
    unverified_installs: int,
) -> dict[str, Any]:
    """Read release trust/eligibility status separately from update freshness."""
    channel = "public"
    pilot_path = brainiac_home / "pilot-enrollment.json"
    if pilot_path.is_file():
        try:
            pdata = json.loads(pilot_path.read_text(encoding="utf-8"))
            if isinstance(pdata, dict) and pdata.get("opt_in_local_only") is True:
                channel = "pilot"
        except (OSError, ValueError):
            pass

    lookup = update_state.read_lookup_state(brainiac_home)
    reason = (
        clog.sanitize_reason_code(lookup.get("reason_code"))
        if isinstance(lookup, dict) else None
    )
    if unverified_installs > 0 or reason in _TRUST_FAILURE_CODES:
        return {
            "status": "unverified_blocked",
            "channel": channel,
            "unverified_installs": unverified_installs,
            "reason_code": reason or "feed_untrusted",
        }
    if isinstance(lookup, dict) and lookup.get("corrupt"):
        return {
            "status": "corrupt",
            "channel": channel,
            "unverified_installs": 0,
            "reason_code": "lookup_malformed",
        }
    if reason == "feed_expired":
        return {
            "status": "expired",
            "channel": channel,
            "unverified_installs": 0,
            "reason_code": "feed_expired",
        }
    if isinstance(lookup, dict) and _safe_iso_ts(lookup.get("last_trusted_at")):
        return {
            "status": "verified",
            "channel": channel,
            "unverified_installs": 0,
            "reason_code": "ok_verified",
        }
    return {
        "status": "unobserved",
        "channel": channel,
        "unverified_installs": 0,
        "reason_code": "unobserved",
    }


def _collect_backup_status(vault: Path, today: datetime.date) -> dict[str, Any]:
    """Read backup verification status separately from update freshness (zero paths)."""
    sched_path = _config.index_dir(vault) / "backup-schedule.json"
    if not sched_path.is_file():
        return {
            "status": "not_configured",
            "scheduled": False,
            "last_verified_at": None,
            "last_success_date": None,
        }
    try:
        sched = json.loads(sched_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "status": "unreadable",
            "scheduled": False,
            "last_verified_at": None,
            "last_success_date": None,
        }
    if not isinstance(sched, dict):
        return {
            "status": "unreadable",
            "scheduled": False,
            "last_verified_at": None,
            "last_success_date": None,
        }
    last_success = _safe_iso_date(sched.get("last_success"))
    last_verified_obj = sched.get("last_verified")
    last_verified_at = None
    if isinstance(last_verified_obj, dict):
        last_verified_at = _safe_iso_ts(
            last_verified_obj.get("created_iso") or last_verified_obj.get("verified_at")
        )
    anchor_date_str = last_success or (_safe_iso_date(last_verified_at) if last_verified_at else None)
    if anchor_date_str is None:
        return {
            "status": "unverified",
            "scheduled": True,
            "last_verified_at": None,
            "last_success_date": None,
        }
    age_days = (today - datetime.date.fromisoformat(anchor_date_str)).days
    if age_days < 0 or age_days >= _BACKUP_GRACE_DAYS:
        status = "stale"
    elif last_verified_at is not None or last_success is not None:
        status = "verified"
    else:
        status = "unverified"
    return {
        "status": status,
        "scheduled": True,
        "last_verified_at": last_verified_at,
        "last_success_date": last_success,
    }


def _field_upgrade_eligibility(
    *,
    observation_status: str,
    update_opportunities: int,
    updates_failed: int,
    unverified_installs: int,
) -> tuple[bool, str]:
    if observation_status != "complete":
        return False, "incomplete_observation"
    if update_opportunities <= 0:
        return False, "no_update_opportunities"
    if unverified_installs > 0:
        return False, "unverified_installs_recorded"
    if updates_failed > 0:
        return False, "update_failures_recorded"
    return True, "substantiated"


def collect_care_summary(
    vault: Path,
    *,
    history: list[dict[str, Any]],
    observed_days: int,
    missing_days: int,
    observation_status: str,
    successful_background_runs: int,
    failed_background_runs: int,
    verified_repairs: int | None,
    interventions: dict[str, Any],
    alerts: dict[str, Any],
    days: int,
    start_date: datetime.date,
    end_date: datetime.date,
    brainiac_home: Path | None = None,
) -> dict[str, Any]:
    """Assemble bounded autonomous-care counts, denominators, and separate status blocks."""
    bhome = clog.resolve_brainiac_home(brainiac_home)
    host_events = clog.read_care_events(
        scope="host", brainiac_home=bhome, start_date=start_date, end_date=end_date,
    )
    vault_events = clog.read_care_events(
        scope="vault", vault=vault, start_date=start_date, end_date=end_date,
    )

    update_opportunities = _sum_events(host_events, "update_opportunity")
    updates_applied = _sum_events(host_events, "update_applied")
    # Fail closed if a pre-existing or manually written vault log contains
    # failure events (update_failed, rollback, unverified_install).
    updates_failed = (
        _sum_events(host_events, "update_failed")
        + _sum_events(vault_events, "update_failed")
    )
    rollbacks = (
        _sum_events(host_events, "rollback")
        + _sum_events(vault_events, "rollback")
    )
    unverified_installs = (
        _sum_events(host_events, "unverified_install")
        + _sum_events(vault_events, "unverified_install")
    )
    host_repairs = _sum_events(host_events, "auto_repair")

    vault_event_repairs = _sum_events(vault_events, "auto_repair")
    vault_repairs = int(verified_repairs or 0) + vault_event_repairs
    total_repairs = host_repairs + vault_repairs

    successful_checks = (
        successful_background_runs
        + _sum_events(vault_events, "check_succeeded")
        + _sum_events(host_events, "check_succeeded")
    )
    missed_checks = (
        failed_background_runs
        + _sum_events(vault_events, "check_missed")
        + _sum_events(host_events, "check_missed")
    )
    eligible_checks = successful_checks + missed_checks

    sleep_events = [
        ev for ev in (*vault_events, *host_events)
        if ev.get("event_type") == "sleep_interval"
    ]
    history_sleep = sum(1 for rec in history if rec.get("sleep_skipped"))
    sleep_intervals = sum(int(ev.get("count") or 1) for ev in sleep_events) + history_sleep
    asleep_days = len({ev["day"] for ev in sleep_events})

    notices = _summarize_notice_incidents([*host_events, *vault_events])
    update_freshness = _collect_update_freshness(bhome)
    trust_status = _collect_trust_status(bhome, unverified_installs=unverified_installs)
    backup_status = _collect_backup_status(vault, end_date)

    unknowns = (
        missing_days
        + int(alerts.get("unknown") or 0)
        + (1 if update_freshness["status"] == "corrupt" else 0)
        + (1 if backup_status["status"] == "unreadable" else 0)
    )

    can_upgrade, upgrade_reason = _field_upgrade_eligibility(
        observation_status=observation_status,
        update_opportunities=update_opportunities,
        updates_failed=updates_failed,
        unverified_installs=unverified_installs,
    )

    shared_install = {
        "install_count": 1,
        "update_opportunities": update_opportunities,
        "updates_applied": updates_applied,
        "updates_failed": updates_failed,
        "rollbacks": rollbacks,
        "unverified_installs": unverified_installs,
        "automatic_repairs": host_repairs,
    }
    vault_recovery = {
        "automatic_repairs": vault_repairs,
        "successful_checks": successful_checks,
        "missed_checks": missed_checks,
        "sleep_intervals": sleep_intervals,
        "asleep_days": asleep_days,
    }
    field_counts = {
        "days_observed": observed_days,
        "eligible_checks": eligible_checks,
        "update_opportunities": update_opportunities,
        "missed_checks": missed_checks,
        "recoveries": total_repairs,
        "unknowns": unknowns,
        "routine_interventions": int(interventions.get("total") or 0),
        "duplicate_interruptions": notices["repeated_notices"],
        "unverified_installs": unverified_installs,
    }
    denominators = {
        "window_days": days,
        "observed_days": observed_days,
        "missing_days": missing_days,
        "asleep_days": asleep_days,
        "eligible_checks": eligible_checks,
        "update_opportunities": update_opportunities,
        "unique_incidents": notices["unique_incidents"],
    }
    return {
        "can_substantiate_field_upgrade": can_upgrade,
        "field_upgrade_reason": upgrade_reason,
        "shared_install": shared_install,
        "vault_recovery": vault_recovery,
        "notices": notices,
        "denominators": denominators,
        "field_counts": field_counts,
        "update_freshness": update_freshness,
        "trust_status": trust_status,
        "backup_status": backup_status,
    }


def collect_host_month_summary(
    vaults: list[Path],
    *,
    collect_vault_report: Any,
    days: int = 30,
    today: datetime.date | None = None,
    brainiac_home: Path | None = None,
) -> dict[str, Any]:
    """Aggregate a multi-vault host month report: shared install counted ONCE,
    per-vault recovery results retained anonymously by index (zero paths or names)."""
    end_date = today or datetime.date.today()
    start_date = end_date - datetime.timedelta(days=days - 1)
    bhome = clog.resolve_brainiac_home(brainiac_home)

    per_vault: list[dict[str, Any]] = []
    shared_install: dict[str, Any] | None = None
    update_freshness: dict[str, Any] | None = None
    trust_status: dict[str, Any] | None = None

    seen_vaults: set[Path] = set()
    unique_vaults: list[Path] = []
    for vault in vaults:
        resolved = Path(vault).resolve()
        if resolved in seen_vaults:
            continue
        seen_vaults.add(resolved)
        unique_vaults.append(resolved)

    for idx, vault in enumerate(unique_vaults, start=1):
        rep = collect_vault_report(
            vault, days=days, today=end_date, brainiac_home=bhome,
        )
        care = rep["autonomous_care"]
        if shared_install is None:
            shared_install = dict(care["shared_install"])
            update_freshness = dict(care["update_freshness"])
            trust_status = dict(care["trust_status"])
        per_vault.append({
            "vault_slot": f"vault_{idx}",
            "observed_days": rep["observed_days"],
            "missing_days": rep["missing_days"],
            "observation_status": rep["observation_status"],
            "automatic_repairs": care["vault_recovery"]["automatic_repairs"],
            "successful_checks": care["vault_recovery"]["successful_checks"],
            "missed_checks": care["vault_recovery"]["missed_checks"],
            "sleep_intervals": care["vault_recovery"]["sleep_intervals"],
            "interventions": rep["interventions"]["total"],
            "backup_status": care["backup_status"]["status"],
        })

    if shared_install is None:
        shared_install = {
            "install_count": 1,
            "update_opportunities": 0,
            "updates_applied": 0,
            "updates_failed": 0,
            "rollbacks": 0,
            "unverified_installs": 0,
            "automatic_repairs": 0,
        }
        update_freshness = _collect_update_freshness(bhome)
        trust_status = _collect_trust_status(bhome, unverified_installs=0)

    total_vault_repairs = sum(v["automatic_repairs"] for v in per_vault)
    return {
        "days": days,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "vault_count": len(per_vault),
        "shared_install": shared_install,
        "per_vault_recovery": per_vault,
        "total_automatic_repairs": shared_install["automatic_repairs"] + total_vault_repairs,
        "update_freshness": update_freshness,
        "trust_status": trust_status,
    }


def render_care_sections_html(data: dict[str, Any]) -> list[str]:
    """Render clean HTML sections for autonomous-care counts and distinct status dimensions."""
    care = data.get("autonomous_care")
    if not isinstance(care, dict):
        return []
    fc = care.get("field_counts") or {}
    si = care.get("shared_install") or {}
    vr = care.get("vault_recovery") or {}
    notices = care.get("notices") or {}
    uf = care.get("update_freshness") or {}
    ts = care.get("trust_status") or {}
    bs = care.get("backup_status") or {}

    care_html = (
        f'<p>Eligible checks: <strong>{brief_mod._esc(fc.get("eligible_checks", 0))}</strong> '
        f'(successful: {brief_mod._esc(vr.get("successful_checks", 0))} &middot; '
        f'missed: {brief_mod._esc(fc.get("missed_checks", 0))} &middot; '
        f'sleep intervals excluded: {brief_mod._esc(vr.get("sleep_intervals", 0))})</p>'
        f'<p>Shared installation (counted once): '
        f'update opportunities {brief_mod._esc(si.get("update_opportunities", 0))} &middot; '
        f'applied {brief_mod._esc(si.get("updates_applied", 0))} &middot; '
        f'failed {brief_mod._esc(si.get("updates_failed", 0))} &middot; '
        f'rollbacks {brief_mod._esc(si.get("rollbacks", 0))} &middot; '
        f'unverified installs {brief_mod._esc(si.get("unverified_installs", 0))}</p>'
        f'<p>Automatic repairs: <strong>{brief_mod._esc(fc.get("recoveries", 0))}</strong> '
        f'(host: {brief_mod._esc(si.get("automatic_repairs", 0))} &middot; '
        f'vault: {brief_mod._esc(vr.get("automatic_repairs", 0))}) &middot; '
        f'repeated notices: {brief_mod._esc(notices.get("repeated_notices", 0))} '
        f'across {brief_mod._esc(notices.get("unique_incidents", 0))} incident(s)</p>'
        f'<p>Substantiates field upgrade: <strong>'
        f'{"yes" if care.get("can_substantiate_field_upgrade") else "no"}</strong> '
        f'({brief_mod._esc(care.get("field_upgrade_reason", "unknown"))})</p>'
    )

    status_html = (
        f'<p>Update freshness: <strong>{brief_mod._esc(uf.get("status", "unobserved"))}</strong> '
        f'(last trusted check: {brief_mod._esc(uf.get("last_trusted_check_at") or "none")} &middot; '
        f'repeated failures: {brief_mod._esc(uf.get("repeated_failures", 0))})</p>'
        f'<p>Trust status: <strong>{brief_mod._esc(ts.get("status", "unobserved"))}</strong> '
        f'(channel: {brief_mod._esc(ts.get("channel", "public"))} &middot; '
        f'reason: {brief_mod._esc(ts.get("reason_code") or "unobserved")})</p>'
        f'<p>Backup status: <strong>{brief_mod._esc(bs.get("status", "not_configured"))}</strong> '
        f'(last verified: {brief_mod._esc(bs.get("last_verified_at") or "none")})</p>'
    )
    return [
        brief_mod._section("Autonomous care & update counts", care_html),
        brief_mod._section("Update freshness, trust & backup status", status_html),
    ]
