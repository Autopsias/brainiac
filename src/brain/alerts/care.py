"""One warning, shown only when the background job is KNOWN to have stopped.

Checked when someone looks (``brain status``, ``brain exceptions``, search and
dossier), never stored: the job itself writes the attention page, so a job
that stopped leaves an old page that still reads healthy.

Only positive evidence counts. Anything missing, unreadable or unknown is
silent, so no warning does NOT prove the job runs. ``brain alerts`` keeps the
wider checks.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from .._support.regular_file import read_regular_text
from . import scheduled

WARNING = ("Background care has stopped, so files added since then may not be "
           "searchable yet. Search still works on what was already indexed. "
           "To fix it, ask your assistant to re-run Brainiac setup.")

# ---------------------------------------------------------------------------
# ACCEPT-13: Unified autonomous-care classification, thresholds & incidents
# ---------------------------------------------------------------------------

CLASS_SILENT = "silent"
CLASS_INFORMATIONAL = "informational"
CLASS_RETRYABLE = "retryable"
CLASS_EXHAUSTED = "exhausted"
CLASS_CONSENT_REQUIRED = "consent_required"
CLASS_TRUST_FAILURE = "trust_failure"

CARE_CLASSES = frozenset({
    CLASS_SILENT, CLASS_INFORMATIONAL, CLASS_RETRYABLE,
    CLASS_EXHAUSTED, CLASS_CONSENT_REQUIRED, CLASS_TRUST_FAILURE,
})
ACTIONABLE_CLASSES = frozenset({CLASS_EXHAUSTED, CLASS_CONSENT_REQUIRED, CLASS_TRUST_FAILURE})
QUIET_CLASSES = frozenset({CLASS_SILENT, CLASS_INFORMATIONAL, CLASS_RETRYABLE})

# 24 awake hours without a confirmed release check produces one local warning.
UPDATE_CHECK_STALE_AWAKE_SECONDS = 24 * 3600
# Preserve the 2-hour awake threshold for a stopped background job.
STOPPED_JOB_AWAKE_SECONDS = scheduled.OVERDUE_AWAKE_SECONDS
# Matches brain.update.state.UPDATE_RETRY_ESCALATE_AFTER without importing brain.update.
UPDATE_RETRY_ESCALATE_AFTER = 3
TRUST_FAILURE_REASON_CODES = frozenset({
    "feed_untrusted", "replay_rejected", "release_withdrawn", "feed_expired",
})

INCIDENTS_FILENAME = "care-incidents.json"
INCIDENTS_SCHEMA_VERSION = 1

_LINE_BREAK_RE = re.compile(r"[\r\n\u2028\u2029\x85]+")
# Fail-closed path redaction: POSIX/Windows filenames may contain spaces and
# any punctuation (commas, quotes, apostrophes, parentheses, brackets, dashes),
# so once a user-home path root appears on a line, redact through end-of-line.
_PRIVATE_PATH_LINE_RE = re.compile(
    r"""['"`]?(?:file:///?)?"""
    r"""(?:(?i:(?:/private)?/(?:users|home)/|[a-z]:[\\/]+users[\\/])"""
    r"""|(?<![A-Za-z0-9_])~[A-Za-z0-9._-]+/)"""
    r"""[^\r\n\u2028\u2029\x85]*"""
)
_SAFE_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)*(?:[A-Za-z0-9._+-]{0,24})$")
_SAFE_REASON_RE = re.compile(r"^[A-Za-z0-9_:-]{1,48}$")
_SAFE_INCIDENT_KEY_RE = re.compile(r"^[a-z0-9:._-]{1,128}$")
_SAFE_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9:._+-]{1,128}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9:._-]{1,64}$")
_TRUST_ALERT_KEYS = frozenset({
    "update:trust-failure", "update:lookup-corrupt", "maintain:unparseable-feed",
    "exceptions:unreachable", "keystore", "audit:drift",
})
_CONSENT_ALERT_KEYS = frozenset({
    "exceptions", "quarantine", "backup:consent-required", "update:available",
    "deliverable-held",
})
_INFO_ALERT_KEYS = frozenset({"info", "update:available-info", "import-record-rebuilt"})


