"""Bounded, opt-in MCP form elicitation and text fallback for version clarification (CLARIFY-01).

Resolves ambiguity between two already-visible versions of the same subject
without extending access, raising tiers, asking for secrets/sign-ins, or
performing any mutation.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager as _contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Literal, NamedTuple

from .. import classification as cls
from .. import config
from ._catalog import Principal

ELICITATION_OPT_IN_ENV_VAR = "BRAIN_MCP_ELICITATION_OPT_IN"
CLARIFICATION_TTL_ENV_VAR = "BRAIN_MCP_CLARIFY_TTL_SECONDS"
CLARIFICATION_TIMEOUT_ENV_VAR = "BRAIN_MCP_CLARIFY_TIMEOUT_SECONDS"
DEFAULT_CLARIFICATION_TTL_SECONDS = 300.0
DEFAULT_CLARIFICATION_TIMEOUT_SECONDS = 30.0
ELICITATION_FORM_PROTOCOLS: frozenset[str] = frozenset({"2025-11-25", "2026-07-28"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MAX_STORE_ENTRIES = 256
_CONTROL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")


class ElicitationCapabilities(NamedTuple):
    """Per-request form-mode elicitation capability and explicit opt-in state."""

    form_supported: bool
    url_supported: bool
    opted_in: bool
    protocol: str
    reason: str


@dataclass(frozen=True)
class BoundVersionOption:
    """One visible version option bound to a single-use clarification challenge."""

    choice: str
    note_id: str
    label: str
    date: str
    is_latest_version: bool
    classification: str
    fingerprint: str

    def public_dict(self) -> dict[str, Any]:
        return {
            "choice": self.choice,
            "id": self.note_id,
            "label": self.label,
            "date": self.date,
            "is_latest_version": self.is_latest_version,
        }


@dataclass
class ClarificationChallenge:
    """Single-use, principal/operation/vault/version/expiry-bound clarification state."""

    token_id: str
    token: str
    principal: Principal
    operation: str
    vault_id: str
    requested_id: str
    options: dict[str, BoundVersionOption]
    issued_at: float
    expires_at: float
    consumed: bool = False


def elicitation_opted_in(server: Any = None) -> bool:
    """Return True only when interactive form clarification is explicitly opted in."""
    if server is not None:
        explicit = getattr(server, "_brain_elicitation_opt_in", None)
        if explicit is not None:
            return bool(explicit)
    raw = os.environ.get(ELICITATION_OPT_IN_ENV_VAR, "").strip().lower()
    return raw in _TRUTHY


def set_elicitation_opt_in(server: Any, enabled: bool) -> None:
    """Explicitly enable or revoke interactive form elicitation on a broker."""
    server._brain_elicitation_opt_in = bool(enabled)


def clarification_ttl_seconds() -> float:
    """Resolve bounded TTL for issued clarification tokens."""
    raw = os.environ.get(CLARIFICATION_TTL_ENV_VAR, "").strip()
    if raw:
        try:
            return max(1.0, min(900.0, float(raw)))
        except ValueError:
            pass
    return DEFAULT_CLARIFICATION_TTL_SECONDS


def clarification_timeout_seconds() -> float:
    """Resolve bounded timeout for waiting on a client's form response."""
    raw = os.environ.get(CLARIFICATION_TIMEOUT_ENV_VAR, "").strip()
    if raw:
        try:
            return max(0.05, min(120.0, float(raw)))
        except ValueError:
            pass
    return DEFAULT_CLARIFICATION_TIMEOUT_SECONDS


