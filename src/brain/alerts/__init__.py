"""``brain alerts`` — the ONE place that decides what a degraded vault is
saying, so every harness reads the same list from the same code.

Until 2026-08-14 this logic lived only inside a Claude Code SessionStart hook
(``~/.claude/hooks/brainiac-alerts.sh``). Codex, the Cowork VM and the Desktop
Code tab were locked out BY CONSTRUCTION, not by capability: the inputs are six
plain files and every harness can read files. The measured cost was a Cowork
session working for days against a vault whose ``unlinked_sources`` corpus
invariant had regressed, with no surface that could tell it. Moving the logic
into the engine makes the hook a thin caller and gives every other harness the
identical list.

Two design rules, both learned from earlier failures in this repo:

* **Silence must never be able to mean "could not look."** Some of the
  inputs live in the HOST home (``~/.brainiac``, ``~/.brain``) and the Cowork
  VM cannot reach them. On ``role=vm`` they are reported in ``unreachable``
  rather than quietly contributing nothing — the same posture ``doctor`` takes
  with its host-only surfaces.
* **Pure file reads.** No index, no embedder, no network, no signing key. This
  runs on every session start of every harness; it stays cheap enough that no
  one is tempted to disable it.
"""

from __future__ import annotations

import datetime
import glob
import os
import re
from pathlib import Path
from typing import Any

from .. import config as _config
from .._support.needs_you import needs_you
from . import care as care
from ._common import (
    CURRENT_FINDINGS_FILE as CURRENT_FINDINGS_FILE,
    _alert as _alert,
    _date as _date,
    _read_json as _read_json,
    _running_version as _running_version,
)
from .drafts import STUCK_DRAFT_HOURS, stuck_draft_alerts  # noqa: F401
from .scheduled import job_installed as scheduled_job_installed, scheduled_run_alerts

# `.staging` pulls in the Cowork leak scanner, so it loads on first use.
_STAGING_EXPORTS = frozenset({
    "_UNTRIAGED_FALLBACK", "_UNTRIAGED_PREFIX_FALLBACK", "_remediation",
    "_staged_versions", "_untriaged", "_untriaged_key", "_unwrap_untriaged",
    "host_vaults", "retrieval_watch_alerts", "RETRIEVAL_WATCH_UNREACHABLE",
    "staging_alerts",
})