def resolve_brainiac_home(
    home: Path | None = None,
    brainiac_home: Path | None = None,
) -> Path:
    """Resolve host-private Brainiac state dir: explicit arg > explicit home > $BRAINIAC_HOME > ~/.brainiac."""
    if brainiac_home is not None:
        return Path(brainiac_home)
    if home is not None:
        return Path(home) / ".brainiac"
    env = os.environ.get("BRAINIAC_HOME", "").strip()
    return Path(env) if env else Path.home() / ".brainiac"


def is_actionable_class(care_class: str) -> bool:
    """True when ``care_class`` warrants interrupting the user."""
    return care_class in ACTIONABLE_CLASSES


def sanitize_notice_text(text: str) -> str:
    """Keep rendered notice text single-line and free of raw user home paths.

    Redacts fail-closed from any private user-home path root through end of line
    so filenames containing spaces or punctuation can never leak trailing tokens.
    """
    scrubbed_lines = [
        _PRIVATE_PATH_LINE_RE.sub("<local-path>", raw_line)
        for raw_line in _LINE_BREAK_RE.split(str(text))
    ]
    return " ".join(" ".join(scrubbed_lines).split())


def safe_version_label(raw: Any) -> str:
    """Return a bounded version token or 'unknown' (never arbitrary text)."""
    token = raw.strip() if isinstance(raw, str) else ""
    return token if _SAFE_VERSION_RE.fullmatch(token) else "unknown"


def safe_reason_label(raw: Any) -> str:
    """Return a bounded snake/kebab reason token or 'unknown'."""
    token = raw.strip() if isinstance(raw, str) else ""
    return token if _SAFE_REASON_RE.fullmatch(token) else "unknown"


def format_actionable_notice(explanation: str, next_step: str, confirm: str) -> str:
    """One explanation, one useful next step, and one way to confirm recovery."""
    parts = [sanitize_notice_text(p).rstrip(".") for p in (explanation, next_step, confirm)]
    return ". ".join(p for p in parts if p) + "."


def classify_alert(item: dict[str, Any]) -> str:
    """Map any alert dict into the one unified care classification."""
    explicit = item.get("care_class")
    if isinstance(explicit, str) and explicit in CARE_CLASSES:
        return explicit
    key = str(item.get("key") or "")
    if key in _TRUST_ALERT_KEYS or key.startswith(("trust:", "audit:")):
        return CLASS_TRUST_FAILURE
    if key in _CONSENT_ALERT_KEYS or key.startswith(("consent:", "quarantine:")):
        return CLASS_CONSENT_REQUIRED
    if key in _INFO_ALERT_KEYS or key.startswith("info:"):
        return CLASS_INFORMATIONAL
    return CLASS_EXHAUSTED


def _is_exact_zero(value: Any) -> bool:
    """True only for exact integer 0 (never bool, float, str, None, or containers)."""
    return _is_exact_int(value) and value == 0


def _is_proven_inactive_capture(raw: Any) -> bool:
    """True only when a stale capture ledger explicitly proves zero failures."""
    if not isinstance(raw, dict):
        return False
    cap = raw.get("capture")
    if not isinstance(cap, dict) or cap.get("state") != "stale":
        return False
    return (
        _is_exact_zero(cap.get("failures"))
        and _is_exact_zero(cap.get("consecutive_failures"))
        and ("configuration_errors" not in cap or _is_exact_zero(cap.get("configuration_errors")))
    )


def _is_capture_stale_row(row: dict[str, Any]) -> bool:
    surface = row.get("surface")
    if not isinstance(surface, str) or "Host query capture ledger" not in surface:
        return False
    if row.get("status") == "stale":
        return True
    raw = row.get("raw")
    cap = raw.get("capture") if isinstance(raw, dict) else None
    return isinstance(cap, dict) and cap.get("state") == "stale"


def classify_doctor_row(row: Any) -> str:
    """Map a ``brain doctor`` row into the same unified care classification."""
    if not isinstance(row, dict):
        return CLASS_EXHAUSTED
    status = row.get("status")
    if not isinstance(status, str):
        return CLASS_EXHAUSTED
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
    explicit = raw.get("care_class")
    if _is_capture_stale_row(row):
        if _is_proven_inactive_capture(raw):
            return CLASS_INFORMATIONAL
        return explicit if isinstance(explicit, str) and explicit in ACTIONABLE_CLASSES else CLASS_EXHAUSTED
    if isinstance(explicit, str) and explicit in CARE_CLASSES:
        return explicit
    surface = row.get("surface") if isinstance(row.get("surface"), str) else ""
    if status == "current":
        return CLASS_SILENT
    if status in ("unmanaged", "not-detectable", "warn"):
        return CLASS_INFORMATIONAL
    if status == "manual-required":
        return CLASS_INFORMATIONAL if raw.get("action_needed") is False else CLASS_CONSENT_REQUIRED
    if "Audit content drift" in surface or "key store" in surface.lower():
        return CLASS_TRUST_FAILURE
    if "Quarantined drops" in surface:
        return CLASS_CONSENT_REQUIRED
    return CLASS_EXHAUSTED