def _extract_elicitation_flags(raw_capabilities: Any) -> tuple[bool, bool]:
    """Return ``(form_supported, url_supported)`` without using ``check_client_capability``."""
    if raw_capabilities is None:
        return False, False
    if isinstance(raw_capabilities, dict):
        elicit = raw_capabilities.get("elicitation")
    else:
        elicit = getattr(raw_capabilities, "elicitation", None)
    if elicit is None:
        return False, False
    if isinstance(elicit, dict):
        form_ok = "form" in elicit and elicit["form"] is not None
        url_ok = "url" in elicit and elicit["url"] is not None
        return form_ok, url_ok
    form_ok = getattr(elicit, "form", None) is not None
    url_ok = getattr(elicit, "url", None) is not None
    return form_ok, url_ok


class ClarifyArgError(ValueError):
    """Caller passed invalid clarification arguments."""


def _read_client_capabilities(server: Any, context: Any = None) -> Any:
    """Read client capabilities from server override or active MCP session."""
    if server is not None:
        explicit = getattr(server, "_brain_client_capabilities", None)
        if explicit is not None:
            return explicit
    if context is not None:
        try:
            caps = getattr(context, "client_capabilities", None)
            if caps is not None:
                return caps
        except Exception:  # noqa: BLE001 — no active request context outside session
            pass
    return None


def resolve_elicitation_capabilities(
    server: Any = None,
    raw_capabilities: Any = None,
    *,
    context: Any = None,
    protocol: str | None = None,
) -> ElicitationCapabilities:
    """Explicitly detect form-mode elicitation per negotiated protocol and opt-in."""
    proto = str(protocol or getattr(server, "_brain_protocol", "2025-11-25"))
    opted_in = elicitation_opted_in(server)
    caps_obj = (
        raw_capabilities
        if raw_capabilities is not None
        else _read_client_capabilities(server, context=context)
    )
    form_declared, url_declared = _extract_elicitation_flags(caps_obj)
    if proto not in ELICITATION_FORM_PROTOCOLS:
        return ElicitationCapabilities(
            form_supported=False,
            url_supported=url_declared,
            opted_in=opted_in,
            protocol=proto,
            reason="unsupported_protocol",
        )
    if not form_declared:
        reason = "url_only_capability" if url_declared else "absent_capability"
        return ElicitationCapabilities(
            form_supported=False,
            url_supported=url_declared,
            opted_in=opted_in,
            protocol=proto,
            reason=reason,
        )
    if not opted_in:
        return ElicitationCapabilities(
            form_supported=True,
            url_supported=url_declared,
            opted_in=False,
            protocol=proto,
            reason="opt_in_required",
        )
    return ElicitationCapabilities(
        form_supported=True,
        url_supported=url_declared,
        opted_in=True,
        protocol=proto,
        reason="ready",
    )


def _vault_binding_id(vault: Any) -> str:
    if not vault:
        return "no-vault"
    try:
        resolved = str(Path(str(vault)).resolve())
    except OSError:
        resolved = str(vault)
    return f"{config.vault_slug8(Path(resolved))}:{hashlib.sha256(resolved.encode('utf-8')).hexdigest()[:12]}"


def _is_latest_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no", "off"}
    return True if value is None else bool(value)


def note_version_fingerprint(note: dict[str, Any]) -> str:
    """Stable freshness and identity digest for one note version."""
    body_hash = hashlib.sha256(str(note.get("body") or "").encode("utf-8")).hexdigest()
    payload = [
        str(note.get("id") or ""),
        str(note.get("classification") or ""),
        str(note.get("updated") or ""),
        safe_version_label(note),
        safe_version_date(note),
        _is_latest_bool(note.get("is_latest_version", True)),
        body_hash,
    ]
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def safe_version_label(note: dict[str, Any]) -> str:
    """Build a bounded, single-line safe label for one visible version."""
    raw_title = str(note.get("title") or note.get("id") or "Untitled version")
    cleaned = _CONTROL_WS_RE.sub(" ", raw_title).strip()
    if len(cleaned) > 80:
        cleaned = cleaned[:77].rstrip() + "..."
    tag = "latest" if _is_latest_bool(note.get("is_latest_version", True)) else "earlier version"
    return f"{cleaned} ({tag})"


