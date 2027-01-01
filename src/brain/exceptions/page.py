"""EXC-02 — the exceptions page: everything that needs the owner, one file.

One HTML page per vault, regenerated at the end of every ``brain maintain``
run, showing: open owner questions (options/default/expiry), dead/escalated
automation, untriaged keys, and what the branches have healed lately. A
desktop ping points at it whenever a NEW exception appears.

TWO ARTIFACTS, tier-split (grill ruling, 2026-08-20 — binding).  A cross-tier
exception question NAMES two notes and one of them may sit above whatever
tier this vault's Cowork VM is allowed to read, so ONE page cannot serve both
audiences:

* the MOUNT page (``<vault>/.brain/exceptions.html``) — VM-readable, so it
  never carries a note above the VM egress ceiling. A pair whose exposure
  tier is above the ceiling renders as a ``withheld (tier)`` row, never the
  note names; every OTHER owner-class finding is reduced to a generic,
  key-derived sentence (never the raw ``question``/``context`` text a
  detector wrote, since that text is free-form and may itself quote a path).
  Every question id shown here is an OPAQUE random token — never the real
  key, never a note slug — with a host-only reverse map alongside it
  (HARDENED:adv-2026-08-20, "OPAQUE IDS").
* the FULL page (``config.index_dir()/exceptions-full.html``) — host-only,
  real ids, real text, real options. The desktop ping opens THIS one. It
  applies the OPERATOR's own configured cap too (LOW-02):
  ``classification.DEFAULT_MAX_TIER`` (``$BRAIN_DEFAULT_MAX_TIER``, the same
  var every other host read already honours) gates it exactly like the mount
  page's ceiling gates that page — a note above the cap renders as a
  ``withheld (tier)`` row here as well. Unset, that var is MNPI (the
  unfiltered default), so a deployment that never narrows it sees no change.

A third artifact, ``<vault>/.brain/exceptions.json``, is a SIGNED machine
summary (HARDENED:adv-2026-08-20, "SIGNED SUMMARY") a later session
(``brain --role vm alerts``, EXC-03) verifies before trusting: an invalid,
stale, unverifiable or future-schema summary must report `unreachable`,
never zero. Signing here only produces the artifact; VERIFYING it against a
runtime-pinned public key is that later session's job (HARDENED:codex-verify-r1)
— this module has no reader of its own to keep consistent with.

Dead-automation / untriaged findings are read from the SAME
``notify-sent/current.json`` feed ``brain alerts`` already renders on the
mount today (see ``alerts.degradation_alerts``) — this page adds no new
exposure there, it only re-groups an already mount-visible feed.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from .._support.needs_you import needs_you
from ..atomic_temp import write_text_atomic
from .. import alerts as _alerts
from ..alerts import staging as _alerts_staging
from .. import classification as _classification
from .. import config as _config
from .. import inbox as _inbox
from .. import maintenance as _maintenance
from ..maintenance import notify as _notify
from .. import remediation as _rem
from ..security.exceptions_verify import (
    JSON_FILENAME as JSON_FILENAME,
    MOUNT_FILENAME as MOUNT_FILENAME,
)
from ..remediation import exceptions as _rex
from ..remediation import state as _rs
from ..runtime.pathkey import real_key
from ..setup.provision_pending import pending_requests
from .render import render_page  # re-exported: the page's one
# renderer, split out on 2026-08-22 when this file hit the 500-line bound.

_log = logging.getLogger(__name__)

SCHEMA = "brain-exceptions/v1"
FULL_FILENAME = "exceptions-full.html"
TOKEN_MAP_FILENAME = "mount-tokens.json"
PING_STATE_FILENAME = "ping-state.json"

# ---------------------------------------------------------------------------
# Data collection — reads existing state, writes nothing.
# ---------------------------------------------------------------------------
def _current_findings(vault: Path, today: datetime.date) -> dict[str, Any]:
    """Split the SAME mount-visible feed ``brain alerts`` reads into the
    groups this page renders. ``stale``/``missing`` mirror
    ``alerts.degradation_alerts``'s own fail-closed reading of a forged or
    aged feed — this page must not read an untrustworthy feed as "all clear"
    either."""
    out: dict[str, Any] = {
        "needs_step": [], "dead_automation": [], "untriaged": [], "other": [],
        "stale": None, "missing": False, "unverified": None,
    }
    feed = _alerts._read_json(vault / ".brain" / "notify-sent"
                              / _alerts.CURRENT_FINDINGS_FILE)
    if not isinstance(feed, dict):
        # Same distinction `alerts.degradation_alerts` makes: a vault that
        # has never run `maintain` at all is genuinely quiet, not degraded —
        # only a vault WITH a maintain-state.json but no feed predates the
        # feed (an engine upgrade mid-history) and that IS reportable.
        out["missing"] = _config.maintain_state_path(vault).exists()
        return out
    # Host-side page and signed summary: never use findings from a feed this
    # host did not sign (or a replayed old one) — say so instead.
    bad = _alerts.host_feed_untrusted_reason(vault, feed)
    if bad is not None:
        out["unverified"] = bad
        return out
    at = _alerts._date(feed.get("at"))
    if at is None or (today - at).days > _alerts.FINDINGS_STALE_DAYS:
        out["stale"] = at.isoformat() if at else feed.get("at")
        return out
    for item in feed.get("findings") or []:
        if not isinstance(item, dict):
            continue
        key, text = str(item.get("key") or ""), str(item.get("text") or "")
        if not key or key == "synthesis-watchdog":
            continue
        if not _alerts._FINDING_KEY_RE.fullmatch(key):
            continue  # a forged/malformed key is dropped, never rendered
        if _alerts_staging._untriaged(key):
            out["untriaged"].append((_alerts_staging._unwrap_untriaged(key), text))
        elif key.startswith("fault:"):
            out["needs_step"].append((key, text))
        elif _rem.is_unsuppressible(key):
            out["dead_automation"].append((key, text))
        else:
            out["other"].append((key, text))
    return out


def _healed_summary(vault: Path) -> dict[str, Any]:
    """Today's per-branch snapshot (``maintain-state.json``'s
    ``_remediation`` row) plus a 7-day AGGREGATE healed total from
    ``health-history.jsonl`` — the history only carries the branches' SUMMED
    total per run (``maintenance_health_trend._remediation_fields``), never a
    per-branch breakdown, so the two are reported side by side rather than
    merged into one number that would misrepresent either."""
    per_branch: dict[str, dict[str, Any]] = {}
    from ..maintenance import state_store as maintain_state_store  # host-private copy; the mount one is VM-writable

    state = maintain_state_store.load(vault)
    branches_now = (state.get("_remediation") or {}).get("branches") or {}
    for name in sorted(_rem.BRANCH_CADENCE_DAYS):
        row = _v if isinstance(_v := branches_now.get(name), dict) else {}
        per_branch[name] = {
            "healed": int((row or {}).get("healed", 0) or 0),
            "skipped": int((row or {}).get("skipped", 0) or 0),
            "remaining": int((row or {}).get("remaining", 0) or 0),
            "mode": str((row or {}).get("mode") or "n/a"),
        }
    total_7d = 0
    try:
        for rec in _maintenance.read_health_history(vault, window_days=7):
            value = rec.get("remediation_healed")
            if isinstance(value, int):
                total_7d += value
    except Exception:  # noqa: BLE001 — a trend is a bonus, never a blocker
        total_7d = 0
    return {"branches": per_branch, "healed_last_7_days_total": total_7d}


def _cost_trend(vault: Path) -> dict[str, Any] | None:
    """Remediation-cost records do not exist yet (a later session adds
    them); this degrades to "not yet available" rather than fabricate a
    number, and the section stays so the page's shape does not change again
    when that session lands.
    # ponytail: placeholder until remediation cost tracking ships.
    """
    return None


def collect_exceptions_data(core: Any, today: datetime.date | None = None) -> dict[str, Any]:
    """Everything the page renders, gathered from state this vault already
    maintains. Best-effort by design — a missing/unreadable source degrades
    to an empty section, never an exception that aborts the run."""
    vault = Path(core.vault)
    d = today or datetime.date.today()
    open_qs = _inbox.open_questions(core._read_inbox())
    pending_by_key = {str(m.get("question_key")): m for m in _rex.read_pending(vault)}
    questions = []
    for q in open_qs:
        key = str(q.get("key") or "")
        questions.append({
            "key": key,
            "question": str(q.get("question") or ""),
            "context": str(q.get("context") or ""),
            "options": list(q.get("options") or []),
            "default": q.get("default"),
            "source": str(q.get("source") or ""),
            "classification": q.get("classification"),
            "batch": pending_by_key.get(key),
        })
    findings = _current_findings(vault, d)
    # Read live, not from the feed: gone as soon as the vault is registered.
    findings["needs_step"] += [
        (p["key"], f"{p['text']} Command: {p['command']}" if p["command"] else p["text"])
        for p in pending_requests() if p["page_vault"] == real_key(vault)]
    return {
        "today": d,
        # The workspace folder name, exactly as `alerts.py` derives it — one
        # user has many vaults, and the page must say WHICH one it is about or
        # two open tabs are indistinguishable.
        "vault_name": vault.parent.name or str(vault),
        "questions": questions,
        "findings": findings,
        "healed": _healed_summary(vault),
        "cost_trend": _cost_trend(vault),
    }


def exception_keys(data: dict[str, Any]) -> list[str]:
    """The STABLE, real identity of every item on the page — never display
    text, never a count/cost/timestamp (grill ruling: "marker inputs must
    never embed counts, costs or timestamps"). This is what the ping hashes
    and what ``exceptions.json`` reports as ``keys``; it is computed BEFORE
    any opaque-token substitution, which is a display-only, per-render
    concern that must never affect whether an unchanged set re-pings."""
    keys = {str(q["key"]) for q in data["questions"]}
    findings = data["findings"]
    keys |= {k for k, _t in findings.get("needs_step") or []}
    keys |= {k for k, _t in findings.get("dead_automation") or []}
    keys |= {k for k, _t in findings.get("untriaged") or []}
    keys |= {k for k, _t in findings.get("other") or []}
    # A feed that is MISSING or STALE is itself an exception. Without this the
    # page's own `_feed_warning` reads UNKNOWN while `count`, `brain alerts`,
    # `brain exceptions` and the desktop ping all take the empty findings
    # lists for "nothing needs you" — an all-clear from an input that never
    # reached the check. The key is STATIC text, never the stale date, so a
    # feed that stays broken re-pings once instead of every night.
    if findings.get("unverified"):
        keys.add("exceptions-feed-unverified")
    elif findings.get("missing"):
        keys.add("exceptions-feed-missing")
    elif findings.get("stale"):
        keys.add("exceptions-feed-stale")
    return sorted(keys)


def decision_count(data: dict[str, Any]) -> int | None:
    """How many of :func:`exception_keys` the owner must decide or do; the rest are
    notices. ``None`` when the findings feed is broken: then nobody knows."""
    findings = data["findings"]
    if any(findings.get(k) for k in ("unverified", "missing", "stale")):
        return None
    return len({str(q["key"]) for q in data["questions"]}
               | {k for k, _t in findings.get("needs_step") or []})


# ---------------------------------------------------------------------------
# The signed machine summary (HARDENED:adv-2026-08-20, "SIGNED SUMMARY").
# Producing it is this session's job; VERIFYING it against a runtime-pinned
# public key is EXC-03's (a later session) — see the module docstring.
# ---------------------------------------------------------------------------
def build_json_summary(
    vault: Path, *, html_bytes: bytes, count: int, keys: list[str],
    page_path: str, generated_at: datetime.date | datetime.datetime, ceiling: str,
    decisions: int | None = None,
) -> dict[str, Any]:
    """The signed ``exceptions.json`` payload. A signing failure (no key
    resolvable, e.g. a headless/CI run with no key file) degrades to
    an UNSIGNED payload with ``sign_error`` set — never a crash, and never a
    forged signature. An unsigned summary is exactly what the future
    VM-side verifier must refuse and report `unreachable`, same as an
    invalid one."""
    from .. import audit as _audit
    from ..security import exceptions_verify as _verify
    from .. import snapshot as _snapshot
    from .._version import __version__ as _engine_version

    vault_id = _config.vault_id(vault, create=True) or ""
    gen_info = _snapshot.snapshot_status(_config.snapshot_dir(vault))
    generation = int(gen_info.get("generation") or 0)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA,
        "vault_id": vault_id,
        # Path-derived, so the HOST leg binds identity without the mount's
        # rewritable vault-id file (`exceptions_verify.verify_host_summary`).
        "vault_path_sha256": _verify.vault_path_sha256(vault),
        "generated_at": generated_at.isoformat(),
        "generation": generation,
        "egress_ceiling": ceiling,
        "html_hash": hashlib.sha256(html_bytes).hexdigest(),
        "min_engine": str(_engine_version or ""),
        "count": count,
        "keys": list(keys),
        "page_path": page_path,
        **({} if decisions is None else {"decisions": decisions}),
    }
    try:
        key, _source = _audit.resolve_signing_key()
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        payload["signature"] = base64.b64encode(key.sign(canonical)).decode("ascii")
    except Exception as exc:  # noqa: BLE001 — unsigned, never unsafe
        payload["signature"] = ""
        payload["sign_error"] = f"{type(exc).__name__}: {exc}"
    return payload


# ---------------------------------------------------------------------------
# The ping — dedup on the STABLE key set, never on display text.
# ---------------------------------------------------------------------------
def _ping_state_path(vault: Path) -> Path:
    return _rex.exceptions_dir(vault) / PING_STATE_FILENAME


def _keys_hash(keys: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode("utf-8")).hexdigest()


def maybe_ping(vault: Path, keys: list[str], full_path: Path,
               decisions: int | None = None) -> str | None:
    """Fire the desktop ping iff the exception KEY SET changed AND is
    non-empty — an unchanged set never re-pings, and a set that went back to
    empty pings nothing (the empty page is the news there, not a
    notification). Returns the ``fire_notification`` result, or ``None`` when
    nothing was sent."""
    state_path = _ping_state_path(vault)
    try:
        prev = json.loads(state_path.read_text(encoding="utf-8"))
        prev_hash = str(prev.get("hash") or "") if isinstance(prev, dict) else ""
    except (OSError, ValueError):
        prev_hash = ""
    current_hash = _keys_hash(keys)
    fresh = bool(keys) and current_hash != prev_hash
    out = _notify.fire_notification(
        f"{needs_you(f'{len(keys)} thing(s) need you', len(keys), decisions)}"
        f" — open {full_path}") if fresh else None
    if not str(out or "").startswith("skipped"):  # a SKIP defers, never spends
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(state_path, json.dumps({"hash": current_hash}))
        except OSError:
            pass  # best-effort; a lost marker just risks one extra ping later
    return out


# ---------------------------------------------------------------------------
# Orchestration — the one call `folds/reporting.py` makes at the end of a
# maintain run, right beside `health_report()`.
# ---------------------------------------------------------------------------
def generate(core: Any, today: datetime.date | None = None) -> dict[str, Any]:
    """Regenerate both pages + the signed summary, then ping on change.
    Best-effort end to end: the caller wraps this the same way it wraps
    ``health_report`` — a rendering bug must never fail the maintain run."""
    vault = Path(core.vault)
    d = today or datetime.date.today()
    data = collect_exceptions_data(core, d)
    keys = exception_keys(data)
    decisions = decision_count(data)
    # VULN-3386: report the ceiling the VM leg actually ENFORCES (the signed
    # one), not the env-derived value — the page would otherwise claim a cap
    # the clamp no longer honors.
    from ..security import vm_ceiling as _vm_ceiling

    ceiling, _why = _vm_ceiling.resolved_ceiling(vault)

    mount_html, tokens = render_page(data, full=False, ceiling=ceiling)
    # LOW-02: the full page used to ignore any cap at all. It still shows
    # everything by default (DEFAULT_MAX_TIER is MNPI, the un-narrowed
    # default), but an operator who narrows $BRAIN_DEFAULT_MAX_TIER — the
    # same var every other host read already honours — now gets the same
    # withheld-row treatment here instead of an unfiltered page.
    full_html, _empty_map = render_page(
        data, full=True, ceiling=_classification.DEFAULT_MAX_TIER)

    runtime_dir = _config.brain_runtime_dir(vault)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    mount_path = runtime_dir / MOUNT_FILENAME
    _atomic_write(mount_path, mount_html)

    # The host-only reverse map for the OPAQUE mount tokens (HARDENED:
    # adv-2026-08-20, "OPAQUE IDS") — thrown away and rewritten whole every
    # run, same as the tokens themselves: nothing outside THIS render needs
    # one to stay stable, so there is nothing to merge or accumulate.
    try:
        token_map_path = _rex.exceptions_dir(vault) / TOKEN_MAP_FILENAME
        _rs.private_dir(vault, _rex.DIRNAME)
        _atomic_write(token_map_path, json.dumps(tokens, indent=1, sort_keys=True))
    except OSError:
        pass  # best-effort; losing the map costs traceability, never safety

    full_dir = _config.proven_off_mount(
        _config.index_dir(vault), vault, what="exceptions full page")
    full_dir.mkdir(parents=True, exist_ok=True)
    full_path = full_dir / FULL_FILENAME
    _atomic_write(full_path, full_html)

    html_bytes = mount_html.encode("utf-8")
    try:
        page_path = str(mount_path.relative_to(vault))
    except ValueError:
        page_path = mount_path.name
    # A full signed UTC stamp (a bare date on older hosts): the host refuses an
    # older signed copy, the VM keeps its day window on the date part.
    generated_at = datetime.datetime.now(datetime.timezone.utc)
    summary = build_json_summary(
        vault, html_bytes=html_bytes, count=len(keys), keys=keys,
        page_path=page_path, generated_at=generated_at, ceiling=ceiling,
        decisions=decisions)
    json_path = runtime_dir / JSON_FILENAME
    _atomic_write(json_path, json.dumps(summary, indent=1, sort_keys=True))
    if summary["signature"]:
        # After the write: a crash in between leaves the file NEWER than the record.
        try:
            from ..maintenance import state_store as maintain_state_store

            maintain_state_store.record_signed_at(vault, "exceptions", generated_at.isoformat())
        except (OSError, _config.HostPathUnsafe):
            _log.warning("exceptions freshness record unwritable; only the last-run "
                         "date floor guards exceptions.json against replay")

    ping = maybe_ping(vault, keys, full_path, decisions)
    return {
        "mount_path": str(mount_path), "full_path": str(full_path),
        "json_path": str(json_path), "count": len(keys), "ping": ping,
    }


def _atomic_write(path: Path, text: str) -> None:
    write_text_atomic(path, text)
