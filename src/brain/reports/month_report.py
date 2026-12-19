"""FIELD-17 — Local first-month report (counts only, zero personal content).

Aggregates local operational counts over a bounded calendar window (typically
30 days) from health history (including rotated archives older than 14 days),
local intervention records, post-evaluation alert events, and filter counts.

Privacy boundary: NEVER reads or emits note contents, titles, IDs, file paths,
vault paths, prompts, user names, or answers.
"""
from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

from . import brief as brief_mod
from ._month_care import (
    collect_care_summary as collect_care_summary,
    collect_host_month_summary as _collect_host_month_summary,
    render_care_sections_html as render_care_sections_html,
)
from .healthreport_common import (
    VERDICT_BROKEN,
    VERDICT_DEGRADED,
    VERDICT_HEALTHY,
)
from ..maintenance import healthlog as hlog

_VERDICT_COLOR = {
    VERDICT_HEALTHY: "#059669",
    VERDICT_DEGRADED: "#b45309",
    VERDICT_BROKEN: "#dc2626",
}


def _parse_ts(ts: Any) -> datetime.datetime | None:
    if not ts:
        return None
    text = str(ts).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _parse_day(raw: Any) -> datetime.date | None:
    text = str(raw or "")[:10]
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def _has_missing_day_between(
    start_day: datetime.date,
    end_day: datetime.date,
    observed_days: set[datetime.date],
) -> bool:
    cur = start_day + datetime.timedelta(days=1)
    while cur < end_day:
        if cur not in observed_days:
            return True
        cur += datetime.timedelta(days=1)
    return False


def _close_alert_episode(ep: dict[str, Any], *, clear: bool) -> str:
    if not clear:
        return "unknown"
    if (ep["was_hidden"] or ep["check_skipped"]
            or ep["unkeyed_action"] or ep["missing_record"]):
        return "unknown"
    if ep["keyed_action"]:
        return "useful"
    return "unnecessary"


def _apply_check_event(
    ev: dict[str, Any],
    open_episodes: dict[str, dict[str, Any]],
    outcomes: dict[str, int],
    observed_days: set[datetime.date],
    critical_counts: dict[str, int],
) -> None:
    day = _parse_day(ev.get("day") or ev.get("ts"))
    pre_keys = set(ev.get("pre_router_keys") or [])
    shown_keys = set(ev.get("shown_keys") or [])
    hidden_keys = set(ev.get("hidden_keys") or [])
    crit_keys = set(ev.get("critical_keys") or [])
    skipped = set(ev.get("skipped_checks") or [])
    skip_all = "all" in skipped

    for key in list(open_episodes):
        ep = open_episodes[key]
        if skip_all or key in skipped:
            ep["check_skipped"] = True
            continue
        if key not in pre_keys:
            if day is not None and ep["raised_day"] is not None:
                if _has_missing_day_between(ep["raised_day"], day, observed_days):
                    ep["missing_record"] = True
            verdict = _close_alert_episode(ep, clear=True)
            outcomes[verdict] += 1
            if ep["is_critical"]:
                if ep["ever_shown"]:
                    critical_counts["shown"] += 1
                else:
                    critical_counts["missed"] += 1
            del open_episodes[key]
        else:
            if key in hidden_keys:
                ep["was_hidden"] = True
            if key in shown_keys:
                ep["ever_shown"] = True

    for key in sorted(pre_keys):
        if key in open_episodes:
            continue
        is_crit = key in crit_keys or hlog.is_critical_alert_key(key)
        open_episodes[key] = {
            "raised_day": day,
            "was_hidden": key in hidden_keys,
            "ever_shown": key in shown_keys,
            "is_critical": is_crit,
            "keyed_action": False,
            "unkeyed_action": False,
            "check_skipped": False,
            "missing_record": False,
        }


def _apply_action_event(
    ev: dict[str, Any],
    open_episodes: dict[str, dict[str, Any]],
) -> None:
    action_key = hlog.sanitize_alert_key(ev.get("alert_key"))
    if action_key is not None:
        if action_key in open_episodes:
            open_episodes[action_key]["keyed_action"] = True
        return
    # Unkeyed relevant action: cannot attribute to a single alert, so any open
    # alert that clears after it has an unknown outcome rather than unnecessary.
    for ep in open_episodes.values():
        ep["unkeyed_action"] = True