def safe_version_date(note: dict[str, Any]) -> str:
    """Extract a safe display date string for one visible version."""
    raw_fm = note.get("frontmatter")
    fm: dict[str, Any] = raw_fm if isinstance(raw_fm, dict) else {}
    for candidate in (
        note.get("updated"),
        fm.get("updated"),
        fm.get("effective_date"),
        fm.get("document_date"),
        note.get("created"),
        fm.get("created"),
    ):
        text = _CONTROL_WS_RE.sub(" ", str(candidate or "")).strip()
        if text:
            return text[:32]
    return "undated"


class ClarificationStore:
    """In-memory single-use store for HMAC-bound clarification challenges."""

    def __init__(self, *, key: bytes) -> None:
        self._key = key
        self._entries: dict[str, ClarificationChallenge] = {}

    def _sign(self, token_id: str) -> str:
        sig = hmac.new(self._key, token_id.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        return f"v1.{token_id}.{sig}"

    def _verify_token(self, token: str) -> str | None:
        if not isinstance(token, str):
            return None
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return None
        token_id, sig = parts[1], parts[2]
        if not token_id or not sig or not token_id.isascii() or not sig.isascii():
            return None
        expected = self._sign(token_id).split(".")[2]
        if not hmac.compare_digest(sig, expected):
            return None
        return token_id

    def _prune(self, now: float) -> None:
        if len(self._entries) < _MAX_STORE_ENTRIES:
            return
        expired = [k for k, v in self._entries.items() if now > v.expires_at]
        for k in expired:
            self._entries.pop(k, None)
        while len(self._entries) >= _MAX_STORE_ENTRIES:
            oldest = next(iter(self._entries))
            self._entries.pop(oldest, None)

    def issue(
        self,
        *,
        principal: Principal,
        operation: str,
        vault_id: str,
        requested_id: str,
        visible_notes: list[dict[str, Any]],
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> ClarificationChallenge:
        ts = time.time() if now is None else now
        self._prune(ts)
        ttl = clarification_ttl_seconds() if ttl_seconds is None else ttl_seconds
        token_id = secrets.token_hex(16)
        token = self._sign(token_id)
        options: dict[str, BoundVersionOption] = {}
        for idx, note in enumerate(visible_notes[:2], start=1):
            choice = str(idx)
            options[choice] = BoundVersionOption(
                choice=choice,
                note_id=str(note["id"]),
                label=safe_version_label(note),
                date=safe_version_date(note),
                is_latest_version=_is_latest_bool(note.get("is_latest_version", True)),
                classification=str(note.get("classification") or ""),
                fingerprint=note_version_fingerprint(note),
            )
        challenge = ClarificationChallenge(
            token_id=token_id,
            token=token,
            principal=principal,
            operation=operation,
            vault_id=vault_id,
            requested_id=requested_id,
            options=options,
            issued_at=ts,
            expires_at=ts + ttl,
        )
        self._entries[token_id] = challenge
        return challenge

    def mark_consumed(self, token_id: str) -> None:
        entry = self._entries.get(token_id)
        if entry is not None:
            entry.consumed = True

    def consume_and_verify(
        self,
        token: str,
        *,
        principal: Principal,
        operation: str,
        vault_id: str,
        selected_version: str | None,
        requested_id: str | None = None,
        now: float | None = None,
    ) -> tuple[BoundVersionOption | None, str | None]:
        token_id = self._verify_token(token)
        if token_id is None:
            return None, "invalid_token"
        challenge = self._entries.get(token_id)
        if challenge is None:
            return None, "invalid_token"
        if challenge.consumed:
            return None, "replayed"
        if challenge.principal != principal:
            return None, "caller_mismatch"
        if challenge.operation != operation:
            return None, "operation_mismatch"
        if challenge.vault_id != vault_id:
            return None, "vault_mismatch"
        ts = time.time() if now is None else now
        if ts > challenge.expires_at:
            challenge.consumed = True
            return None, "expired"
        matched = _match_option(challenge, selected_version, requested_id=requested_id)
        challenge.consumed = True
        if matched is None:
            return None, "invalid_selection"
        return matched, None


def _match_option(
    challenge: ClarificationChallenge,
    selected_version: str | None,
    *,
    requested_id: str | None = None,
) -> BoundVersionOption | None:
    if not isinstance(selected_version, str) or not selected_version.strip():
        return None
    pick = selected_version.strip()
    matched = challenge.options.get(pick)
    if matched is None:
        for opt in challenge.options.values():
            if opt.note_id == pick:
                matched = opt
                break
    if matched is None:
        return None
    if requested_id is not None and requested_id not in {matched.note_id, challenge.requested_id}:
        return None
    return matched


def _empty_egress(max_tier: str) -> dict[str, Any]:
    return cls.ClassificationFilter(max_tier=max_tier).redaction_report([])


def _build_question_text(options: list[BoundVersionOption]) -> str:
    lines = ["Two visible versions of this subject match. Which version do you mean?"]
    for opt in options:
        lines.append(f"{opt.choice}. {opt.label} — {opt.date} (id: {opt.note_id})")
    return "\n".join(lines)


def _build_choice_form_model(options: list[BoundVersionOption]) -> Any:
    from pydantic import ConfigDict, Field, create_model

    desc = "; ".join(f"{opt.choice}: {opt.label} ({opt.date})" for opt in options)
    return create_model(
        "VersionChoiceForm",
        __config__=ConfigDict(extra="forbid"),
        choice=(Literal["1", "2"], Field(description=desc)),
    )


def _has_elicit_backchannel(context: Any) -> bool:
    if context is None:
        return False
    try:
        req_ctx = context.request_context
    except Exception:  # noqa: BLE001 — no active request context outside live session
        return False
    session = getattr(req_ctx, "session", None)
    return session is not None and hasattr(session, "elicit_form")


def _expires_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fallback_payload(
    *,
    challenge: ClarificationChallenge,
    egress_report: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    opts = list(challenge.options.values())
    first = opts[0]
    return {
        "result": None,
        "egress": egress_report,
        "clarification": {
            "status": "needs_selection",
            "mode": "text_fallback",
            "reason": reason,
            "question": _build_question_text(opts),
            "options": [opt.public_dict() for opt in opts],
            "clarification_token": challenge.token,
            "expires_at": _expires_iso(challenge.expires_at),
            "next_action": (
                f"Reply with {challenge.operation}(id='{first.note_id}', "
                f"max_tier='{challenge.principal.max_tier}', "
                f"clarification_token='<token>', selected_version='1') "
                "or run an ordinary read with the chosen note id."
            ),
        },
    }


@_contextmanager
def _live_core(server: Any, core: Any, *, role: str) -> Any:
    """Yield a BrainCore bound to the current on-disk index (survives atomic rebuilds)."""
    vault = getattr(server, "_brain_vault", None)
    if vault and getattr(core, "index", None) is not None:
        from .. import egress
        from ..core import BrainCore

        fresh = BrainCore(vault=str(vault), role=role)
        try:
            yield fresh
        finally:
            try:
                fresh.index.close()
            except Exception:  # noqa: BLE001 — best-effort close of short-lived handle
                pass
            # The fresh core took over the marks; give them back, or they stop when it is freed.
            egress.register_drift_source(core)
        return
    yield core


def _reverify_and_read_option(
    *,
    server: Any,
    core: Any,
    name: str,
    principal: Principal,
    mediate_fn: Any,
    option: BoundVersionOption,
    mode: str,
) -> dict[str, Any]:
    """Phase 3: live identity, classification, and freshness recheck inside SEC-06 mediation."""
    from ._verbs import _filtered

    with mediate_fn(
        vault=server._brain_vault,
        role=principal.role,
        cmd=f"mcp:{name}",
        max_tier=principal.max_tier,
        expects_gate=True,
    ):
        with _live_core(server, core, role=principal.role) as active_core:
            live_note = active_core.get(option.note_id)
        surfaced, report = _filtered([live_note] if live_note else [], principal.max_tier)
    if not surfaced:
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "visibility_changed",
                "mode": mode,
                "message": "The selected version is no longer visible under your access tier.",
            },
        }
    note = surfaced[0]
    if (
        str(note.get("classification") or "") != option.classification
        or note_version_fingerprint(note) != option.fingerprint
    ):
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "stale_version",
                "mode": mode,
                "message": "The selected version changed after clarification was issued; re-run your read.",
            },
        }
    return {
        "result": note,
        "egress": report,
        "clarification": {
            "status": "resolved",
            "mode": mode,
            "selected_id": option.note_id,
            "selected_choice": option.choice,
        },
    }


