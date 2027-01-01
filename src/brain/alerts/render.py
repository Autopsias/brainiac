"""The two human-readable renderings of an alerts report.

Split out of `alerts.py` on 2026-09-05 purely for the file-size ratchet:
these are pure dict-to-string formatters with no dependency on anything
else in that module. `alerts` re-exports both, so every caller still
reaches them as `alerts.render_human` / `alerts.one_line`.
"""
from __future__ import annotations

from typing import Any

from . import care


def _dedup_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_incidents: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        inc_id = item.get("incident_id")
        if isinstance(inc_id, str) and inc_id:
            if inc_id in seen_incidents:
                continue
            seen_incidents.add(inc_id)
        out.append(item)
    return out


def render_human(report: dict[str, Any]) -> str:
    """One line per alert. Deliberately terse — this is read at session start."""
    items = _dedup_items(list(report.get("alerts") or []))
    actionable: list[str] = []
    info_lines: list[str] = []
    for item in items:
        cclass = care.classify_alert(item)
        scope = care.sanitize_notice_text(item.get("scope") or "")
        text = care.sanitize_notice_text(item["text"])
        prefix = f"{scope}: " if scope else ""
        if care.is_actionable_class(cclass):
            command = item.get("command")  # exact host-built line, never scrubbed
            actionable.append(f"  ! {prefix}{text}"
                              + (f"\n      {command}" if command else ""))
        elif cclass != care.CLASS_SILENT:
            info_lines.append(f"  i [{cclass}] {prefix}{text}")
    lines = actionable or ["  no alerts"]
    lines.extend(info_lines)
    for note in report.get("unreachable", []):
        lines.append(f"  - not checkable from role={report['role']}: {note}")
    header = f"brain alerts — {len(actionable)} finding(s), role={report['role']}"
    return "\n".join([header, *lines])


def _stored_episode_notified(
    stored: dict[str, dict[str, Any]], inc_key: str, inc_id: str,
) -> bool:
    rec = stored.get(inc_key)
    return (
        isinstance(rec, dict)
        and rec.get("status") == "open"
        and rec.get("incident_id") == inc_id
        and rec.get("notified_at") is not None
    )


def one_line(report: dict[str, Any], *, mark_notified: bool = True) -> str:
    """The banner form a SessionStart hook injects. Empty when all clear or quiet.

    Suppresses already-notified episodes of an unresolved incident so session
    starts do not repeat the same banner; on-demand ``render_human`` still shows
    active open incidents until verified recovery. Delivery acknowledgement
    (``notified_at`` + care-log ``notice_emitted``) happens strictly here when a
    banner is actually emitted, never during read-only ``collect()``.
    """
    bhome = getattr(report, "_brainiac_home", None)
    now_dt = getattr(report, "_now", None)
    stored = care.load_incidents(bhome) if bhome is not None else {}

    parts: list[str] = []
    to_mark: list[tuple[str, str, str, str | None]] = []
    for item in _dedup_items(list(report.get("alerts") or [])):
        cclass = care.classify_alert(item)
        if not care.is_actionable_class(cclass) or item.get("already_notified") is True:
            continue
        inc_key = item.get("incident_key")
        inc_id = item.get("incident_id")
        if isinstance(inc_key, str) and inc_key and isinstance(inc_id, str) and inc_id:
            if _stored_episode_notified(stored, inc_key, inc_id):
                continue
            if bhome is not None and mark_notified:
                to_mark.append((inc_key, inc_id, cclass, item.get("reason_code")))
        scope = care.sanitize_notice_text(item.get("scope") or "")
        text = care.sanitize_notice_text(item["text"])
        if item.get("command"):
            text = f"{text} Run: {item['command']}"
        parts.append(f"{scope}: {text}" if scope else text)
    if not parts:
        return ""
    for inc_key, inc_id, cclass, reason_code in to_mark:
        assert bhome is not None  # to_mark is filled only when bhome is set
        care.mark_incident_notified(
            bhome, incident_key=inc_key, incident_id=inc_id,
            care_class=cclass, reason_code=reason_code, now=now_dt,
        )
    return "BRAINIAC ALERTS: " + " | ".join(parts)