def evaluate_alert_outcomes(
    events: list[dict[str, Any]],
    observed_days: set[datetime.date],
) -> dict[str, Any]:
    """Evaluate alert usefulness, unknown outcomes, and missed critical faults."""
    ordered = sorted(
        events,
        key=lambda e: (str(e.get("ts") or ""), str(e.get("day") or "")),
    )
    open_episodes: dict[str, dict[str, Any]] = {}
    outcomes = {"useful": 0, "unnecessary": 0, "unknown": 0}
    critical_counts = {"shown": 0, "missed": 0}
    check_days = set(observed_days)
    for ev in ordered:
        if ev.get("kind") == "check":
            d = _parse_day(ev.get("day") or ev.get("ts"))
            if d is not None:
                check_days.add(d)

    for ev in ordered:
        kind = ev.get("kind")
        if kind == "check":
            _apply_check_event(ev, open_episodes, outcomes, check_days, critical_counts)
        elif kind == "action":
            _apply_action_event(ev, open_episodes)

    unresolved_open = len(open_episodes)
    for ep in open_episodes.values():
        outcomes[_close_alert_episode(ep, clear=False)] += 1
        if ep["is_critical"]:
            if ep["ever_shown"]:
                critical_counts["shown"] += 1
            else:
                critical_counts["missed"] += 1

    known = outcomes["useful"] + outcomes["unnecessary"]
    usefulness = round(outcomes["useful"] / known, 4) if known > 0 else None
    usefulness_label = f"{usefulness * 100:.1f}%" if usefulness is not None else "not applicable"
    raised_total = outcomes["useful"] + outcomes["unnecessary"] + outcomes["unknown"]
    return {
        "raised": raised_total,
        "useful": outcomes["useful"],
        "unnecessary": outcomes["unnecessary"],
        "unknown": outcomes["unknown"],
        "usefulness": usefulness,
        "usefulness_label": usefulness_label,
        "missed_critical_faults": critical_counts["missed"],
        "shown_critical_faults": critical_counts["shown"],
        "open_faults_at_end": unresolved_open,
    }


def _detect_sudden_rise(
    daily_counts: dict[datetime.date, int],
    end_date: datetime.date,
) -> bool:
    """Detect a sudden rise in filter counts over the trailing 7 days vs earlier days."""
    recent_cutoff = end_date - datetime.timedelta(days=6)
    recent_vals = [v for d, v in daily_counts.items() if d >= recent_cutoff]
    earlier_vals = [v for d, v in daily_counts.items() if d < recent_cutoff]
    if len(earlier_vals) < 2 or not recent_vals:
        return False
    recent_total = sum(recent_vals)
    recent_avg = recent_total / len(recent_vals)
    earlier_avg = sum(earlier_vals) / len(earlier_vals)
    if earlier_avg == 0:
        return recent_total >= 5
    return recent_total >= 3 and recent_avg >= 2.0 * earlier_avg


def _merge_history_filter_counts(
    history: list[dict[str, Any]],
) -> tuple[dict[datetime.date, int], dict[datetime.date, int], dict[datetime.date, int]]:
    held: dict[datetime.date, int] = {}
    unconf: dict[datetime.date, int] = {}
    user_dec: dict[datetime.date, int] = {}
    buckets = (
        ("held_back_reviews", held),
        ("unconfirmed_decisions", unconf),
        ("user_decisions", user_dec),
    )
    for rec in history:
        d = _parse_day(rec.get("ts"))
        if d is None:
            continue
        for key, target in buckets:
            val = rec.get(key)
            if isinstance(val, (int, float)):
                target[d] = max(target.get(d, 0), int(val))
    return held, unconf, user_dec