def _validate_clarify_args(args: dict[str, Any]) -> tuple[str, bool, str | None, str | None]:
    note_id = args.get("id")
    if not isinstance(note_id, str) or not note_id.strip():
        raise ClarifyArgError("Clarification requires a non-empty note id.")
    clarify = args.get("clarify", False)
    if not isinstance(clarify, bool):
        raise ClarifyArgError("Parameter 'clarify' must be a boolean.")
    token = args.get("clarification_token")
    if token is not None and not isinstance(token, str):
        raise ClarifyArgError("Parameter 'clarification_token' must be a string.")
    selected = args.get("selected_version")
    if selected is not None and not isinstance(selected, str):
        raise ClarifyArgError("Parameter 'selected_version' must be a string.")
    return note_id.strip(), clarify, token, selected


async def _elicit_over_form(
    *,
    server: Any,
    core: Any,
    name: str,
    principal: Principal,
    mediate_fn: Any,
    context: Any,
    store: ClarificationStore,
    challenge: ClarificationChallenge,
    vault_id: str,
    visible_report: dict[str, Any],
) -> dict[str, Any]:
    from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation

    opts = list(challenge.options.values())
    question = _build_question_text(opts)
    form_model = _build_choice_form_model(opts)
    timeout_s = clarification_timeout_seconds()
    try:
        outcome = await asyncio.wait_for(context.elicit(question, form_model), timeout=timeout_s)
    except (TimeoutError, asyncio.TimeoutError):
        store.mark_consumed(challenge.token_id)
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "timed_out",
                "mode": "form",
                "message": "Clarification timed out; nothing changed.",
            },
        }
    except ValueError:
        store.mark_consumed(challenge.token_id)
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "invalid_response",
                "mode": "form",
                "message": "Clarification response did not match the bounded form; nothing changed.",
            },
        }
    except Exception as exc:  # noqa: BLE001 — back-channel absent or closed
        if exc.__class__.__name__ == "NoBackChannelError":
            return _fallback_payload(
                challenge=challenge, egress_report=visible_report, reason="no_backchannel",
            )
        store.mark_consumed(challenge.token_id)
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "invalid_response",
                "mode": "form",
                "message": "Clarification could not complete; nothing changed.",
            },
        }

    if isinstance(outcome, DeclinedElicitation):
        store.mark_consumed(challenge.token_id)
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "declined",
                "mode": "form",
                "message": "Clarification declined; nothing changed.",
            },
        }
    if isinstance(outcome, CancelledElicitation) or not isinstance(outcome, AcceptedElicitation):
        store.mark_consumed(challenge.token_id)
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "cancelled",
                "mode": "form",
                "message": "Clarification cancelled; nothing changed.",
            },
        }

    from .._support.mcp_profiles import is_access_revoked

    if is_access_revoked(server):
        store.mark_consumed(challenge.token_id)
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "rejected",
                "mode": "form",
                "reason": "revoked_access",
                "message": "MCP access was revoked; nothing changed.",
            },
        }
    chosen = getattr(outcome.data, "choice", None)
    option, reject_reason = store.consume_and_verify(
        challenge.token,
        principal=principal,
        operation=name,
        vault_id=vault_id,
        selected_version=str(chosen) if chosen is not None else None,
    )
    if option is None:
        return {
            "result": None,
            "egress": _empty_egress(principal.max_tier),
            "clarification": {
                "status": "rejected",
                "mode": "form",
                "reason": reject_reason or "invalid_selection",
                "message": "Clarification selection was rejected; nothing changed.",
            },
        }
    return _reverify_and_read_option(
        server=server, core=core, name=name, principal=principal,
        mediate_fn=mediate_fn, option=option, mode="form",
    )