def _utc_now(now: datetime.datetime | None = None) -> datetime.datetime:
    dt = now or datetime.datetime.now(datetime.timezone.utc)
    return dt.replace(tzinfo=datetime.timezone.utc) if dt.tzinfo is None else dt.astimezone(datetime.timezone.utc)


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: Any) -> datetime.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        dt = datetime.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    return dt.astimezone(datetime.timezone.utc) if dt.tzinfo is not None else None


def incidents_path(brainiac_home: Path) -> Path:
    return Path(brainiac_home) / INCIDENTS_FILENAME


def _is_exact_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_optional_ts(value: Any) -> str | None:
    if value is None:
        return None
    parsed = _parse_iso_utc(value)
    return _iso_utc(parsed) if parsed is not None else ""


def _safe_source_incident_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    token = raw.strip()
    return token if _SAFE_SOURCE_ID_RE.fullmatch(token) else None


def _validate_incident_record(key: str, raw: Any) -> dict[str, Any] | None:
    """Validate one persisted incident record; malformed/incomplete entries are dropped."""
    if not isinstance(key, str) or not _SAFE_INCIDENT_KEY_RE.fullmatch(key) or not isinstance(raw, dict):
        return None
    if raw.get("incident_key") != key:
        return None
    status = raw.get("status")
    seq = raw.get("episode_seq")
    if status not in ("open", "resolved") or not (_is_exact_int(seq) and seq >= 1):
        return None
    inc_id = raw.get("incident_id")
    surface, fault_class = raw.get("surface"), raw.get("fault_class")
    care_class = raw.get("care_class")
    if (
        inc_id != f"{key}:{seq}"
        or not isinstance(surface, str) or not _SAFE_LABEL_RE.fullmatch(surface)
        or not isinstance(fault_class, str) or not _SAFE_LABEL_RE.fullmatch(fault_class)
        or care_class not in CARE_CLASSES
    ):
        return None
    opened_dt = _parse_iso_utc(raw.get("opened_at"))
    seen_dt = _parse_iso_utc(raw.get("last_seen_at"))
    resolved_iso = _valid_optional_ts(raw.get("resolved_at"))
    notified_iso = _valid_optional_ts(raw.get("notified_at"))
    if (
        opened_dt is None or seen_dt is None
        or notified_iso == ""
        or (status == "open" and resolved_iso is not None)
        or (status == "resolved" and (resolved_iso is None or resolved_iso == ""))
    ):
        return None
    reason_raw = raw.get("reason_code")
    if reason_raw is not None and (not isinstance(reason_raw, str) or not _SAFE_REASON_RE.fullmatch(reason_raw)):
        return None
    src_id = raw.get("source_incident_id")
    if src_id is not None and _safe_source_incident_id(src_id) is None:
        return None
    scope_tag = raw.get("scope_tag")
    if scope_tag is not None and (
        not isinstance(scope_tag, str) or (scope_tag != "" and not _SAFE_LABEL_RE.fullmatch(scope_tag))
    ):
        return None
    return {
        "incident_key": key, "incident_id": inc_id,
        "surface": surface, "fault_class": fault_class,
        "care_class": care_class, "reason_code": reason_raw,
        "source_incident_id": src_id, "scope_tag": scope_tag,
        "episode_seq": seq, "status": status,
        "opened_at": _iso_utc(opened_dt), "last_seen_at": _iso_utc(seen_dt),
        "resolved_at": resolved_iso, "notified_at": notified_iso,
    }


