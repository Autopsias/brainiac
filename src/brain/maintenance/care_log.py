"""ACCEPT-12 — Privacy-bounded local care event log (host-shared + per-vault).

Records bounded operational events for the 30-day autonomous-care report:
update opportunities, checks, missed checks, sleep intervals, automatic repairs,
rollbacks, unverified installs, and incident notices.

Privacy boundary: NEVER stores vault paths, note identifiers, titles, prompts,
exception payloads, host/machine identifiers, or user names. Reason codes come
from a closed allowlist and incident/event deduplication tokens are one-way
SHA-256 digests.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .recommendations import parse_recommendation_lines
from .._support.regular_file import read_regular_text

HOST_ONLY_CARE_EVENT_TYPES = frozenset({
    "update_opportunity",
    "update_applied",
    "update_failed",
    "rollback",
    "unverified_install",
})

VAULT_CARE_EVENT_TYPES = frozenset({
    "check_succeeded",
    "check_missed",
    "sleep_interval",
    "auto_repair",
    "notice_emitted",
})

CARE_EVENT_TYPES = HOST_ONLY_CARE_EVENT_TYPES | VAULT_CARE_EVENT_TYPES

CARE_EVENT_SCOPES = frozenset({"host", "vault"})

ALLOWED_EVENT_TYPES_BY_SCOPE: dict[str, frozenset[str]] = {
    "host": CARE_EVENT_TYPES,
    "vault": VAULT_CARE_EVENT_TYPES,
}

# Closed allowlist aligned with docs/operations/autonomous-care.md §1.2.
BOUNDED_REASON_CODES = frozenset({
    "ok_current",
    "ok_update_available",
    "ok_verified",
    "lookup_timeout",
    "lookup_network_error",
    "lookup_http_error",
    "lookup_malformed",
    "feed_expired",
    "feed_untrusted",
    "release_withdrawn",
    "replay_rejected",
    "job_healthy",
    "job_stopped_stale",
    "repair_pending",
    "repair_applied",
    "repair_rolled_back",
    "repair_failed",
    "paused_by_owner",
    "uninstalled_by_owner",
    "managed_by_admin",
    "backup_verified",
    "backup_missing",
    "backup_corrupt_fallback",
    "backup_wrong_disk",
    "backup_consent_required",
    "budget_within_limit",
    "budget_exhausted",
    "incompatible_rollback_held",
    "sleep_or_off",
    "unobserved",
    "unknown",
})


def resolve_brainiac_home(brainiac_home: Path | None = None) -> Path:
    if brainiac_home is not None:
        return Path(brainiac_home)
    raw = os.environ.get("BRAINIAC_HOME", "").strip()
    return Path(raw) if raw else (Path.home() / ".brainiac")


def host_care_log_path(brainiac_home: Path | None = None) -> Path:
    return resolve_brainiac_home(brainiac_home) / "care-events.jsonl"


def vault_care_log_path(vault: Path) -> Path:
    from .. import config as _config

    return _config.health_history_path(vault).parent / "care-events.jsonl"


def sanitize_reason_code(raw: str | None) -> str | None:
    """Return ``raw`` only when it belongs to the closed bounded allowlist."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned if cleaned in BOUNDED_REASON_CODES else None


def _hash_token(prefix: str, raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"


def sanitize_incident_token(incident_id: str | None) -> str | None:
    """One-way episode token preserving s01 (surface, fault_class, episode_seq) identity."""
    return _hash_token("inc", incident_id)


def sanitize_event_token(event_id: str | None) -> str | None:
    """One-way event dedup token so shared-host events are counted once."""
    return _hash_token("ev", event_id)


def record_care_event(
    event_type: str,
    *,
    scope: str = "vault",
    vault: Path | None = None,
    brainiac_home: Path | None = None,
    day: datetime.date | None = None,
    ts: str | None = None,
    reason_code: str | None = None,
    incident_id: str | None = None,
    event_id: str | None = None,
    count: int = 1,
) -> bool:
    """Append one privacy-bounded care event to host-shared or per-vault JSONL."""
    if scope not in CARE_EVENT_SCOPES or event_type not in ALLOWED_EVENT_TYPES_BY_SCOPE[scope]:
        return False
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        return False
    if scope == "vault":
        if vault is None:
            return False
        path = vault_care_log_path(Path(vault))
    else:
        path = host_care_log_path(brainiac_home)

    d = day or datetime.date.today()
    stamp = ts or f"{d.isoformat()}T00:00:00Z"
    rec: dict[str, Any] = {
        "day": d.isoformat(),
        "ts": stamp,
        "scope": scope,
        "event_type": event_type,
        "count": count,
        "reason_code": sanitize_reason_code(reason_code),
        "incident_token": sanitize_incident_token(incident_id),
        "event_token": sanitize_event_token(event_id),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def _parse_record_day(rec: dict[str, Any]) -> datetime.date | None:
    raw = str(rec.get("day") or rec.get("ts") or "")[:10]
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        return None


def _resolve_care_log_path(
    scope: str, *, vault: Path | None, brainiac_home: Path | None,
) -> Path | None:
    if scope not in CARE_EVENT_SCOPES:
        return None
    if scope == "vault":
        return vault_care_log_path(Path(vault)) if vault is not None else None
    return host_care_log_path(brainiac_home)


def _normalize_care_record(
    rec: dict[str, Any],
    *,
    scope: str,
    start_date: datetime.date | None,
    end_date: datetime.date | None,
) -> dict[str, Any] | None:
    ev_type = rec.get("event_type")
    if ev_type not in CARE_EVENT_TYPES:
        return None
    rec_day = _parse_record_day(rec)
    if rec_day is None:
        return None
    if start_date is not None and rec_day < start_date:
        return None
    if end_date is not None and rec_day > end_date:
        return None
    cnt = rec.get("count", 1)
    if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt <= 0:
        return None
    ev_tok = rec.get("event_token")
    return {
        "day": rec_day.isoformat(),
        "ts": str(rec.get("ts") or f"{rec_day.isoformat()}T00:00:00Z"),
        "scope": scope,
        "event_type": ev_type,
        "count": cnt,
        "reason_code": sanitize_reason_code(rec.get("reason_code")),
        "incident_token": rec.get("incident_token")
        if isinstance(rec.get("incident_token"), str) else None,
        "event_token": ev_tok if isinstance(ev_tok, str) else None,
    }


def read_care_events(
    *,
    scope: str = "vault",
    vault: Path | None = None,
    brainiac_home: Path | None = None,
    start_date: datetime.date | None = None,
    end_date: datetime.date | None = None,
) -> list[dict[str, Any]]:
    """Read and date-filter bounded care events, deduplicating explicit event tokens."""
    path = _resolve_care_log_path(scope, vault=vault, brainiac_home=brainiac_home)
    if path is None:
        return []
    try:
        text = read_regular_text(path)
    except OSError:
        return []

    out: list[dict[str, Any]] = []
    seen_tokens: set[tuple[str, str, str]] = set()
    for rec in parse_recommendation_lines(text):
        item = _normalize_care_record(
            rec, scope=scope, start_date=start_date, end_date=end_date,
        )
        if item is None:
            continue
        ev_tok = item["event_token"]
        if ev_tok:
            dedup_key = (scope, item["event_type"], ev_tok)
            if dedup_key in seen_tokens:
                continue
            seen_tokens.add(dedup_key)
        out.append(item)
    return sorted(out, key=lambda r: (r["ts"], r["day"], r["event_type"]))
