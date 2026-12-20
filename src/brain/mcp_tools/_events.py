"""Opt-in negotiated MCP review-queue change notifications (EVENTS-01).

Exposes one host-authorized URI (``brain://brainiac/review-queue/v1``) over
MCP ``resources/subscribe``, ``resources/unsubscribe``, and
``notifications/resources/updated`` for eligible, opted-in interactive clients.
Hidden-only changes above a caller's tier never alter visible count, sequence,
cursor, replay window, or notification traffic. Notifications carry only opaque
identifiers and permitted counts, grant no authority, and require live access
and audit checks on subscribe and follow-up reads.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import datetime
import hashlib
import hmac
import inspect
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any, Callable

from .. import classification as cls
from .. import egress
from ..exceptions.projection import ReviewQueueProjection, project_visible_queue
from ._catalog import PROFILE_GUIDE_ONLY, Principal, resolve_principal
from ._mediation import ReadRecordError, mediate
from ._verbs import _clamp_max_tier
from ._view_verbs import _ACTIVE_REQUEST_CAPS

REVIEW_QUEUE_URI = "brain://brainiac/review-queue/v1"
REVIEW_QUEUE_MIME_TYPE = "application/json"
EVENTS_OPT_IN_ENV_VAR = "BRAIN_MCP_EVENTS_OPT_IN"
EVENTS_REPLAY_WINDOW_ENV_VAR = "BRAIN_MCP_EVENTS_REPLAY_WINDOW"
EVENTS_COALESCE_MS_ENV_VAR = "BRAIN_MCP_EVENTS_COALESCE_MS"
EVENTS_POLL_MS_ENV_VAR = "BRAIN_MCP_EVENTS_POLL_MS"
EVENTS_UNATTENDED_ENV_VARS: tuple[str, ...] = (
    "BRAIN_UNATTENDED", "BRAIN_HEADLESS", "BRAIN_SYNTHESIS_HEADLESS",
)
ALLOWED_CONNECTION_TYPES: frozenset[str] = frozenset({"stdio", "local_interactive"})
DEFAULT_REPLAY_WINDOW = 32
DEFAULT_COALESCE_MS = 50
DEFAULT_POLL_MS = 250
MAX_SUBSCRIBERS_PER_SERVER = 16
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def is_review_queue_uri(uri: Any) -> bool:
    """Return True only for the single fixed host-authorized review-queue URI."""
    return str(uri) == REVIEW_QUEUE_URI


def events_opted_in(server: Any = None) -> bool:
    """Return True only when review-queue events are explicitly opted in."""
    if server is not None:
        explicit = getattr(server, "_brain_events_opt_in", None)
        if explicit is not None:
            return bool(explicit)
    return os.environ.get(EVENTS_OPT_IN_ENV_VAR, "").strip().lower() in _TRUTHY


def set_events_opt_in(server: Any, enabled: bool) -> None:
    """Explicitly enable or disable review-queue subscriptions on a broker."""
    server._brain_events_opt_in = bool(enabled)
    if not enabled and getattr(server, "_brain_event_hub", None) is not None:
        server._brain_event_hub.revoke_all()


def set_connection_type(server: Any, connection_type: str) -> None:
    """Set the broker's connection transport type (default ``stdio``)."""
    server._brain_connection_type = str(connection_type or "").strip().lower()


def set_unattended(server: Any, unattended: bool) -> None:
    """Mark a broker session as unattended (disables subscriptions)."""
    server._brain_unattended = bool(unattended)
    if unattended and getattr(server, "_brain_event_hub", None) is not None:
        server._brain_event_hub.revoke_all()


def _is_unattended(server: Any = None) -> bool:
    if server is not None and bool(getattr(server, "_brain_unattended", False)):
        return True
    return any(os.environ.get(v, "").strip().lower() in _TRUTHY for v in EVENTS_UNATTENDED_ENV_VARS)