def __getattr__(name: str) -> Any:
    if name == "staging" or name in _STAGING_EXPORTS:
        from importlib import import_module

        staging = import_module(".staging", __name__)
        return staging if name == "staging" else getattr(staging, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# `brain maintain` overwrites `notify-sent/current.json` at the end of every
# run with the findings TRUE AT THAT MOMENT. That file is this digest's feed.
# (CURRENT_FINDINGS_FILE is defined in ._common and re-exported above.)

# The feed is only as current as the run that wrote it. Past this, `maintain`
# itself has stopped and the frozen findings inside are not the news — the
# silence is.
FINDINGS_STALE_DAYS = 2

# An auto-update record older than this is stale news, not an alert — a
# stopped or dead `maintain` must not nag forever.
UPDATE_STATE_MAX_AGE_DAYS = 7

# A weekly task that has not succeeded in longer than this has missed a run.
SYNTHESIS_STALE_DAYS = 8

# The feed's `findings[].key` vocabulary is closed (see maintenance/notify.py:
# "blocked", "synthesis-watchdog", "trend:<metric>", "invariant:<metric>",  # noqa: ERA001
# "branch-escalate:<branch>", "ingest_quarantine*", ...). The dir is on the
# VirtioFS mount the Cowork VM can write, so a key failing this shape must
# never reach the rendered alert text — it is the one thing standing between
# a forged feed and attacker-authored text in the host SessionStart context.
_FINDING_KEY_RE = re.compile(r"[a-z0-9:_-]{1,64}")


# ---------------------------------------------------------------------------
# Host-home sources — unreachable from the VM leg
# ---------------------------------------------------------------------------

class AlertReport(dict):
    """Alert report dict carrying non-serialized delivery context.

    ``_brainiac_home`` and ``_now`` live as instance attributes so JSON
    serialization (``brain alerts --json``, MCP ``alerts``) never exposes host
    paths while ``one_line(report)`` can acknowledge delivered notices.
    """

    def __init__(
        self,
        *args: Any,
        brainiac_home: Path | None = None,
        now: datetime.datetime | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._brainiac_home = brainiac_home
        self._now = now


def _resolve_alert_now(today: datetime.date, now: float | None) -> datetime.datetime:
    if now is not None:
        return datetime.datetime.fromtimestamp(float(now), tz=datetime.timezone.utc)
    if today == datetime.date.today():
        return datetime.datetime.now(datetime.timezone.utc)
    return datetime.datetime(today.year, today.month, today.day, 12, 0, tzinfo=datetime.timezone.utc)


def _update_failure_is_retryable(state: dict[str, Any]) -> bool:
    """True when a failed update still has automatic retries remaining."""
    if state.get("escalated") is True:
        return False
    if "escalated" not in state and "attempts" not in state:
        return False
    try:
        attempts = int(state.get("attempts") or 0)
    except (TypeError, ValueError):
        return False
    return attempts < care.UPDATE_RETRY_ESCALATE_AFTER


def _update_failed_item(
    bhome: Path, state: dict[str, Any], latest: str, now_dt: datetime.datetime,
) -> dict[str, Any]:
    detail = care.safe_reason_label(state.get("detail") or "unknown")
    inc = care.reconcile_incident(
        bhome, surface="update-install", fault_class="failed",
        active=True, care_class=care.CLASS_EXHAUSTED, reason_code="repair_failed",
        now=now_dt, source_incident_id=f"version:{latest}",
    )
    if state.get("escalated"):
        raw_attempts = state.get("attempts")
        attempts = (
            raw_attempts
            if isinstance(raw_attempts, int) and not isinstance(raw_attempts, bool) and raw_attempts > 0
            else "several"
        )
        explanation = (
            f"Brainiac auto-update to {latest} FAILED {attempts} time(s) "
            f"and has stopped retrying (last: {detail})"
        )
    else:
        explanation = f"Brainiac auto-update to {latest} FAILED at {detail}"
    next_step = "Run 'brain update' by hand"
    confirm = "Confirm recovery with 'brain alerts'"
    return {
        "key": "update:failed",
        "text": care.format_actionable_notice(explanation, next_step, confirm),
        "scope": "",
        "care_class": care.CLASS_EXHAUSTED,
        "reason_code": "repair_failed",
        "incident_key": inc["incident_key"],
        "incident_id": inc["incident_id"],
        "is_new_episode": bool(inc.get("is_new_episode", True)),
        "already_notified": bool(inc.get("already_notified", False)),
        "explanation": explanation,
        "next_step": next_step,
        "confirm": confirm,
    }


def _update_available_item(
    bhome: Path, latest: str, now_dt: datetime.datetime,
) -> dict[str, Any]:
    inc = care.reconcile_incident(
        bhome, surface="update-install", fault_class="available",
        active=True, care_class=care.CLASS_CONSENT_REQUIRED, reason_code="update_available",
        now=now_dt, source_incident_id=f"version:{latest}",
    )
    explanation = f"Brainiac update {latest} is available"
    next_step = "Run 'brain update'"
    confirm = "Confirm recovery with 'brain alerts'"
    return {
        "key": "update:available",
        "text": care.format_actionable_notice(explanation, next_step, confirm),
        "scope": "",
        "care_class": care.CLASS_CONSENT_REQUIRED,
        "reason_code": "update_available",
        "incident_key": inc["incident_key"],
        "incident_id": inc["incident_id"],
        "is_new_episode": bool(inc.get("is_new_episode", True)),
        "already_notified": bool(inc.get("already_notified", False)),
        "explanation": explanation,
        "next_step": next_step,
        "confirm": confirm,
    }


def update_alerts(
    home: Path | None,
    today: datetime.date,
    *,
    brainiac_home: Path | None = None,
    now: float | None = None,
    clocks: Any | None = None,
) -> list[dict[str, Any]]:
    """The auto-update marker and lookup state (``$BRAINIAC_HOME`` or ``~/.brainiac``)."""
    out: list[dict[str, Any]] = []
    bhome = care.resolve_brainiac_home(home=home, brainiac_home=brainiac_home)
    now_dt = _resolve_alert_now(today, now)
    state = _read_json(bhome / "update-state.json")
    failed_active = False
    available_active = False
    if isinstance(state, dict):
        at = _date(state.get("at"))
        fresh = at is None or (today - at).days <= UPDATE_STATE_MAX_AGE_DAYS
        latest = care.safe_version_label(state.get("latest"))
        status = state.get("status")
        running = _running_version()
        if fresh and status == "failed" and not _update_failure_is_retryable(state):
            failed_active = True
            out.append(_update_failed_item(bhome, state, latest, now_dt))
        elif fresh and status == "available" and (running is None or latest != running):
            available_active = True
            out.append(_update_available_item(bhome, latest, now_dt))
    if not failed_active:
        care.reconcile_incident(
            bhome, surface="update-install", fault_class="failed",
            active=False, now=now_dt,
        )
    if not available_active:
        care.reconcile_incident(
            bhome, surface="update-install", fault_class="available",
            active=False, now=now_dt,
        )
    out.extend(care.update_lookup_alerts(home, brainiac_home=bhome, now=now, clocks=clocks))
    return out


def synthesis_alerts(home: Path, today: datetime.date) -> list[dict[str, str]]:
    """Weekly synthesis task health (``~/.brain/synthesis-state.json``)."""
    state = _read_json(home / ".brain" / "synthesis-state.json")
    if not isinstance(state, dict):
        return []
    out: list[dict[str, str]] = []
    for vault, entry in state.items():
        if not isinstance(entry, dict):
            continue
        name = os.path.basename(os.path.dirname(str(vault))) or str(vault)
        rc = entry.get("rc")
        last_ok = entry.get("last_success")
        if rc not in (0, None):
            out.append(_alert(
                "synthesis:failing",
                f"weekly synthesis FAILING (rc={rc}, last success {last_ok or 'never'})",
                name))
            continue
        day = _date(last_ok)
        if day is not None:
            age = (today - day).days
            if age > SYNTHESIS_STALE_DAYS:
                out.append(_alert(
                    "synthesis:stale",
                    f"weekly synthesis STALE (last success {last_ok}, {age}d ago)",
                    name))
    return out


def wiring_alerts() -> list[dict[str, str]]:
    """The ONE push channel for ``doctor``'s non-gating "Vault wiring" row
    (DOC-01): ``brain doctor`` reports it, but nothing was watching it
    between session starts before this. ``check_vault_wiring`` resolves the
    registry from ``$BRAINIAC_HOME`` itself and stays at the same file-reads
    budget (no ``maintain*``/``notify-sent`` file touched), so this needs no
    vault list handed in and covers every registered vault in one line."""
    from .. import doctor as _doctor
    from ..doctor.wiring import check_vault_wiring

    warn = sum(1 for row in check_vault_wiring() if row["status"] == _doctor.WARN)
    if not warn:
        return []
    return [_alert("vault-wiring", f"vault wiring: {warn} warn — run `brain doctor`")]


# ---------------------------------------------------------------------------
def keystore_alerts() -> list[dict[str, str]]:
    """One line when a job would fail closed on its key (ADR-0017): file reads only."""
    from .._support import keystore

    found = keystore.record_findings()
    if not found:
        return []
    names = ", ".join(sorted({f["finding"] for f in found}))
    return [_alert("keystore", f"key store: {len(found)} finding(s) ({names}) — "
                   "run `brain doctor`")]


# Per-vault sources — on the shared mount, so BOTH roles read them
# ---------------------------------------------------------------------------

def lever_alerts(today: datetime.date) -> list[dict[str, str]]:
    """One alert per kept switch whose review date has arrived (package data only).

    A malformed date is skipped here; tests/test_levers.py fails the suite instead.
    """
    from ..runtime.levers import LEVERS                                  # noqa: PLC0415
    out: list[dict[str, str]] = []
    for lv in LEVERS:
        due = _date(lv.review_date)
        if due is not None and due <= today:
            out.append(_alert(f"lever:{lv.name}",
                              f"lever review due: {lv.name} (since {lv.review_date}): {lv.reason}"))
    return out


def _extension_vault_alerts(
    vault: Path, today: datetime.date, name: str, *, role: str,
) -> list[dict[str, str]]:
    """Collect host-hook alerts, legacy COS heartbeat, or missing-COS notice."""
    from .. import host_hooks as _host_hooks  # noqa: PLC0415

    out: list[dict[str, str]] = []
    all_hooks = _host_hooks.load_host_hooks(role=role, vault=vault) if role != "vm" else ()
    hooks = _host_hooks.providers_with(all_hooks, "vault_alerts")
    if hooks:
        for provider in hooks:
            try:
                rows = _host_hooks.call_hook_method(
                    provider, "vault_alerts", vault, today, default=[],
                ) or []
                for row in rows:
                    row_key = row.get("key") or row.get("source") if isinstance(row, dict) else None
                    if row_key and row.get("text"):
                        out.append(_alert(str(row_key), str(row["text"]),
                                          str(row.get("scope") or row.get("vault") or name)))
            except Exception as exc:  # noqa: BLE001 — hook failure stays non-silent
                out.append(_alert(
                    f"hook:{getattr(provider, 'name', 'unknown')}",
                    f"host hook vault_alerts failed: {type(exc).__name__}: {exc}",
                    name,
                ))
    elif role != "vm" and ((vault / "cos-ops").is_dir() or _config.cos_ops_dir(vault).is_dir()):
        out.append(_alert("cos:code-missing", "this vault runs the COS nightly, but no "
                          "COS host hook provider is registered — install/enable brainiac-cos",
                          name))
    if role != "vm" and _host_hooks.providers_with(all_hooks, "private_state_warnings"):
        for warning in _config.collect_private_state_warnings(vault, hooks=all_hooks):
            out.append(_alert("hook:private-state", warning, name))
    return out


def vault_alerts(
    vault: Path, today: datetime.date, *, role: str = "host",
) -> list[dict[str, str]]:
    """Engine-feedback backlog, the exceptions banner, and whatever is
    degraded right now per ``degradation_alerts`` below."""
    name = vault.parent.name or str(vault)
    out: list[dict[str, str]] = []

    pending_bugs = glob.glob(str(vault / ".brain" / "engine-feedback" / "*.md"))
    if pending_bugs:
        out.append(_alert("engine-feedback",
                          f"{len(pending_bugs)} engine-feedback bug prompt(s) waiting",
                          name))

    out += exceptions_alerts(vault, today, name, role=role)
    out += degradation_alerts(vault, today, name, role=role)
    out += lever_alerts(today)
    out += _extension_vault_alerts(vault, today, name, role=role)
    if role != "vm":
        # Host-only: the capture inbox and the fix (`brain sync`/`brain write`)
        # are host-side; a VM zero here would be fabricated.
        out += stuck_draft_alerts(vault, name)
        # Host-only: the awake clock is the host's. A job removed on purpose
        # (macOS plist gone, Windows task gone, no job on Linux) stays quiet.
        out += scheduled_run_alerts(vault, name,
                                    job_installed=lambda: scheduled_job_installed(vault))
    return out


def exceptions_alerts(
    vault: Path, today: datetime.date, name: str, *, role: str,
    workspace: Path | None = None,
) -> list[dict[str, str]]:
    """The one exceptions banner both roles now share: ``N thing(s) need
    you — run `brain exceptions --open`, or read <page path>``. NEVER reads ``inbox.jsonl`` directly any more (GRILL
    ruling 2026-08-20: "inbox.jsonl stays host-only doctrine; attacker-writable
    file existence is not evidence") — both roles read the SAME signed
    machine summary ``exceptions_page.generate()`` writes at the end of every
    ``brain maintain`` run (``.brain/exceptions.json``), which is what makes
    the VM count and the host count the SAME NUMBER by construction. The VM
    additionally VERIFIES that summary (signature, pinned vault_id, schema,
    freshness, page hash — ``exceptions_verify.verify``) before trusting
    anything in it; an unverifiable summary is reported unreachable, never a
    fabricated zero (HARDENED:adv-2026-08-20 / codex-verify-r1). The host
    trusts its own local file (it wrote it) but still checks staleness — the
    same posture ``degradation_alerts`` takes on the sibling feed.

    ``workspace`` (MED-09, optional) is forwarded to ``exceptions_verify
    .verify`` for the relocation-aware pin lookup — a real Cowork VM's own
    ``$BRAIN_VAULT`` already resolves to the workspace runtime dir by
    construction, so this is unused by ``brain --role vm alerts`` itself
    today; it exists so host-side callers that know the vault/workspace
    registry split can verify a relocated vault directly."""
    from ..security import exceptions_verify as _exc_verify

    summary: Any
    if role == "vm":
        ok, summary, reason = _exc_verify.verify(vault, today, workspace)
        if not ok or summary is None:
            return [_alert("exceptions:unreachable",
                           f"exceptions summary unreachable — {reason}", name)]
    else:
        summary = _read_json(_config.brain_runtime_dir(vault) / _exc_verify.JSON_FILENAME)
        if not isinstance(summary, dict):
            # Same distinction `degradation_alerts` makes for its own feed: a
            # vault that ran `maintain` but predates this feature is
            # reportable; a vault that never ran `maintain` at all is
            # genuinely quiet.
            if _config.maintain_state_path(vault).exists():
                return [_alert("exceptions:no-summary",
                               "no exceptions summary yet — the engine "
                               "running this vault's `brain maintain` "
                               "predates it, so exceptions are UNREPORTED "
                               "until the next run", name)]
            return []
        # The mount copy is VM-writable on a co-located vault: verify it with
        # this host's own key before trusting any field in it.
        bad = _exc_verify.verify_host_summary(vault, summary, kind="exceptions")
        if bad is not None:
            return [_alert("exceptions:unreachable",
                           f"exceptions summary unreachable — {bad}", name)]
        at = _date(summary.get("generated_at"))
        if at is None or (today - at).days > FINDINGS_STALE_DAYS:
            return [_alert("exceptions:stale",
                           "exceptions summary is stale or unparseable — "
                           "nothing is watching this vault's exceptions", name)]

    count = summary.get("count")
    if not isinstance(count, int) or isinstance(count, bool):
        return [_alert("exceptions:unreachable",
                       "exceptions summary unreachable — its count is not "
                       "a number", name)]
    if not count:
        return []
    # Built here, never copied from the file: page_path is mount-writable text.
    page = f".brain/{_exc_verify.MOUNT_FILENAME}"
    # Name the COMMAND, not only the path. This line fires at session start in
    # Claude Code, Codex and Cowork, and a bare path is unopenable in two of
    # the three — `brain exceptions --open` works on the host and reports why
    # it cannot in a sandbox, where `--text` prints the page instead.
    return [_alert(
        "exceptions",
        f"{needs_you(f'{count} thing(s) need you', count, summary.get('decisions'))}"
        " — run `brain exceptions --open` "
        f"(or --text), or read {page}", name)]


def host_feed_untrusted_reason(vault: Path, feed: dict[str, Any]) -> str | None:
    """HOST role: why the mount copy of the current-findings feed cannot be
    trusted, or ``None``. VM-writable on a co-located vault, so trust only a
    feed this host signed AND whose signed full-UTC ``generated_at`` is not
    older than the one the host recorded privately when it wrote the feed
    (``exceptions_verify.verify_host_summary``)."""
    from ..security import exceptions_verify as _exc_verify

    return _exc_verify.verify_host_summary(vault, feed, kind="feed")


def _degradation_key_alerts(keys: set[str], name: str) -> list[dict[str, str]]:
    from ..remediation.faults import ALERT_STEPS as _FAULT_ALERT_STEPS

    out: list[dict[str, str]] = []
    fault_keys = sorted(k for k in keys if k in _FAULT_ALERT_STEPS)
    other_keys = sorted(k for k in keys if k not in _FAULT_ALERT_STEPS)
    for fk in fault_keys:
        out.append(_alert(fk, f"{fk}: {_FAULT_ALERT_STEPS[fk]}", name))
    if other_keys:
        out.append(_alert("degradation",
                          "degradation finding(s) now: " + ", ".join(other_keys), name))
    return out


def degradation_alerts(
    vault: Path, today: datetime.date, name: str, *, role: str = "host",
) -> list[dict[str, str]]:
    """What is degraded RIGHT NOW, from the feed the last maintain run wrote.

    Three outcomes, and none of them is a bare silence:

    * feed present and fresh — report the keys it holds;
    * feed present and stale — `maintain` has stopped, so say THAT instead of
      reciting findings frozen days ago;
    * feed absent on a vault that has run `maintain` at all — the engine
      writing that vault's runs predates this feed, so degradation is
      unreported until it next runs. A vault where nothing has ever run is
      genuinely quiet and stays quiet.
    """
    feed = _read_json(vault / ".brain" / "notify-sent" / CURRENT_FINDINGS_FILE)
    if not isinstance(feed, dict):
        if (vault / ".brain" / "maintain-state.json").exists():
            return [_alert("maintain:no-feed",
                           "no current-findings feed — the engine running this "
                           "vault's `brain maintain` predates it, so degradation "
                           "is UNREPORTED until the next run", name)]
        return []
    if role != "vm":
        bad = host_feed_untrusted_reason(vault, feed)
        if bad is not None:
            return [_alert("maintain:unparseable-feed",
                           f"current-findings feed unreachable — {bad}", name)]

    at = _date(feed.get("at"))
    if at is None:
        # Missing or malformed `at` — the host's own writer always sets it, so
        # a forged/broken feed fails CLOSED to stale rather than being read as
        # permanently current (a missing timestamp must not buy permanence).
        return [_alert("maintain:unparseable-feed",
                       "current-findings feed has a missing or malformed "
                       "timestamp — treating it as stale", name)]
    if (today - at).days > FINDINGS_STALE_DAYS:
        return [_alert("maintain:stale",
                       f"`brain maintain` last ran {at.isoformat()} "
                       f"({(today - at).days}d ago) — nothing is watching this "
                       "vault and its findings are that old", name)]

    from . import staging

    raw_keys = {str(item.get("key")) for item in feed.get("findings") or []
                if isinstance(item, dict) and item.get("key")}
    # The synthesis watchdog duplicates `synthesis_alerts` above; the blocked,
    # trend and invariant keys are news.
    raw_keys.discard("synthesis-watchdog")

    keys = set()
    unrecognised = 0
    for key in raw_keys:
        if _FINDING_KEY_RE.fullmatch(key):
            keys.add(key)
        else:
            unrecognised += 1

    # REG-01/REG-02: a key no remediation disposition covers is DRIFT, and it
    # says so on its own line. Folding it into the roll-up would hide the one
    # thing the registry exists to make loud — a finding shipped without anyone
    # deciding what happens to it. Resolution is pure data (no I/O), so this
    # stays at the import floor `brain alerts` promises.
    untriaged_keys = {k for k in keys if staging._untriaged(k)}
    keys -= untriaged_keys
    # REG-03 stamps the key `untriaged:<key>` in the FEED, so a consumer that
    # is not this module still sees that nothing declared it. Unwrapped for
    # display: the reader wants the finding's own name, not the wrapper.
    untriaged = sorted(staging._unwrap_untriaged(k) for k in untriaged_keys)

    out = _degradation_key_alerts(keys, name)
    if untriaged:
        out.append(_alert(staging._untriaged_key(),
                          f"{len(untriaged)} finding(s) have NO declared "
                          "remediation disposition — nothing decided whether "
                          "the engine fixes, asks, or logs these: "
                          + ", ".join(untriaged), name))
    if unrecognised:
        out.append(_alert("degradation:unrecognised-key",
                          f"{unrecognised} finding(s) in the current-findings "
                          "feed had a key outside the recognised alphabet and "
                          "were withheld", name))
    return out


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def collect(
    *,
    role: str = "host",
    vault: str | os.PathLike[str] | None = None,
    home: Path | None = None,
    today: datetime.date | None = None,
    brainiac_home: Path | None = None,
    now: float | None = None,
    clocks: Any | None = None,
) -> dict[str, Any]:
    """Every alert this role can see, plus what it could not look at.

    ``host`` sweeps the workspace registry; ``vm`` reads only its own vault and
    reports the host-home sources as unreachable."""
    from ..setup.provision_pending import waiting_alerts
    from . import staging

    bhome = care.resolve_brainiac_home(home=home, brainiac_home=brainiac_home)
    home = home or Path.home()
    today = today or datetime.date.today()
    now_dt = _resolve_alert_now(today, now)
    alerts: list[dict[str, Any]] = []
    unreachable: list[str] = []

    if role == "vm":
        unreachable = [
            "auto-update state (~/.brainiac/update-state.json) — host-only, "
            "run `brain alerts` on the host Mac",
            "weekly synthesis task health (~/.brain/synthesis-state.json) — "
            "host-only, run `brain alerts` on the host Mac", staging.RETRIEVAL_WATCH_UNREACHABLE,
            "COS sheet heartbeat (the host's private sheet records) — host-only, "
            "run `brain alerts` on the host Mac",
        ]
        vaults = [Path(vault)] if vault else []
        if not vaults:
            unreachable.append(
                "this vault — no --vault/$BRAIN_VAULT and no vault at ./vault, "
                "so nothing was inspected")
    else:
        alerts += update_alerts(home, today, brainiac_home=bhome, now=now, clocks=clocks)
        alerts += staging.staging_alerts(home)
        alerts += synthesis_alerts(home, today) + staging.retrieval_watch_alerts(home, today)
        alerts += wiring_alerts() + keystore_alerts()
        alerts += waiting_alerts(bhome / "workspaces.json")
        vaults = staging.host_vaults(home)
        if not vaults and vault:
            vaults = [Path(vault)]
        if not vaults:
            unreachable.append(
                "no vault inspected — the workspace registry "
                "(~/.brainiac/workspaces.json) lists no host vault and none was "
                "given; run `brain alerts --vault <path>`")

    for path in vaults:
        alerts += vault_alerts(path, today, role=role)

    raw_scopes = [str(item.get("scope") or "") for item in alerts]
    normalized: list[dict[str, Any]] = [
        {
            **item,
            "care_class": care.classify_alert(item),
            "scope": care.sanitize_notice_text(raw_scope),
            "text": care.sanitize_notice_text(item["text"]),
        }
        for item, raw_scope in zip(alerts, raw_scopes)
    ]
    if role == "host":
        inspected_scopes: set[str] | None = None if vault is None else {
            "",
            *(care.scope_tag_hash(p.parent.name or str(p)) for p in vaults),
            *(care.scope_tag_hash(str(p)) for p in vaults),
        }
        normalized = care.reconcile_generic_alert_incidents(
            bhome, normalized, raw_scopes=raw_scopes,
            inspected_scope_tags=inspected_scopes, now=now_dt,
        )
    actionable = [a for a in normalized if care.is_actionable_class(a["care_class"])]

    return AlertReport(
        {
            "role": role,
            "vaults": [str(p) for p in vaults],
            "alerts": normalized,
            "actionable_count": len(actionable),
            "unreachable": unreachable,
            "ok": not actionable,
        },
        brainiac_home=bhome if role == "host" else None,
        now=now_dt,
    )


# Re-exported so `alerts.render_human` / `alerts.one_line` keep working;
# they live in alerts_render.py only to keep this file under the ratchet.
from .render import (  # noqa: E402  the split is the only reason
    one_line as one_line,
    render_human as render_human,
)