def load_incidents(brainiac_home: Path) -> dict[str, dict[str, Any]]:
    """Read host-private incident state; corrupt/incomplete records are dropped safely."""
    try:
        data = json.loads(read_regular_text(incidents_path(brainiac_home)))
    except (OSError, ValueError):
        return {}
    sv = data.get("schema_version") if isinstance(data, dict) else None
    if not (_is_exact_int(sv) and sv == INCIDENTS_SCHEMA_VERSION):
        return {}
    items = data.get("incidents")
    if not isinstance(items, dict):
        return {}
    valid: dict[str, dict[str, Any]] = {}
    for k, v in items.items():
        rec = _validate_incident_record(str(k), v)
        if rec is not None:
            valid[rec["incident_key"]] = rec
    return valid


def _save_incidents(brainiac_home: Path, incidents: dict[str, dict[str, Any]]) -> bool:
    """Persist incident state; storage errors degrade without aborting alert reads."""
    from ..atomic_temp import write_text_atomic

    path = incidents_path(brainiac_home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            path,
            json.dumps({"schema_version": INCIDENTS_SCHEMA_VERSION, "incidents": incidents}, sort_keys=True),
        )
    except OSError:
        return False
    return True


def _prior_recovered_between_checks(
    prior: dict[str, Any],
    *,
    recovered_at: datetime.datetime | None,
    source_incident_id: str | None,
) -> bool:
    """True when source metadata proves the open episode recovered since it opened."""
    opened = _parse_iso_utc(prior.get("opened_at"))
    if recovered_at is not None and opened is not None and recovered_at > opened:
        return True
    prior_src = prior.get("source_incident_id")
    if isinstance(source_incident_id, str) and source_incident_id and isinstance(prior_src, str) and prior_src:
        return source_incident_id != prior_src
    return False


def reconcile_incident(
    brainiac_home: Path,
    *,
    surface: str,
    fault_class: str,
    active: bool,
    care_class: str = CLASS_EXHAUSTED,
    reason_code: str | None = None,
    now: datetime.datetime | None = None,
    recovered_at: datetime.datetime | None = None,
    source_incident_id: str | None = None,
    scope_tag: str | None = None,
) -> dict[str, Any]:
    """Maintain a stable incident key across runs, clear on verified recovery,
    and increment ``episode_seq`` on fresh recurrence.

    Pure episode lifecycle management: never marks ``notified_at`` and never
    writes ``notice_emitted`` to the care log. Delivery acknowledgement happens
    strictly in :func:`mark_incident_notified` when a banner is actually rendered.
    """
    now_dt = _utc_now(now)
    now_iso = _iso_utc(now_dt)
    incident_key = f"{surface}:{fault_class}"
    incidents = load_incidents(brainiac_home)
    prior = incidents.get(incident_key)
    safe_reason = safe_reason_label(reason_code) if reason_code else None
    safe_src_id = _safe_source_incident_id(source_incident_id)

    if active:
        still_open = (
            isinstance(prior, dict)
            and prior.get("status") == "open"
            and not _prior_recovered_between_checks(
                prior, recovered_at=recovered_at, source_incident_id=safe_src_id,
            )
        )
        if still_open:
            updated = {
                **prior,
                "care_class": care_class,
                "reason_code": safe_reason or prior.get("reason_code"),
                "source_incident_id": safe_src_id or prior.get("source_incident_id"),
                "scope_tag": scope_tag if scope_tag is not None else prior.get("scope_tag"),
                "last_seen_at": now_iso,
                "resolved_at": None,
            }
            incidents[incident_key] = updated
            _save_incidents(brainiac_home, incidents)
            return {
                **updated,
                "is_new_episode": False,
                "already_notified": updated.get("notified_at") is not None,
            }

        seq = (prior["episode_seq"] if isinstance(prior, dict) else 0) + 1
        incident_id = f"{incident_key}:{seq}"
        entry = {
            "incident_key": incident_key, "incident_id": incident_id,
            "surface": surface, "fault_class": fault_class,
            "care_class": care_class, "reason_code": safe_reason,
            "source_incident_id": safe_src_id, "scope_tag": scope_tag,
            "episode_seq": seq, "status": "open",
            "opened_at": now_iso, "last_seen_at": now_iso,
            "resolved_at": None, "notified_at": None,
        }
        incidents[incident_key] = entry
        _save_incidents(brainiac_home, incidents)
        return {**entry, "is_new_episode": True, "already_notified": False}

    if isinstance(prior, dict) and prior.get("status") == "open":
        resolved = {**prior, "status": "resolved", "last_seen_at": now_iso, "resolved_at": now_iso}
        incidents[incident_key] = resolved
        _save_incidents(brainiac_home, incidents)
        return {**resolved, "recovered": True}
    return {"incident_key": incident_key, "status": "clear", "recovered": False}