def _replay_window_size() -> int:
    raw = os.environ.get(EVENTS_REPLAY_WINDOW_ENV_VAR, "").strip()
    try:
        return max(1, min(128, int(raw))) if raw else DEFAULT_REPLAY_WINDOW
    except ValueError:
        return DEFAULT_REPLAY_WINDOW


def _coalesce_seconds(server: Any = None) -> float:
    if server is not None and getattr(server, "_brain_events_coalesce_ms", None) is not None:
        return max(0.0, min(5.0, float(server._brain_events_coalesce_ms) / 1000.0))
    raw = os.environ.get(EVENTS_COALESCE_MS_ENV_VAR, "").strip()
    try:
        return max(0.0, min(5.0, float(raw) / 1000.0)) if raw else DEFAULT_COALESCE_MS / 1000.0
    except ValueError:
        return DEFAULT_COALESCE_MS / 1000.0


def _poll_interval_seconds(server: Any = None) -> float:
    if server is not None and getattr(server, "_brain_events_poll_ms", None) is not None:
        return max(0.01, min(10.0, float(server._brain_events_poll_ms) / 1000.0))
    raw = os.environ.get(EVENTS_POLL_MS_ENV_VAR, "").strip()
    try:
        return max(0.025, min(10.0, float(raw) / 1000.0)) if raw else DEFAULT_POLL_MS / 1000.0
    except ValueError:
        return DEFAULT_POLL_MS / 1000.0


def extract_request_meta(holder: Any) -> dict[str, Any]:
    """Extract a request/context ``meta`` dictionary without raising."""
    if holder is None:
        return {}
    candidates = (
        getattr(holder, "input_params", None),
        getattr(holder, "_input_params", None),
        holder,
    )
    for obj in candidates:
        if obj is None:
            continue
        meta = getattr(obj, "meta", None)
        raw = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else meta
        if isinstance(raw, dict):
            return raw
    return {}


def resolve_subscriber_id(ctx: Any, meta: dict[str, Any]) -> str:
    """Resolve a stable subscriber identifier from request meta or MCP session."""
    if meta.get("subscriber_id"):
        return str(meta["subscriber_id"])[:64]
    if ctx is not None:
        req_ctx = getattr(ctx, "_request_context", None) or getattr(ctx, "request_context", None)
        sess = getattr(req_ctx, "session", None) or getattr(ctx, "session", None)
        if sess is not None:
            return f"sess-{id(sess)}"
    return "default"


def _extract_client_capabilities(server: Any, *, context: Any = None, params: Any = None) -> Any:
    if server is not None and getattr(server, "_brain_client_capabilities", None) is not None:
        return server._brain_client_capabilities
    for holder in (params, context):
        meta = getattr(holder, "meta", None)
        raw = meta.model_dump(by_alias=True) if hasattr(meta, "model_dump") else meta
        if isinstance(raw, dict) and raw.get("io.modelcontextprotocol/clientCapabilities") is not None:
            return raw["io.modelcontextprotocol/clientCapabilities"]
    if context is not None:
        for obj in (context, getattr(context, "session", None)):
            caps = getattr(obj, "client_capabilities", None)
            if caps is not None:
                return caps
    return _ACTIVE_REQUEST_CAPS.get()


def client_supports_resource_subscriptions(
    server: Any, *, context: Any = None, params: Any = None,
) -> bool:
    """Return True only when the client declares MCP resource subscription support."""
    caps = _extract_client_capabilities(server, context=context, params=params)
    if caps is None:
        return False
    if isinstance(caps, dict):
        res = caps.get("resources")
        return isinstance(res, dict) and res.get("subscribe") is True
    res = getattr(caps, "resources", None)
    if res is not None and getattr(res, "subscribe", None) is True:
        return True
    extra = getattr(caps, "model_extra", None)
    return isinstance(extra, dict) and isinstance(extra.get("resources"), dict) and extra["resources"].get("subscribe") is True