def _collect_filter_and_decision_counts(
    history: list[dict[str, Any]],
    filter_rows: list[dict[str, Any]],
    end_date: datetime.date,
) -> tuple[dict[str, Any], dict[str, Any]]:
    held_daily, unconf_daily, user_dec_daily = _merge_history_filter_counts(history)
    fc_unconf: dict[datetime.date, int] = {}
    fc_user: dict[datetime.date, int] = {}
    for row in filter_rows:
        d = _parse_day(row.get("day"))
        if d is None:
            continue
        metric = row.get("metric")
        val = int(row.get("count") or 0)
        if metric == "held_back_reviews":
            held_daily[d] = max(held_daily.get(d, 0), val)
        elif metric == "unconfirmed_decisions":
            fc_unconf[d] = fc_unconf.get(d, 0) + val
        elif metric == "user_decisions":
            fc_user[d] = fc_user.get(d, 0) + val

    for d, val in fc_unconf.items():
        unconf_daily[d] = max(unconf_daily.get(d, 0), val)
    for d, val in fc_user.items():
        user_dec_daily[d] = max(user_dec_daily.get(d, 0), val)

    filters = {
        "held_back_reviews": sum(held_daily.values()),
        "held_back_reviews_spike": _detect_sudden_rise(held_daily, end_date),
        "unconfirmed_decisions": sum(unconf_daily.values()),
        "unconfirmed_decisions_spike": _detect_sudden_rise(unconf_daily, end_date),
    }
    user_decisions = {
        "total": sum(user_dec_daily.values()),
        "meaningful_review_outcomes": sum(user_dec_daily.values()),
    }
    return filters, user_decisions