async def run_clarified_read(
    *,
    server: Any,
    name: str,
    args: dict[str, Any],
    principal: Principal,
    mediate_fn: Any,
    context: Any,
    protocol: str,
) -> dict[str, Any]:
    """Execute opt-in version clarification with SEC-06 audit BEFORE any elicitation."""
    from ._verbs import _filtered, resolve_subject_versions

    note_id, clarify, token, selected_version = _validate_clarify_args(args)
    core = getattr(server, "_brain_core", None)
    if core is None:
        from ..core import BrainCore
        core = BrainCore(vault=server._brain_vault)
    store: ClarificationStore = server._brain_clarification_store
    vault_id = _vault_binding_id(server._brain_vault)

    if token is not None:
        option, reject_reason = store.consume_and_verify(
            token,
            principal=principal,
            operation=name,
            vault_id=vault_id,
            selected_version=selected_version,
            requested_id=note_id,
        )
        if option is None:
            with mediate_fn(
                vault=server._brain_vault,
                role=principal.role,
                cmd=f"mcp:{name}",
                max_tier=principal.max_tier,
                expects_gate=True,
            ):
                _filtered([], principal.max_tier)
            return {
                "result": None,
                "egress": _empty_egress(principal.max_tier),
                "clarification": {
                    "status": "rejected",
                    "mode": "text_followup",
                    "reason": reject_reason or "invalid_token",
                    "message": "Clarification token was rejected; nothing changed.",
                },
            }
        return _reverify_and_read_option(
            server=server, core=core, name=name, principal=principal,
            mediate_fn=mediate_fn, option=option, mode="text_followup",
        )

    # Phase 1: egress-gate candidates and flush SEC-06 read log FAIL-CLOSED
    # BEFORE any elicitation/create request is ever constructed or sent.
    with mediate_fn(
        vault=server._brain_vault,
        role=principal.role,
        cmd=f"mcp:{name}",
        max_tier=principal.max_tier,
        expects_gate=True,
    ):
        with _live_core(server, core, role=principal.role) as active_core:
            primary_visible, visible_pair, visible_report = resolve_subject_versions(
                note_id, core=active_core, max_tier=principal.max_tier,
            )

    if not clarify or len(visible_pair) < 2:
        return {"result": primary_visible, "egress": visible_report}

    challenge = store.issue(
        principal=principal,
        operation=name,
        vault_id=vault_id,
        requested_id=note_id,
        visible_notes=visible_pair,
    )
    caps = resolve_elicitation_capabilities(server, context=context, protocol=protocol)
    if not caps.form_supported or not caps.opted_in:
        return _fallback_payload(
            challenge=challenge, egress_report=visible_report, reason=caps.reason,
        )
    if not _has_elicit_backchannel(context):
        return _fallback_payload(
            challenge=challenge, egress_report=visible_report, reason="no_backchannel",
        )
    return await _elicit_over_form(
        server=server,
        core=core,
        name=name,
        principal=principal,
        mediate_fn=mediate_fn,
        context=context,
        store=store,
        challenge=challenge,
        vault_id=vault_id,
        visible_report=visible_report,
    )