def events_eligible(server: Any, *, context: Any = None, params: Any = None) -> tuple[bool, str]:
    """Check all eligibility gates for review-queue subscriptions (fail-closed)."""
    from .._support.mcp_profiles import effective_profile, is_access_revoked

    if is_access_revoked(server):
        return False, "revoked_access"
    if getattr(server, "_brain_role", "host") != "host":
        return False, "host_role_required"
    if effective_profile(getattr(server, "_brain_profile", "interactive")) == PROFILE_GUIDE_ONLY:
        return False, "profile_disallowed"
    if _is_unattended(server):
        return False, "unattended_disabled"
    conn = str(getattr(server, "_brain_connection_type", "stdio") or "").strip().lower()
    if conn not in ALLOWED_CONNECTION_TYPES:
        return False, "connection_type_unsupported"
    if not events_opted_in(server):
        return False, "opt_in_required"
    if not client_supports_resource_subscriptions(server, context=context, params=params):
        return False, "client_unsupported"
    return True, "ok"


def _vault_id(vault: Any) -> str:
    return hashlib.sha256(str(Path(vault).resolve()).encode("utf-8")).hexdigest()[:16] if vault else "no-vault"


def _cursor_mac(
    *, key: bytes, epoch: str, vault_id: str, principal: Principal,
    subscriber_id: str, seq: int, event_id: str,
) -> str:
    msg = json.dumps(
        {"v": 1, "e": epoch, "vid": vault_id, "p": list(principal),
         "sub": subscriber_id, "s": int(seq), "eid": event_id},
        separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def _encode_event_cursor(
    *, key: bytes, epoch: str, vault_id: str, principal: Principal,
    subscriber_id: str, seq: int, event_id: str,
) -> str:
    sig = _cursor_mac(
        key=key, epoch=epoch, vault_id=vault_id, principal=principal,
        subscriber_id=subscriber_id, seq=int(seq), event_id=event_id,
    )
    return f"rqc1.{int(seq)}.{event_id}.{sig}"


def _decode_event_cursor(
    cursor: str, *, key: bytes, expected_epoch: str, expected_vault_id: str,
    expected_principal: Principal, expected_subscriber_id: str,
) -> dict[str, Any] | None:
    if not isinstance(cursor, str):
        return None
    parts = cursor.split(".")
    if len(parts) != 4 or parts[0] != "rqc1":
        return None
    _, seq_str, event_id, sig = parts
    if not event_id or not seq_str.isascii() or not seq_str.isdigit() or not sig.isascii():
        return None
    seq = int(seq_str)
    expected_sig = _cursor_mac(
        key=key, epoch=expected_epoch, vault_id=expected_vault_id,
        principal=expected_principal, subscriber_id=expected_subscriber_id,
        seq=seq, event_id=event_id,
    )
    if not hmac.compare_digest(sig, expected_sig):
        return None
    return {"s": seq, "eid": event_id}


@dataclass(frozen=True)
class QueuedEvent:
    """One opaque review-queue change record in a caller's bounded replay window."""

    event_id: str
    seq: int
    visible_count: int

    def as_dict(self) -> dict[str, Any]:
        return {"event_id": self.event_id, "seq": self.seq, "visible_count": self.visible_count}


@dataclass
class _SubscriptionState:
    subscriber_id: str
    vault_id: str
    principal: Principal
    last_state_digest: str
    visible_count: int
    seq: int
    event_id: str
    window: deque[QueuedEvent] = field(default_factory=deque)
    sink: Callable[[Any], Any] | None = None
    active: bool = True
    coalesce_until: float = 0.0
    pending_projection: ReviewQueueProjection | None = None
    pending_subscribe_replay: tuple[list[dict[str, Any]], bool] | None = None


def _opaque_meta(
    *, event_id: str, cursor: str, seq: int, visible_count: int, fresh_pull_required: bool,
) -> dict[str, Any]:
    return {
        "event_id": str(event_id), "cursor": str(cursor), "seq": int(seq),
        "visible_count": int(visible_count), "fresh_pull_required": bool(fresh_pull_required),
    }


def _resolve_event_principal(server: Any, *, requested_max_tier: str | None = None) -> Principal:
    from .._support.mcp_profiles import effective_profile

    eff_profile = effective_profile(getattr(server, "_brain_profile", "interactive"))
    tier = _clamp_max_tier(requested_max_tier or cls.HOST_MCP_DEFAULT_MAX_TIER)
    return resolve_principal(
        role=getattr(server, "_brain_role", "host"),
        max_tier=tier,
        client_scope=eff_profile,
        default_max_tier=cls.HOST_MCP_DEFAULT_MAX_TIER,
    )


class ReviewQueueEventHub:
    """Bounded per-server subscription, replay, and burst-coalescing hub."""

    def __init__(self, *, cursor_key: bytes) -> None:
        self._cursor_key = cursor_key
        self._epoch = secrets.token_hex(8)
        self._subs: dict[tuple[str, Principal, str], _SubscriptionState] = {}
        self._last_tier_by_subscriber: dict[tuple[str, str], str] = {}
        self._poll_task: asyncio.Task[Any] | None = None

    def _make_cursor(self, st: _SubscriptionState) -> str:
        return _encode_event_cursor(
            key=self._cursor_key, epoch=self._epoch, vault_id=st.vault_id,
            principal=st.principal, subscriber_id=st.subscriber_id,
            seq=st.seq, event_id=st.event_id,
        )

    def _audit_check(self, server: Any, principal: Principal, *, cmd: str) -> None:
        with mediate(
            vault=getattr(server, "_brain_vault", None), role=principal.role,
            cmd=cmd, max_tier=principal.max_tier, expects_gate=True,
        ):
            egress.apply_gate([], max_tier=principal.max_tier)

    def _get_or_init(
        self, sub_key: tuple[str, Principal, str], proj: ReviewQueueProjection,
        *, active: bool, sink: Callable[[Any], Any] | None = None,
    ) -> _SubscriptionState:
        st = self._subs.get(sub_key)
        if st is None:
            if active and sum(1 for s in self._subs.values() if s.active) >= MAX_SUBSCRIBERS_PER_SERVER:
                raise RuntimeError("[subscription_limit] maximum active subscribers reached")
            if len(self._subs) >= MAX_SUBSCRIBERS_PER_SERVER * 4:
                for k, s in list(self._subs.items()):
                    if not s.active:
                        self._subs.pop(k, None)
                        break
            init_id = f"rqe_{secrets.token_hex(8)}"
            window: deque[QueuedEvent] = deque(maxlen=_replay_window_size())
            window.append(QueuedEvent(event_id=init_id, seq=0, visible_count=proj.visible_count))
            st = _SubscriptionState(
                subscriber_id=sub_key[2], vault_id=sub_key[0], principal=sub_key[1],
                last_state_digest=proj.state_digest, visible_count=proj.visible_count,
                seq=0, event_id=init_id, window=window, sink=sink, active=active,
            )
            self._subs[sub_key] = st
            return st
        if active:
            if not st.active and sum(1 for s in self._subs.values() if s.active) >= MAX_SUBSCRIBERS_PER_SERVER:
                raise RuntimeError("[subscription_limit] maximum active subscribers reached")
            st.sink = sink
            st.active = True
        if proj.state_digest != st.last_state_digest:
            self._record_transition(st, proj)
        return st

    def _compute_replay(self, st: _SubscriptionState, cursor: str) -> tuple[list[dict[str, Any]], bool]:
        decoded = _decode_event_cursor(
            cursor, key=self._cursor_key, expected_epoch=self._epoch,
            expected_vault_id=st.vault_id, expected_principal=st.principal,
            expected_subscriber_id=st.subscriber_id,
        )
        if decoded is None:
            return [], True
        cursor_seq = int(decoded["s"])
        cursor_eid = str(decoded.get("eid") or "")
        if cursor_seq > st.seq:
            return [], True
        if cursor_seq == st.seq:
            if cursor_eid != st.event_id:
                return [], True
            return [], False
        matched = any(ev.seq == cursor_seq and ev.event_id == cursor_eid for ev in st.window)
        if not matched:
            return [], True
        return [ev.as_dict() for ev in st.window if ev.seq > cursor_seq], False

    def _record_transition(self, st: _SubscriptionState, proj: ReviewQueueProjection) -> QueuedEvent:
        st.seq += 1
        ev = QueuedEvent(event_id=f"rqe_{secrets.token_hex(8)}", seq=st.seq, visible_count=proj.visible_count)
        st.window.append(ev)
        st.last_state_digest = proj.state_digest
        st.visible_count = proj.visible_count
        st.event_id = ev.event_id
        return ev

    def subscribe(
        self, server: Any, *, subscriber_id: str, max_tier: str | None = None,
        sink: Callable[[Any], Any] | None = None, cursor: str | None = None,
        context: Any = None, params: Any = None, today: datetime.date | None = None,
    ) -> dict[str, Any]:
        ok, reason = events_eligible(server, context=context, params=params)
        if not ok:
            raise PermissionError(f"[{reason}] review-queue subscriptions are not enabled")
        principal = _resolve_event_principal(server, requested_max_tier=max_tier)
        self._audit_check(server, principal, cmd="mcp:resources/subscribe")
        vault_id = _vault_id(getattr(server, "_brain_vault", None))
        proj = project_visible_queue(getattr(server, "_brain_core", None), max_tier=principal.max_tier, today=today)
        # Deactivate any prior subscription entry for the same (vault_id, subscriber_id)
        # under a different principal/tier so resubscribing replaces rather than duplicates it.
        for key_i, prev in list(self._subs.items()):
            if key_i[0] == vault_id and key_i[2] == subscriber_id and key_i[1] != principal:
                prev.active = False
                prev.sink = None
                self._subs.pop(key_i, None)
        st = self._get_or_init((vault_id, principal, subscriber_id), proj, active=True, sink=sink)
        self._last_tier_by_subscriber[(vault_id, subscriber_id)] = principal.max_tier
        replayed, fresh = self._compute_replay(st, cursor) if cursor is not None else ([], False)
        st.pending_subscribe_replay = (replayed, fresh) if cursor is not None else None
        return {
            "uri": REVIEW_QUEUE_URI,
            **_opaque_meta(
                event_id=st.event_id, cursor=self._make_cursor(st), seq=st.seq,
                visible_count=st.visible_count, fresh_pull_required=fresh,
            ),
            "replayed": replayed,
        }

    def resolve_read_tier(
        self, server: Any, *, subscriber_id: str, requested_max_tier: str | None = None,
    ) -> str | None:
        """Preserve the caller's subscribed tier when a resource pull omits max_tier."""
        if requested_max_tier is not None:
            return requested_max_tier
        vault_id = _vault_id(getattr(server, "_brain_vault", None))
        return self._last_tier_by_subscriber.get((vault_id, subscriber_id))

    def _has_live_sinks(self) -> bool:
        return any(s.active and s.sink is not None for s in self._subs.values())

    def stop_watcher(self) -> None:
        """Cancel the background notification poller if running."""
        task = self._poll_task
        self._poll_task = None
        if task is not None and not task.done():
            task.cancel()

    async def notify_reconnect(
        self, *, sink: Callable[[Any], Any] | None, sub_res: dict[str, Any], subscriber_id: str,
    ) -> None:
        """Emit one opaque catch-up notification when a reconnect has replay or fresh-pull."""
        from mcp import types as mcp_types

        if sink is None or not (sub_res.get("fresh_pull_required") or sub_res.get("replayed")):
            return
        notif = mcp_types.ResourceUpdatedNotification(
            params=mcp_types.ResourceUpdatedNotificationParams(
                uri=REVIEW_QUEUE_URI,
                meta=_opaque_meta(
                    event_id=sub_res["event_id"],
                    cursor=sub_res["cursor"],
                    seq=sub_res["seq"],
                    visible_count=sub_res["visible_count"],
                    fresh_pull_required=bool(sub_res["fresh_pull_required"]),
                ),
            )
        )
        try:
            out = sink(notif)
            if inspect.isawaitable(out):
                await out
        except Exception:  # noqa: BLE001 — broken transport stops delivery cleanly
            self.disconnect(subscriber_id)

    def ensure_watcher(self, server: Any) -> None:
        """Start the background poller when an active subscriber has a live sink."""
        if not self._has_live_sinks() or not events_eligible(server)[0]:
            return
        if self._poll_task is not None and not self._poll_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._poll_task = loop.create_task(self._watch_loop(server))

    async def _watch_loop(self, server: Any) -> None:
        try:
            while self._has_live_sinks() and events_eligible(server)[0]:
                await asyncio.sleep(_poll_interval_seconds(server))
                if not self._has_live_sinks() or not events_eligible(server)[0]:
                    break
                await self.poll_and_notify(server)
        except asyncio.CancelledError:
            raise
        finally:
            if self._poll_task is asyncio.current_task():
                self._poll_task = None

    async def shutdown(self) -> None:
        """Stop all subscriptions and await watcher termination on server exit."""
        task = self._poll_task
        self.revoke_all()
        if task is not None and not task.done():
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def unsubscribe(self, server: Any, *, subscriber_id: str, max_tier: str | None = None) -> bool:
        vault_id = _vault_id(getattr(server, "_brain_vault", None))
        removed = False
        for key, st in list(self._subs.items()):
            if key[0] == vault_id and key[2] == subscriber_id:
                if max_tier is not None and key[1].max_tier != _clamp_max_tier(max_tier):
                    continue
                st.active = False
                st.sink = None
                removed = True
        if not self._has_live_sinks():
            self.stop_watcher()
        return removed

    def disconnect(self, subscriber_id: str) -> None:
        """Mark a subscriber disconnected while preserving its bounded replay window."""
        for st in self._subs.values():
            if st.subscriber_id == subscriber_id:
                st.active = False
                st.sink = None
        if not self._has_live_sinks():
            self.stop_watcher()

    def revoke_all(self) -> None:
        """Stop all delivery immediately on revocation, opt-out, or unattended switch."""
        self.stop_watcher()
        for st in self._subs.values():
            st.active = False
            st.sink = None
        self._subs.clear()
        self._last_tier_by_subscriber.clear()

    async def poll_and_notify(
        self, server: Any, *, now: float | None = None,
        force_flush: bool = False, today: datetime.date | None = None,
    ) -> int:
        """Poll visible projections and emit coalesced MCP notifications on change."""
        from mcp import types as mcp_types

        if not events_eligible(server)[0]:
            self.revoke_all()
            return 0
        core = getattr(server, "_brain_core", None)
        if core is None:
            return 0
        ts = time.monotonic() if now is None else float(now)
        coalesce_s = _coalesce_seconds(server)
        sent = 0
        for st in list(self._subs.values()):
            if cls.rank(_clamp_max_tier(st.principal.max_tier)) < cls.rank(st.principal.max_tier):
                st.active = False
                st.sink = None
                continue
            proj = project_visible_queue(core, max_tier=st.principal.max_tier, today=today)
            if proj.state_digest != st.last_state_digest:
                st.pending_projection = proj
            else:
                st.pending_projection = None
            if st.pending_projection is None or (not force_flush and coalesce_s > 0.0 and ts < st.coalesce_until):
                continue
            target_proj, st.pending_projection = st.pending_projection, None
            if target_proj.state_digest == st.last_state_digest:
                continue
            ev = self._record_transition(st, target_proj)
            st.coalesce_until = ts + coalesce_s
            if not st.active or st.sink is None:
                continue
            notif = mcp_types.ResourceUpdatedNotification(
                params=mcp_types.ResourceUpdatedNotificationParams(
                    uri=REVIEW_QUEUE_URI,
                    meta=_opaque_meta(
                        event_id=ev.event_id, cursor=self._make_cursor(st), seq=ev.seq,
                        visible_count=ev.visible_count, fresh_pull_required=False,
                    ),
                )
            )
            try:
                res = st.sink(notif)
                if inspect.isawaitable(res):
                    await res
                sent += 1
            except Exception:  # noqa: BLE001 — broken transport stops delivery cleanly
                st.active = False
                st.sink = None
        return sent

    def read_state(
        self, server: Any, *, subscriber_id: str = "default", max_tier: str | None = None,
        cursor: str | None = None, context: Any = None, today: datetime.date | None = None,
    ) -> dict[str, Any]:
        """Serve the single opaque review-queue resource after live access + audit checks."""
        ok, reason = events_eligible(server, context=context)
        if not ok:
            raise PermissionError(f"[{reason}] review-queue resource is not enabled")
        principal = _resolve_event_principal(server, requested_max_tier=max_tier)
        self._audit_check(server, principal, cmd="mcp:resources/read")
        vault_id = _vault_id(getattr(server, "_brain_vault", None))
        proj = project_visible_queue(getattr(server, "_brain_core", None), max_tier=principal.max_tier, today=today)
        st = self._get_or_init((vault_id, principal, subscriber_id), proj, active=False)
        include_replay = False
        if cursor is not None:
            replayed, fresh = self._compute_replay(st, cursor)
            st.pending_subscribe_replay = None
            include_replay = True
        elif st.pending_subscribe_replay is not None:
            replayed, fresh = st.pending_subscribe_replay
            st.pending_subscribe_replay = None
            include_replay = True
        else:
            replayed, fresh = [], False
        out: dict[str, Any] = {
            "uri": REVIEW_QUEUE_URI,
            **_opaque_meta(
                event_id=st.event_id, cursor=self._make_cursor(st), seq=st.seq,
                visible_count=st.visible_count, fresh_pull_required=fresh,
            ),
        }
        if include_replay:
            out["replayed"] = replayed
        return out


def broker_review_queue_resources(server: Any) -> list[Any]:
    """Return the single review-queue resource descriptor only for eligible clients."""
    from mcp.types import Resource as MCPResource

    if not events_eligible(server)[0]:
        return []
    return [MCPResource(
        uri=REVIEW_QUEUE_URI,
        name="brainiac-review-queue-v1",
        title="Brainiac Review Queue Status",
        description=(
            "Opt-in opaque review-queue change signal carrying only an opaque "
            "event identifier, cursor, and caller-permitted count."
        ),
        mime_type=REVIEW_QUEUE_MIME_TYPE,
    )]


def broker_read_review_queue_resource(
    server: Any, uri: Any, *, context: Any = None, max_tier: str | None = None,
) -> list[Any]:
    """Serve ``resources/read`` for the single review-queue URI with live access + audit."""
    from mcp.server.lowlevel.helper_types import ReadResourceContents
    from mcp.server.mcpserver.exceptions import ResourceError

    if not is_review_queue_uri(uri):
        raise ResourceError("requested resource URI is not on the broker allowlist")
    hub = getattr(server, "_brain_event_hub", None)
    if hub is None:
        raise ResourceError("review-queue event hub is unavailable")
    meta = extract_request_meta(context)
    subscriber_id = resolve_subscriber_id(context, meta)
    req_tier = max_tier if max_tier is not None else (
        str(meta["max_tier"]) if meta.get("max_tier") is not None else None
    )
    effective_tier = hub.resolve_read_tier(
        server, subscriber_id=subscriber_id, requested_max_tier=req_tier,
    )
    cursor = str(meta["cursor"]) if meta.get("cursor") is not None else None
    try:
        payload = hub.read_state(
            server, subscriber_id=subscriber_id, max_tier=effective_tier,
            cursor=cursor, context=context,
        )
    except PermissionError as exc:
        raise ResourceError(str(exc)) from exc
    except ReadRecordError as exc:
        raise ResourceError(
            "[audit_log_unavailable] Mandatory audit logging failed for review-queue read."
        ) from exc
    return [ReadResourceContents(content=json.dumps(payload, sort_keys=True), mime_type=REVIEW_QUEUE_MIME_TYPE)]
