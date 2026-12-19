"""``brain update``'s update-state record + FIX-04 bounded retry.

Split out of :mod:`brain.update` purely to keep that file under the file-size
ratchet — no behaviour change. Every name here is re-exported from
``brain.update`` (see that module), so every existing
``brain.update.<name>`` caller and monkeypatch target is unchanged.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from ..doctor import _compare
from ..doctor.staging import (
    _is_timeout_error,
    _is_valid_version_string,
    _loads_json_strict,
    fetch_pypi_latest_version,
    fetch_pypi_latest_version_detailed,
)
from ..lock import WriterLockBusy, writer_lock

LOOKUP_STATE_SCHEMA_VERSION = 1
LOOKUP_STATE_FILENAME = "update-lookup-state.json"
LOOKUP_LOCK_FILENAME = "update-lookup.lock"
TRUSTED_LOOKUP_OUTCOMES = frozenset({"current", "update_available"})
_LOOKUP_COOLDOWN_DEFAULT = 300.0
_LOOKUP_LOCK_TIMEOUT = 15.0
_LOOKUP_THREAD_LOCK = threading.Lock()


def update_state_path(brainiac_home: Path) -> Path:
    return brainiac_home / "update-state.json"


def read_update_state(brainiac_home: Path) -> Optional[dict]:
    try:
        import json
        return json.loads(update_state_path(brainiac_home).read_text(encoding="utf-8"))
    except Exception:  # fail-open: unreadable state reads as absent  # noqa: BLE001 — returns None, so unreadable state reads as absent
        return None


def failure_is_moot(state: Optional[dict], installed: Optional[str]) -> bool:
    """True when a recorded FAILED update targeted a version the machine has
    SINCE REACHED — the record describes a past state and must stop nagging.

    Nothing else clears a `failed` record: the availability check writes one
    only when an update IS available, so once the machine catches up (manually,
    or by a later version applying cleanly) the stale banner ran on in every
    session until the hook's 7-day freshness window expired. Judged on the
    DETERMINED comparison installed >= the version that failed — never on
    `available: False`, which also means "could not check".
    """
    target = (state or {}).get("latest")
    if (state or {}).get("components") and installed == target:
        return False
    if not target or not installed:
        return False
    try:
        return _compare(str(installed), str(target)) >= 0
    except Exception:  # fail-open: unparseable version compares as not up to date  # noqa: BLE001 — returns False, so the recorded failure keeps being reported
        return False


def write_update_state(
    brainiac_home: Path, *, status: str, installed: Optional[str] = None,
    latest: Optional[str] = None, source: Optional[str] = None,
    at: Optional[str] = None, detail: str = "",
    attempts: int = 0, attempted_on: Optional[str] = None,
    escalated: bool = False, components: list[str] | None = None,
) -> Path:
    """Persist the auto-update record the session-start hook reads (file-only,
    no engine call). ``status`` ∈ {available, applied, held, repairing, failed}.

    FIX-04 fields (``attempts``/``attempted_on``/``escalated``): the whole
    record is REWRITTEN on every call (never merged), so every caller passes
    its own retry bookkeeping explicitly rather than relying on a prior
    write's values surviving — a caller that forgot would silently reset the
    counter to 0 every hour."""
    import json
    p = update_state_path(brainiac_home)
    p.parent.mkdir(parents=True, exist_ok=True)
    from ..atomic_temp import write_text_atomic
    write_text_atomic(p, json.dumps({
        "status": status, "installed": installed, "latest": latest,
        "source": source, "at": at, "detail": detail,
        "attempts": attempts, "attempted_on": attempted_on,
        "escalated": escalated, **({"components": components} if components else {}),
    }))
    return p


#: FIX-04 — bounded update retry. Matches the registry's ``escalate_after``
#: for ``update:available``/``update:failed`` (both -> ``update_retry``, 3) by
#: construction: "exhausted" and "would escalate the branch" are one number.
UPDATE_RETRY_ESCALATE_AFTER = 3


def retry_decision(previous: Optional[dict], today: Any) -> str:
    """``"retry" | "wait" | "escalate"`` for a SAME-version update that
    previously failed.

    Host-global, not per-vault (HARDENED:adv-2026-08-20 — update is one
    engine install shared by every vault on this host, so its retry state is
    ``update-state.json`` itself, never a per-vault row). At most one retry
    ATTEMPT per calendar day (``attempted_on``) — the hourly maintain umbrella
    would otherwise turn 3 attempts into 3 hours — and past
    ``UPDATE_RETRY_ESCALATE_AFTER`` attempts the version is ESCALATED: no more
    automatic retries until a newer version appears or an owner re-runs
    ``brain update`` by hand (which starts a fresh record via
    ``check_update_available``, not this counter)."""
    attempts = int((previous or {}).get("attempts", 0) or 0)
    if attempts >= UPDATE_RETRY_ESCALATE_AFTER:
        return "escalate"
    if (previous or {}).get("attempted_on") == today.isoformat():
        return "wait"
    return "retry"


def _utc_now(now: Optional[datetime.datetime] = None) -> datetime.datetime:
    dt = now or datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _format_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: Any) -> Optional[datetime.datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        dt = datetime.datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith("Z") else text
        )
    except ValueError:
        return None
    return dt.astimezone(datetime.timezone.utc) if dt.tzinfo is not None else None


def lookup_state_path(brainiac_home: Path) -> Path:
    return brainiac_home / LOOKUP_STATE_FILENAME


def _corrupt_lookup(schema_version: Any = None) -> dict[str, Any]:
    return {
        "corrupt": True,
        "schema_version": schema_version,
        "outcome": "lookup_failed",
        "reason_code": "lookup_malformed",
    }


def _is_optional_str(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _is_exact_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _trusted_outcome_consistent(outcome: Any, installed: Any, latest: Any) -> bool:
    if not isinstance(outcome, str) or outcome not in TRUSTED_LOOKUP_OUTCOMES:
        return False
    if not _is_valid_version_string(installed) or not _is_valid_version_string(latest):
        return False
    cmp_val = _compare(str(installed).strip(), str(latest).strip())
    return cmp_val < 0 if outcome == "update_available" else cmp_val >= 0


def _valid_last_trusted_result(ltr: Any) -> bool:
    if ltr is None:
        return True
    if not isinstance(ltr, dict):
        return False
    if not _trusted_outcome_consistent(ltr.get("outcome"), ltr.get("installed"), ltr.get("latest")):
        return False
    return all(_is_optional_str(ltr.get(k)) for k in ("source", "channel", "reason_code"))


def _valid_lookup_incident(inc: Any) -> bool:
    if inc is None:
        return True
    if not isinstance(inc, dict):
        return False
    status = inc.get("status")
    if not isinstance(status, str) or status not in ("open", "resolved"):
        return False
    seq = inc.get("episode_seq")
    if seq is not None and not (_is_exact_int(seq) and seq >= 0):
        return False
    return all(
        _is_optional_str(inc.get(k))
        for k in ("incident_id", "opened_at", "last_seen_at", "resolved_at", "reason_code")
    )


def _valid_lookup_fields(data: dict[str, Any]) -> bool:
    str_fields = (
        "updated_at", "checked_at", "last_trusted_at", "reason_code",
        "detail", "installed", "latest", "source", "source_key", "channel",
    )
    if not all(_is_optional_str(data.get(k)) for k in str_fields):
        return False
    cf = data.get("consecutive_failures")
    if cf is not None and not (_is_exact_int(cf) and cf >= 0):
        return False
    return (
        _valid_last_trusted_result(data.get("last_trusted_result"))
        and _valid_lookup_incident(data.get("incident"))
    )


def read_lookup_state(brainiac_home: Path) -> Optional[dict[str, Any]]:
    """Read host-private lookup state, failing closed on corrupt, mistyped, or contradictory records."""
    path = lookup_state_path(brainiac_home)
    if not path.exists():
        return None
    try:
        data = _loads_json_strict(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - fail closed on corrupt record
        return _corrupt_lookup()
    if not isinstance(data, dict):
        return _corrupt_lookup()
    sv = data.get("schema_version")
    if not _is_exact_int(sv) or sv != LOOKUP_STATE_SCHEMA_VERSION:
        return _corrupt_lookup(sv)
    outcome = data.get("outcome")
    if not isinstance(outcome, str) or outcome not in ("current", "update_available", "lookup_failed"):
        return _corrupt_lookup(sv)
    if outcome in TRUSTED_LOOKUP_OUTCOMES and not _trusted_outcome_consistent(
        outcome, data.get("installed"), data.get("latest"),
    ):
        return _corrupt_lookup(sv)
    if not _valid_lookup_fields(data):
        return _corrupt_lookup(sv)
    return data


def _next_lookup_incident(
    prior_incident: Optional[dict[str, Any]],
    *,
    outcome: str,
    reason_code: str,
    now_iso: str,
) -> Optional[dict[str, Any]]:
    prior = prior_incident if isinstance(prior_incident, dict) else None
    if outcome == "lookup_failed":
        if prior and prior.get("status") == "open":
            return {
                **prior,
                "last_seen_at": now_iso,
                "reason_code": reason_code,
                "resolved_at": None,
            }
        seq = int((prior or {}).get("episode_seq", 0) or 0) + 1
        return {
            "incident_id": f"update-lookup:lookup_failed:{seq}",
            "status": "open",
            "episode_seq": seq,
            "opened_at": now_iso,
            "last_seen_at": now_iso,
            "resolved_at": None,
            "reason_code": reason_code,
        }
    if prior and prior.get("status") == "open":
        return {
            **prior,
            "status": "resolved",
            "last_seen_at": now_iso,
            "resolved_at": now_iso,
        }
    return prior


def record_lookup_state(
    brainiac_home: Path,
    *,
    outcome: str,
    reason_code: str,
    installed: Optional[str],
    latest: Optional[str],
    source: Optional[str],
    channel: Optional[str],
    source_key: Optional[str] = None,
    detail: str = "",
    now: Optional[datetime.datetime] = None,
) -> dict[str, Any]:
    """Persist lookup outcome and last trusted check time separately from install state."""
    existing = read_lookup_state(brainiac_home)
    if (
        existing
        and existing.get("corrupt")
        and not isinstance(existing.get("schema_version"), bool)
        and isinstance(existing.get("schema_version"), int)
        and existing["schema_version"] > LOOKUP_STATE_SCHEMA_VERSION
    ):
        return existing
    prior = existing if (existing and not existing.get("corrupt")) else {}
    now_iso = _format_utc(_utc_now(now))
    trusted = outcome in TRUSTED_LOOKUP_OUTCOMES
    if trusted:
        last_trusted_at = now_iso
        last_trusted_result: Optional[dict[str, Any]] = {
            "installed": installed,
            "latest": latest,
            "source": source,
            "channel": channel,
            "outcome": outcome,
            "reason_code": reason_code,
        }
        consecutive_failures = 0
    else:
        last_trusted_at = prior.get("last_trusted_at")
        last_trusted_result = prior.get("last_trusted_result")
        consecutive_failures = int(prior.get("consecutive_failures", 0) or 0) + 1

    record: dict[str, Any] = {
        "schema_version": LOOKUP_STATE_SCHEMA_VERSION,
        "updated_at": now_iso,
        "checked_at": now_iso,
        "last_trusted_at": last_trusted_at,
        "last_trusted_result": last_trusted_result,
        "outcome": outcome,
        "reason_code": reason_code,
        "detail": detail[:200],
        "installed": installed,
        "latest": latest,
        "source": source,
        "source_key": source_key,
        "channel": channel,
        "consecutive_failures": consecutive_failures,
        "incident": _next_lookup_incident(
            prior.get("incident"),
            outcome=outcome,
            reason_code=reason_code,
            now_iso=now_iso,
        ),
    }
    path = lookup_state_path(brainiac_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    from ..atomic_temp import write_text_atomic

    write_text_atomic(path, json.dumps(record))
    return record


def lookup_source_key(
    channel: str, engine_src: Optional[Path], brainiac_home: Optional[Path] = None,
) -> str:
    """Canonical identity of the update source so switching registry, pilot, or checkout invalidates cache."""
    from ..doctor import (
        CHANNEL_EDITABLE,
        CHANNEL_PIP_USER,
        CHANNEL_PIPX,
        CHANNEL_PYPI_UV,
        CHANNEL_VENV_WHEEL,
    )
    from ..doctor.staging import _PYPI_BASE_URL_ENV, _resolve_pypi_url

    if channel == CHANNEL_EDITABLE:
        if engine_src is None:
            return "local-ssot:none"
        try:
            return f"local-ssot:{engine_src.resolve()}"
        except OSError:
            return f"local-ssot:{engine_src}"
    if channel in (CHANNEL_PYPI_UV, CHANNEL_PIPX, CHANNEL_PIP_USER, CHANNEL_VENV_WHEEL):
        if brainiac_home is not None:
            from .release_policy import policy_source_fingerprint

            fp = policy_source_fingerprint(brainiac_home)
            if fp:
                return fp
        url, err, _ = _resolve_pypi_url("brainiac-cli")
        if url and not err:
            return f"pypi:{url}"
        raw_base = os.environ.get(_PYPI_BASE_URL_ENV, "").strip()
        digest = hashlib.sha256(raw_base.encode("utf-8")).hexdigest()[:16]
        return f"pypi:invalid:sha256:{digest}"
    return f"unsupported:{channel}"


def cached_lookup_is_fresh(
    state: Optional[dict[str, Any]],
    *,
    installed: Optional[str],
    channel: str,
    cooldown_seconds: float,
    source_key: Optional[str] = None,
    now: Optional[datetime.datetime] = None,
) -> bool:
    """True when a recent host-wide lookup can be reused across vaults.

    A backward clock jump (age < 0), expired window, corrupt record, source
    change, or version change always forces a fresh lookup.
    """
    if cooldown_seconds <= 0 or not state or state.get("corrupt"):
        return False
    if state.get("installed") != installed or state.get("channel") != channel:
        return False
    if source_key is not None and state.get("source_key") != source_key:
        return False
    checked = _parse_utc(state.get("checked_at"))
    if checked is None:
        return False
    age = (_utc_now(now) - checked).total_seconds()
    return 0.0 <= age < cooldown_seconds


def lookup_cooldown_seconds(explicit: Optional[float]) -> float:
    raw = explicit if explicit is not None else os.environ.get("BRAIN_UPDATE_CHECK_COOLDOWN_SECONDS", "")
    if raw == "":
        return _LOOKUP_COOLDOWN_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return _LOOKUP_COOLDOWN_DEFAULT
    return val if math.isfinite(val) and val >= 0 else _LOOKUP_COOLDOWN_DEFAULT


def run_pypi_fetch(fetch: Callable[[], Any]) -> dict[str, Any]:
    import urllib.error

    if fetch is fetch_pypi_latest_version:
        return fetch_pypi_latest_version_detailed()
    try:
        raw = fetch()
    except urllib.error.HTTPError as exc:
        return {"ok": False, "version": None, "reason_code": "lookup_http_error",
                "detail": f"HTTP {exc.code}: {exc.reason}"}
    except Exception as exc:  # noqa: BLE001 - injected fetch boundary
        if _is_timeout_error(exc):
            return {"ok": False, "version": None, "reason_code": "lookup_timeout",
                    "detail": f"timeout: {exc}"}
        code = "lookup_malformed" if isinstance(exc, (ValueError, TypeError)) else "lookup_network_error"
        return {"ok": False, "version": None, "reason_code": code,
                "detail": f"{type(exc).__name__}: {exc}"}
    if isinstance(raw, dict) and "ok" in raw:
        ok_val = raw.get("ok")
        if not isinstance(ok_val, bool):
            return {"ok": False, "version": None, "reason_code": "lookup_malformed",
                    "detail": f"invalid ok flag: {ok_val!r}"}
        if ok_val and not _is_valid_version_string(raw.get("version")):
            return {"ok": False, "version": None, "reason_code": "lookup_malformed",
                    "detail": f"invalid version: {raw.get('version')!r}"}
        out_res: dict[str, Any] = {
            "ok": ok_val,
            "version": str(raw["version"]).strip() if ok_val else None,
            "reason_code": str(raw.get("reason_code") or ("ok" if ok_val else "lookup_network_error")),
            "detail": str(raw.get("detail") or ""),
        }
        if raw.get("source"):
            out_res["source"] = raw["source"]
        if raw.get("policy_verdict") is not None:
            out_res["policy_verdict"] = raw["policy_verdict"]
        return out_res
    if raw is None:
        return {"ok": False, "version": None, "reason_code": "lookup_network_error",
                "detail": "registry lookup returned no version"}
    if isinstance(raw, str) and _is_valid_version_string(raw):
        return {"ok": True, "version": raw.strip(), "reason_code": "ok", "detail": ""}
    return {"ok": False, "version": None, "reason_code": "lookup_malformed",
            "detail": f"invalid version: {raw!r}"}


def _info_from_lookup_record(
    record: dict[str, Any], *, installed: Optional[str], channel: str,
    engine_src: Optional[Path], brain_bin: Optional[Path], cached: bool,
) -> dict[str, Any]:
    outcome = str(record.get("outcome") or "lookup_failed")
    return {
        "available": outcome == "update_available",
        "installed": installed,
        "latest": record.get("latest"),
        "source": record.get("source"),
        "lookup_outcome": outcome,
        "reason_code": str(record.get("reason_code") or "lookup_network_error"),
        "lookup_detail": str(record.get("detail") or ""),
        "checked_at": record.get("checked_at"),
        "last_trusted_at": record.get("last_trusted_at"),
        "last_trusted_result": record.get("last_trusted_result"),
        "incident": record.get("incident"),
        "cached": cached,
        "channel": channel,
        "engine_src": engine_src,
        "brain_bin": str(brain_bin) if brain_bin else None,
    }


def coordinated_lookup(
    brainiac_home: Path, *, installed: Optional[str], channel: str,
    engine_src: Optional[Path], brain_bin: Optional[Path],
    check_fn: Callable[[], dict[str, Any]],
    now: Optional[datetime.datetime] = None,
    cooldown_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """Serialize host-wide update lookups across vaults and reuse fresh results."""
    cooldown = lookup_cooldown_seconds(cooldown_seconds)
    source_key = lookup_source_key(channel, engine_src, brainiac_home=brainiac_home)
    brainiac_home.mkdir(parents=True, exist_ok=True)
    try:
        with _LOOKUP_THREAD_LOCK, writer_lock(
            brainiac_home / LOOKUP_LOCK_FILENAME,
            verb="update-lookup",
            timeout=_LOOKUP_LOCK_TIMEOUT,
        ):
            existing = read_lookup_state(brainiac_home)
            if cached_lookup_is_fresh(
                existing, installed=installed, channel=channel,
                cooldown_seconds=cooldown, source_key=source_key, now=now,
            ):
                return _info_from_lookup_record(
                    existing or {}, installed=installed, channel=channel,
                    engine_src=engine_src, brain_bin=brain_bin, cached=True,
                )
            avail = check_fn()
            saved = record_lookup_state(
                brainiac_home,
                outcome=avail["lookup_outcome"],
                reason_code=avail["reason_code"],
                installed=installed,
                latest=avail.get("latest"),
                source=avail.get("source"),
                channel=channel,
                source_key=source_key,
                detail=str(avail.get("lookup_detail") or ""),
                now=now,
            )
            return {
                **avail,
                "checked_at": saved.get("checked_at"),
                "last_trusted_at": saved.get("last_trusted_at"),
                "last_trusted_result": saved.get("last_trusted_result"),
                "incident": saved.get("incident"),
                "cached": False,
                "channel": channel,
                "engine_src": engine_src,
                "brain_bin": str(brain_bin) if brain_bin else None,
            }
    except WriterLockBusy:
        existing = read_lookup_state(brainiac_home)
        if cached_lookup_is_fresh(
            existing, installed=installed, channel=channel,
            cooldown_seconds=cooldown, source_key=source_key, now=now,
        ):
            return _info_from_lookup_record(
                existing or {}, installed=installed, channel=channel,
                engine_src=engine_src, brain_bin=brain_bin, cached=True,
            )
        return {
            "available": False, "installed": installed, "latest": None, "source": None,
            "lookup_outcome": "lookup_failed", "reason_code": "lookup_timeout",
            "lookup_detail": "another vault lookup held the host lock past timeout",
            "checked_at": (existing or {}).get("checked_at"),
            "last_trusted_at": (existing or {}).get("last_trusted_at"),
            "last_trusted_result": (existing or {}).get("last_trusted_result"),
            "incident": (existing or {}).get("incident"),
            "cached": False,
            "channel": channel,
            "engine_src": engine_src,
            "brain_bin": str(brain_bin) if brain_bin else None,
        }