def _summarize_interventions(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_class: dict[str, int] = {}
    days_seen: set[str] = set()
    for row in rows:
        cls_name = str(row.get("command_class") or "")
        if cls_name not in hlog.INTERVENTION_COMMAND_CLASSES:
            continue
        by_class[cls_name] = by_class.get(cls_name, 0) + 1
        if row.get("day"):
            days_seen.add(str(row["day"])[:10])
    return {
        "total": sum(by_class.values()),
        "by_command_class": dict(sorted(by_class.items())),
        "days_with_interventions": len(days_seen),
    }


def _classify_month(
    observation_status: str,
    alerts: dict[str, Any],
    interventions: dict[str, Any],
    unresolved_faults: int | None,
    failed_runs: int = 0,
    care: dict[str, Any] | None = None,
) -> tuple[str, str]:
    si = (care or {}).get("shared_install") or {}
    fc = (care or {}).get("field_counts") or {}
    if int(si.get("unverified_installs") or 0) > 0:
        return "needs_attention", VERDICT_BROKEN
    if observation_status != "complete":
        return "unknown", VERDICT_DEGRADED
    missed_raw = alerts.get("missed_critical_faults")
    if missed_raw is None:
        return "unknown", VERDICT_DEGRADED
    missed = int(missed_raw)
    unresolved = int(unresolved_faults or 0)
    if missed > 0 or unresolved > 0:
        return "needs_attention", VERDICT_BROKEN
    care_issues = (
        int(si.get("updates_failed") or 0) > 0
        or int(si.get("rollbacks") or 0) > 0
        or int(fc.get("duplicate_interruptions") or 0) > 0
        or int(fc.get("missed_checks") or 0) > 0
    )
    if failed_runs > 0 or care_issues:
        return "needs_attention", VERDICT_DEGRADED
    if alerts["raised"] == 0 and interventions["total"] == 0:
        return "good", VERDICT_HEALTHY
    return "needs_attention", VERDICT_DEGRADED


def collect_month_report_data(
    vault: Path,
    *,
    days: int = 30,
    today: datetime.date | None = None,
    brainiac_home: Path | None = None,
) -> dict[str, Any]:
    """Assemble the local-counts-only window report for ``days`` ending on ``today``."""
    end_date = today or datetime.date.today()
    start_date = end_date - datetime.timedelta(days=days - 1)
    history = hlog.read_health_history(vault, start_date=start_date, end_date=end_date)
    interventions_rows = hlog.read_interventions(vault, start_date=start_date, end_date=end_date)
    alert_events = hlog.read_alert_events(vault, start_date=start_date, end_date=end_date)
    filter_rows = hlog.read_filter_counts(vault, start_date=start_date, end_date=end_date)

    observed_day_set = {d for rec in history if (d := _parse_day(rec.get("ts"))) is not None}
    observed_days = len(observed_day_set)
    missing_days = max(0, days - observed_days)
    if observed_days == 0:
        observation_status = "empty"
    elif observed_days < days:
        observation_status = "incomplete"
    else:
        observation_status = "complete"

    timestamps = [dt for rec in history if (dt := _parse_ts(rec.get("ts"))) is not None]
    elapsed_days = (
        (end_date - min(observed_day_set)).days + 1 if observed_day_set else 0
    )
    elapsed_seconds = (
        round((max(timestamps) - min(timestamps)).total_seconds(), 1)
        if len(timestamps) >= 2 else None
    )

    total_runs = len(history)
    successful_runs = sum(
        1 for rec in history if int(rec.get("blocked") or 0) == 0
    )
    success_rate = round(successful_runs / total_runs, 4) if total_runs > 0 else None
    repairs_values = [
        int(rec["remediation_healed"])
        for rec in history
        if isinstance(rec.get("remediation_healed"), (int, float))
    ]
    verified_repairs: int | None = sum(repairs_values) if observed_days > 0 else None

    interventions = _summarize_interventions(interventions_rows)
    filters, user_decisions = _collect_filter_and_decision_counts(
        history, filter_rows, end_date,
    )
    alerts = evaluate_alert_outcomes(alert_events, observed_day_set)
    alert_check_days = {
        d for ev in alert_events
        if ev.get("kind") == "check"
        and (d := _parse_day(ev.get("day") or ev.get("ts"))) is not None
    }
    alerts["check_days"] = len(alert_check_days)

    if observed_days == 0:
        unresolved_faults: int | None = None
        alerts["missed_critical_faults"] = None
    else:
        latest_blocked = int(history[-1].get("blocked") or 0) if history else 0
        unresolved_faults = max(latest_blocked, int(alerts["open_faults_at_end"]))
        if int(alerts["missed_critical_faults"] or 0) == 0 and len(alert_check_days) < observed_days:
            alerts["missed_critical_faults"] = None

    failed_runs = total_runs - successful_runs
    care = collect_care_summary(
        vault,
        history=history,
        observed_days=observed_days,
        missing_days=missing_days,
        observation_status=observation_status,
        successful_background_runs=successful_runs,
        failed_background_runs=failed_runs,
        verified_repairs=verified_repairs,
        interventions=interventions,
        alerts=alerts,
        days=days,
        start_date=start_date,
        end_date=end_date,
        brainiac_home=brainiac_home,
    )
    month_status, verdict = _classify_month(
        observation_status,
        alerts,
        interventions,
        unresolved_faults,
        failed_runs=failed_runs,
        care=care,
    )
    return {
        "days": days,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "observation_status": observation_status,
        "can_substantiate_claim": observation_status == "complete",
        "observed_days": observed_days,
        "missing_days": missing_days,
        "elapsed_days": elapsed_days,
        "elapsed_seconds": elapsed_seconds,
        "expected_runs": days,
        "total_runs": total_runs,
        "successful_background_runs": successful_runs,
        "background_work_success_rate": success_rate,
        "verified_repairs": verified_repairs,
        "unresolved_faults": unresolved_faults,
        "interventions": interventions,
        "user_decisions": user_decisions,
        "alerts": {k: v for k, v in alerts.items() if k != "open_faults_at_end"},
        "filters": filters,
        "autonomous_care": care,
        "month_status": month_status,
        "verdict": verdict,
    }


def collect_host_month_summary(
    vaults: list[Path],
    *,
    days: int = 30,
    today: datetime.date | None = None,
    brainiac_home: Path | None = None,
) -> dict[str, Any]:
    """Aggregate a multi-vault host month report (shared install counted once)."""
    return _collect_host_month_summary(
        vaults,
        collect_vault_report=collect_month_report_data,
        days=days,
        today=today,
        brainiac_home=brainiac_home,
    )


def render_month_report_html(data: dict[str, Any]) -> str:
    """Pure HTML renderer for the local counts-only month report (zero paths or personal content)."""
    verdict = str(data.get("verdict") or VERDICT_DEGRADED)
    color = _VERDICT_COLOR.get(verdict, _VERDICT_COLOR[VERDICT_DEGRADED])
    days = data.get("days", 30)
    span = f"{data.get('start_date', '')} to {data.get('end_date', '')}"

    verdict_comment = f"<!-- verdict: {verdict} -->"
    banner = (
        f'<div style="background:{color};color:#fff;border-radius:8px;'
        f'padding:0.75rem 1rem;margin-bottom:1rem;font-weight:700;'
        f'font-size:1.1rem;">{brief_mod._esc(verdict)} &middot; '
        f'{brief_mod._esc(data.get("month_status", "unknown"))}</div>'
    )
    header = (
        f'<header class="brief-header"><h1>Brain {brief_mod._esc(days)}-Day Local Report</h1>'
        f'<p class="meta">{brief_mod._esc(span)} &middot; counts only, never transmitted</p></header>'
    )

    obs_html = (
        f'<p>Observation status: <strong>{brief_mod._esc(data.get("observation_status"))}</strong> '
        f'({brief_mod._esc(data.get("observed_days"))} of {brief_mod._esc(days)} day(s) observed, '
        f'{brief_mod._esc(data.get("missing_days"))} missing, '
        f'elapsed {brief_mod._esc(data.get("elapsed_days"))} day(s)).</p>'
        f'<p>Substantiates field claim: <strong>'
        f'{"yes" if data.get("can_substantiate_claim") else "no"}</strong></p>'
    )

    bg_html = (
        f'<p>Expected daily runs: {brief_mod._esc(data.get("expected_runs"))} &middot; '
        f'recorded runs: {brief_mod._esc(data.get("total_runs"))} &middot; '
        f'successful background runs: {brief_mod._esc(data.get("successful_background_runs"))}</p>'
        f'<p>Verified repairs: {brief_mod._esc(data.get("verified_repairs"))} &middot; '
        f'unresolved faults: {brief_mod._esc(data.get("unresolved_faults"))}</p>'
    )

    inter = data.get("interventions") or {}
    udec = data.get("user_decisions") or {}
    by_cls = inter.get("by_command_class") or {}
    cls_str = ", ".join(f"{k}: {v}" for k, v in sorted(by_cls.items())) or "none"
    attn_html = (
        f'<p>Technical rescues (manual or assistant interventions): '
        f'<strong>{brief_mod._esc(inter.get("total", 0))}</strong> ({brief_mod._esc(cls_str)})</p>'
        f'<p>User decisions (meaningful review outcomes): '
        f'<strong>{brief_mod._esc(udec.get("meaningful_review_outcomes", 0))}</strong></p>'
    )

    al = data.get("alerts") or {}
    alerts_html = (
        f'<p>Alerts raised: {brief_mod._esc(al.get("raised", 0))} &middot; '
        f'useful: {brief_mod._esc(al.get("useful", 0))} &middot; '
        f'unnecessary: {brief_mod._esc(al.get("unnecessary", 0))} &middot; '
        f'unknown: {brief_mod._esc(al.get("unknown", 0))}</p>'
        f'<p>Alert usefulness: <strong>{brief_mod._esc(al.get("usefulness_label", "not applicable"))}</strong></p>'
        f'<p>Critical faults missed: <strong>{brief_mod._esc(al.get("missed_critical_faults"))}</strong> '
        f'&middot; shown on an alert channel: {brief_mod._esc(al.get("shown_critical_faults", 0))}</p>'
    )

    fl = data.get("filters") or {}
    hb_note = " (sudden rise detected)" if fl.get("held_back_reviews_spike") else ""
    uc_note = " (sudden rise detected)" if fl.get("unconfirmed_decisions_spike") else ""
    filters_html = (
        f'<p>Held-back reviews (s11): {brief_mod._esc(fl.get("held_back_reviews", 0))}'
        f'{brief_mod._esc(hb_note)}</p>'
        f'<p>Unconfirmed decisions (s14): {brief_mod._esc(fl.get("unconfirmed_decisions", 0))}'
        f'{brief_mod._esc(uc_note)}</p>'
    )

    sections = [
        brief_mod._section("Observation window", obs_html),
        brief_mod._section("Background work & repairs", bg_html),
        *render_care_sections_html(data),
        brief_mod._section("Technical rescues vs user decisions", attn_html),
        brief_mod._section("Alert outcomes", alerts_html),
        brief_mod._section("Filter visibility", filters_html),
    ]
    body = verdict_comment + banner + header + "".join(sections)
    return brief_mod._html_page(
        title=f"Brain {days}-Day Report — {verdict} — {data.get('end_date', '')}",
        accent=color,
        body=body,
    )