def mark_incident_notified(
    brainiac_home: Path,
    *,
    incident_key: str,
    incident_id: str,
    care_class: str,
    reason_code: str | None = None,
    now: datetime.datetime | None = None,
) -> bool:
    """Record delivery of an actionable incident episode when a banner is emitted.

    Idempotent per ``(incident_key, incident_id)``: returns False if already
    notified or non-actionable. Storage errors degrade cleanly without raising.
    """
    if not is_actionable_class(care_class):
        return False
    now_dt = _utc_now(now)
    now_iso = _iso_utc(now_dt)
    incidents = load_incidents(brainiac_home)
    rec = incidents.get(incident_key)
    if isinstance(rec, dict) and rec.get("status") == "open" and rec.get("incident_id") == incident_id:
        if rec.get("notified_at") is not None:
            return False
        incidents[incident_key] = {**rec, "notified_at": now_iso, "last_seen_at": now_iso}
        _save_incidents(brainiac_home, incidents)
    try:
        from ..maintenance import care_log as clog

        clog.record_care_event(
            "notice_emitted", scope="host", brainiac_home=brainiac_home,
            day=now_dt.date(), ts=now_iso,
            reason_code=safe_reason_label(reason_code) if reason_code else None,
            incident_id=incident_id, event_id=f"notice:{incident_id}",
        )
    except OSError:
        pass
    return True


def scope_tag_hash(scope: str) -> str:
    """Privacy-safe 12-hex tag for a non-empty alert scope (empty -> '')."""
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:12] if scope else ""


def reconcile_generic_alert_incidents(
    brainiac_home: Path,
    items: list[dict[str, Any]],
    *,
    raw_scopes: list[str],
    inspected_scope_tags: set[str] | None,
    now: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    """Attach stable incident tracking to every actionable host alert lacking one,
    and resolve any previously-open generic ``alert:*`` incidents now clear."""
    now_dt = _utc_now(now)
    active_generic: set[str] = set()
    enriched: list[dict[str, Any]] = []
    for item, raw_scope in zip(items, raw_scopes):
        cclass = classify_alert(item)
        if (
            not is_actionable_class(cclass)
            or (isinstance(item.get("incident_key"), str) and item.get("incident_key")
                and isinstance(item.get("incident_id"), str) and item.get("incident_id"))
        ):
            enriched.append(item)
            continue
        safe_key = re.sub(r"[^a-z0-9_-]+", "_", str(item.get("key") or "unknown").lower()).strip("_")[:48] or "unknown"
        stag = scope_tag_hash(raw_scope)
        fault_class = f"{safe_key}_{stag}" if stag else safe_key
        inc = reconcile_incident(
            brainiac_home, surface="alert", fault_class=fault_class,
            active=True, care_class=cclass, reason_code=safe_key,
            now=now_dt, scope_tag=stag,
        )
        active_generic.add(inc["incident_key"])
        enriched.append({
            **item,
            "incident_key": inc["incident_key"],
            "incident_id": inc["incident_id"],
            "is_new_episode": bool(inc.get("is_new_episode", True)),
            "already_notified": bool(inc.get("already_notified", False)),
            "reason_code": item.get("reason_code") or safe_key,
        })

    # Resolve previously-open generic `alert:*` incidents covered by this sweep.
    for key, rec in load_incidents(brainiac_home).items():
        if rec.get("surface") != "alert" or rec.get("status") != "open" or key in active_generic:
            continue
        stag = rec.get("scope_tag") or ""
        if inspected_scope_tags is None or stag in inspected_scope_tags:
            reconcile_incident(
                brainiac_home, surface="alert", fault_class=rec["fault_class"],
                active=False, now=now_dt,
            )
    return enriched


def _read_lookup_file(brainiac_home: Path) -> dict[str, Any] | None:
    """Read host-private ``update-lookup-state.json`` without importing ``brain.update``."""
    path = Path(brainiac_home) / "update-lookup-state.json"
    if not path.exists():
        return None
    try:
        data = json.loads(read_regular_text(path))
    except (OSError, ValueError):
        return {"corrupt": True, "outcome": "lookup_failed", "reason_code": "lookup_malformed"}
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return {"corrupt": True, "outcome": "lookup_failed", "reason_code": "lookup_malformed"}
    return data


def update_check_summary(
    brainiac_home: Path,
    *,
    now: float | None = None,
    clocks: scheduled.Clocks | None = None,
) -> dict[str, Any]:
    """Privacy-safe summary of the last confirmed update check for reports and alerts."""
    lookup = _read_lookup_file(brainiac_home)
    if lookup is None:
        return {
            "status": "unobserved", "last_confirmed_at": None, "last_attempt_at": None,
            "reason_code": "unobserved", "awake_seconds_since_confirmed": None,
            "awake_stale": False, "trust_failure": False, "care_class": CLASS_INFORMATIONAL,
        }
    if lookup.get("corrupt"):
        return {
            "status": "corrupt", "last_confirmed_at": None, "last_attempt_at": None,
            "reason_code": "lookup_malformed", "awake_seconds_since_confirmed": None,
            "awake_stale": False, "trust_failure": True, "care_class": CLASS_TRUST_FAILURE,
        }
    outcome = str(lookup.get("outcome") or "unobserved")
    reason_code = safe_reason_label(lookup.get("reason_code") or "unknown")
    last_trusted = _parse_iso_utc(lookup.get("last_trusted_at"))
    checked_at = _parse_iso_utc(lookup.get("checked_at"))
    last_iso = _iso_utc(last_trusted) if last_trusted else None
    att_iso = _iso_utc(checked_at) if checked_at else None

    raw_inc = lookup.get("incident")
    inc: dict[str, Any] = raw_inc if isinstance(raw_inc, dict) else {}
    src_inc_id = inc.get("incident_id") if isinstance(inc.get("incident_id"), str) else None
    now_epoch = time.time() if now is None else float(now)

    if reason_code in TRUST_FAILURE_REASON_CODES:
        return {
            "status": "trust_failure", "last_confirmed_at": last_iso, "last_attempt_at": att_iso,
            "reason_code": reason_code, "awake_seconds_since_confirmed": None,
            "awake_stale": False, "trust_failure": True, "care_class": CLASS_TRUST_FAILURE,
            "source_incident_id": src_inc_id,
        }
    if outcome in ("current", "update_available"):
        if last_trusted is None:
            return {
                "status": "corrupt", "last_confirmed_at": None, "last_attempt_at": att_iso,
                "reason_code": "lookup_malformed", "awake_seconds_since_confirmed": None,
                "awake_stale": False, "trust_failure": True, "care_class": CLASS_TRUST_FAILURE,
                "source_incident_id": src_inc_id,
            }
        awake_s = scheduled.awake_seconds_since(last_trusted.timestamp(), now=now_epoch, clocks=clocks)
        stale = awake_s is not None and awake_s >= UPDATE_CHECK_STALE_AWAKE_SECONDS
        return {
            "status": outcome, "last_confirmed_at": last_iso, "last_attempt_at": att_iso,
            "reason_code": "check_overdue" if stale else reason_code,
            "awake_seconds_since_confirmed": awake_s, "awake_stale": stale,
            "trust_failure": False, "care_class": CLASS_EXHAUSTED if stale else CLASS_SILENT,
            "source_incident_id": src_inc_id,
        }
    anchor_dt = last_trusted or _parse_iso_utc(inc.get("opened_at")) or checked_at
    awake_s = (scheduled.awake_seconds_since(anchor_dt.timestamp(), now=now_epoch, clocks=clocks)
               if anchor_dt is not None else None)
    stale = awake_s is not None and awake_s >= UPDATE_CHECK_STALE_AWAKE_SECONDS
    return {
        "status": "lookup_failed", "last_confirmed_at": last_iso, "last_attempt_at": att_iso,
        "reason_code": reason_code, "awake_seconds_since_confirmed": awake_s,
        "awake_stale": stale, "trust_failure": False,
        "care_class": CLASS_EXHAUSTED if stale else CLASS_RETRYABLE,
        "source_incident_id": src_inc_id,
    }


def _lookup_alert_item(
    key: str, *, care_class: str, reason: str, incident_key: str, incident_id: str,
    explanation: str, next_step: str, confirm: str,
    is_new_episode: bool = True, already_notified: bool = False,
) -> dict[str, Any]:
    return {
        "key": key,
        "text": format_actionable_notice(explanation, next_step, confirm),
        "scope": "",
        "care_class": care_class,
        "reason_code": reason,
        "incident_key": incident_key,
        "incident_id": incident_id,
        "is_new_episode": is_new_episode,
        "already_notified": already_notified,
        "explanation": explanation,
        "next_step": next_step,
        "confirm": confirm,
    }


def _resolve_inactive_lookup_faults(
    brainiac_home: Path, *, active_fault: str | None, now_dt: datetime.datetime,
) -> None:
    for fc in ("check_stale", "trust_failure", "corrupt"):
        if fc != active_fault:
            reconcile_incident(
                brainiac_home, surface="update-lookup", fault_class=fc,
                active=False, now=now_dt,
            )


def update_lookup_alerts(
    home: Path | None = None,
    *,
    brainiac_home: Path | None = None,
    now: float | None = None,
    clocks: scheduled.Clocks | None = None,
    persist_incidents: bool = True,
) -> list[dict[str, Any]]:
    """Evaluate host-private update lookup state under the unified care policy."""
    bhome = resolve_brainiac_home(home=home, brainiac_home=brainiac_home)
    summary = update_check_summary(bhome, now=now, clocks=clocks)
    now_dt = datetime.datetime.fromtimestamp(
        time.time() if now is None else float(now), tz=datetime.timezone.utc,
    )
    status, reason = summary["status"], summary["reason_code"]
    recovered_at = _parse_iso_utc(summary.get("last_confirmed_at"))
    src_inc_id = summary.get("source_incident_id")
    if status == "unobserved":
        if persist_incidents:
            _resolve_inactive_lookup_faults(bhome, active_fault=None, now_dt=now_dt)
        return []
    if status in ("current", "update_available") and not summary["awake_stale"]:
        if persist_incidents:
            _resolve_inactive_lookup_faults(bhome, active_fault=None, now_dt=now_dt)
        return []
    if summary["trust_failure"]:
        fc = "corrupt" if status == "corrupt" else "trust_failure"
        if persist_incidents:
            _resolve_inactive_lookup_faults(bhome, active_fault=fc, now_dt=now_dt)
            inc = reconcile_incident(
                bhome, surface="update-lookup", fault_class=fc,
                active=True, care_class=CLASS_TRUST_FAILURE, reason_code=reason,
                now=now_dt, recovered_at=recovered_at, source_incident_id=src_inc_id,
            )
        else:
            inc = {
                "incident_key": f"update-lookup:{fc}", "incident_id": f"update-lookup:{fc}:1",
                "is_new_episode": True, "already_notified": False,
            }
        return [_lookup_alert_item(
            "update:lookup-corrupt" if status == "corrupt" else "update:trust-failure",
            care_class=CLASS_TRUST_FAILURE, reason=reason,
            incident_key=str(inc["incident_key"]), incident_id=str(inc["incident_id"]),
            is_new_episode=bool(inc.get("is_new_episode", True)),
            already_notified=bool(inc.get("already_notified", False)),
            explanation=f"Release verification failed and automatic updates are held (reason: {reason})",
            next_step="Run 'brain update --check' to inspect release trust before updating",
            confirm="Confirm recovery with 'brain alerts'",
        )]
    if summary["awake_stale"]:
        if persist_incidents:
            _resolve_inactive_lookup_faults(bhome, active_fault="check_stale", now_dt=now_dt)
            inc = reconcile_incident(
                bhome, surface="update-lookup", fault_class="check_stale",
                active=True, care_class=CLASS_EXHAUSTED, reason_code=reason,
                now=now_dt, recovered_at=recovered_at, source_incident_id=src_inc_id,
            )
        else:
            inc = {
                "incident_key": "update-lookup:check_stale", "incident_id": "update-lookup:check_stale:1",
                "is_new_episode": True, "already_notified": False,
            }
        last_at = summary["last_confirmed_at"] or "never"
        return [_lookup_alert_item(
            "update:check-stale",
            care_class=CLASS_EXHAUSTED, reason=reason,
            incident_key=str(inc["incident_key"]), incident_id=str(inc["incident_id"]),
            is_new_episode=bool(inc.get("is_new_episode", True)),
            already_notified=bool(inc.get("already_notified", False)),
            explanation=f"No confirmed Brainiac release check in over 24 awake hours (last confirmed: {last_at}; reason: {reason})",
            next_step="Reconnect to the network and run 'brain update --check'",
            confirm="Confirm recovery with 'brain alerts'",
        )]
    if persist_incidents:
        _resolve_inactive_lookup_faults(bhome, active_fault=None, now_dt=now_dt)
    return []


def stopped_warning(vault: str | Path | None, *, role: str = "host") -> str | None:
    """``WARNING`` when the job is known to have stopped, else None. Never
    raises: a failing check must leave the caller's reply unchanged."""
    try:
        if vault and role == "host" and _known_stopped(Path(vault)):
            return WARNING
    except Exception:  # noqa: BLE001 — a broken check must never break a search
        pass
    return None


def _clock_jump_conflict(record: dict[str, Any] | None, measured: tuple[float, float]) -> bool:
    """True when a saved ``awake_clock.awake`` shows <2h of real awake time on
    this boot (e.g. wall clock jumped forward), or is negative/malformed.
    A restart resets ``awake_now`` below ``saved_awake`` and is NOT a conflict:
    post-restart overdue checks rely on ``awake_now``."""
    stamp = (record or {}).get("awake_clock")
    if not isinstance(stamp, dict):
        return False
    saved_awake = scheduled._number(stamp.get("awake"))
    if saved_awake is None:
        return False
    if saved_awake < 0:
        return True
    awake_now, _ = measured
    return awake_now >= saved_awake and (awake_now - saved_awake) < scheduled.OVERDUE_AWAKE_SECONDS


def _known_stopped(vault: Path) -> bool:
    measured = scheduled._system_clocks()
    if measured is None:  # no awake clock (Windows): sleep looks like a stop
        return False
    now, state = time.time(), vault / ".brain"
    registered = _load(state / scheduled.REGISTRATION_FILE)
    success = _load(state / scheduled.SUCCESS_FILE)
    if registered is None or not _usable(registered["registered_epoch"], now):
        return False
    if success is not None and not _usable(success["started_epoch"], now):
        return False
    if _clock_jump_conflict(registered, measured) or _clock_jump_conflict(success, measured):
        return False
    if not scheduled.scheduled_run_alerts(
            vault, "", now=now, clocks=lambda: measured,
            job_installed=lambda: scheduled.job_installed(vault)):
        return False
    # Lock before feed/busy: a run writes its records, then drops its lock.
    if _running_now(vault):
        return False
    from .._support.maintain_state_read import parse_stamp
    from ._common import CURRENT_FINDINGS_FILE

    # Re-read busy/success after the lock check so a run that finished during
    # the check is observed, not missed.
    busy = _load(state / scheduled.BUSY_FILE) or {}
    success_after = _load(state / scheduled.SUCCESS_FILE) or success
    if _clock_jump_conflict(success_after, measured):
        return False
    # Nor may a run have ENDED in the last 2 hours of use. The success record
    # counts from the START, so a long run looks overdue the moment it ends.
    # The feed covers a run started by hand, the busy record a run that found
    # another writer at work.
    feed = _load(state / "notify-sent" / CURRENT_FINDINGS_FILE) or {}
    stamps = [parse_stamp((success_after or {}).get("finished_at")),
              parse_stamp(feed.get("generated_at"))]
    ended = [s.timestamp() if s else None for s in stamps]
    ended.append(scheduled._number(busy.get("epoch")))
    return all(scheduled.awake_seconds_since(at, now=now, clocks=lambda: measured)
               >= scheduled.OVERDUE_AWAKE_SECONDS for at in ended if at is not None)


def _load(path: Path) -> dict[str, Any] | None:
    """The JSON object in ``path``, or None when the file is truly absent.
    Raises on anything else: an unreadable record proves nothing. Only a plain
    file is opened, so a pipe in its place cannot block a search."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"{path.name} is not a plain file")
    data = json.loads(read_regular_text(path))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return data


def _usable(value: Any, now: float) -> bool:
    at = scheduled._number(value)
    return at is not None and 0 < at <= now + scheduled.FUTURE_SLACK


def _running_now(vault: Path) -> bool:
    """A run holds ``maintain.lock`` from start to end (a first index can take
    hours). Only a lock whose process is proven dead counts as not running."""
    from .. import config
    from .._support.maintain_state_read import maintain_lock_holder_is_dead

    held = _load(config.maintain_lock_path(vault))
    return held is not None and not maintain_lock_holder_is_dead(held)
