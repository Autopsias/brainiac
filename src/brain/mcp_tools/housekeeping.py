"""The housekeeping verbs — alerts, exceptions, inbox — through the broker
(closed-stacks S03, DESK-03).

What this buys, stated plainly: once a Cowork session's vault leaves the
VirtioFS mount (the Closed Stacks plan's own premise), it can no longer read
``.brain/notify-sent/current.json`` or ``.brain/exceptions.json`` itself, so
"what needs me?" and "is the vault healthy?" go dark unless something serves
those same answers over the broker. These three tools are that something.

**Bodies are unchanged from the CLI's, not reimplemented.** Each is a thin
call into ``mcp_adapter.dispatch``, which routes to ``dispatch_alerts`` /
``dispatch_exceptions`` in :mod:`brain.mcp_tools._housekeeping_verbs` — the SAME
``alerts.collect`` / ``exceptions_cli.collect`` functions
``brain alerts --json`` / `brain exceptions --json`` call. That is what makes
the VM-side verification contract (signature, pinned workspace identity,
schema, freshness — ``exceptions_verify.verify``, HARDENED:codex-verify-r1)
apply here too: it is not re-run at this seam, it is the SAME call. An
unverifiable summary reports ``unreachable``, never a fabricated zero — see
``tests/test_mcp_tools_housekeeping.py`` for the four checks probed one at a
time, plus the happy path.

**No fourth tool for the raw owner-decision queue.** ``inbox.jsonl`` is
host-only doctrine (owner ruling 2026-08-22: "attacker-writable file
existence is not evidence") and the ``brain-inbox`` skill that answers it is
host-only for the same reason. ``inbox`` here is registered anyway, because
the item asks for it — but its body is byte-identical to ``exceptions``:
the same signed summary, same verification, never the raw file. See
``dispatch_exceptions``'s docstring in :mod:`brain.mcp_tools._housekeeping_verbs`.

All three are declared in ``mcp_mediation.BODYLESS_TOOLS``: they read
``.brain/`` status files, never a note body, so there is nothing for
``egress.apply_gate`` to gate.
"""
from __future__ import annotations

from typing import Any

from ._dispatch import dispatch
from ._events import (
    events_opted_in,
    extract_request_meta,
    is_review_queue_uri,
    resolve_subscriber_id,
)
from ._mediation import ReadRecordError


def _install_subscribe_capability_gate(server: Any, lowlevel: Any) -> None:
    """Keep resources.subscribe false on legacy initialize unless events are opted in."""
    orig_get_capabilities = lowlevel.get_capabilities

    def _gated_get_capabilities(*args: Any, **kwargs: Any) -> Any:
        caps = orig_get_capabilities(*args, **kwargs)
        if caps.resources is not None and not events_opted_in(server):
            caps.resources.subscribe = False
        return caps

    lowlevel.get_capabilities = _gated_get_capabilities


def _register_event_handlers(server: Any) -> None:
    """Register ``resources/subscribe`` and ``resources/unsubscribe`` for the review queue."""
    lowlevel = getattr(server, "_lowlevel_server", None)
    if lowlevel is None or not hasattr(lowlevel, "add_request_handler"):
        return

    from mcp import types as mcp_types
    from mcp.shared.exceptions import MCPError
    from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, METHOD_NOT_FOUND

    async def _handle_subscribe(
        ctx: Any, params: mcp_types.SubscribeRequestParams,
    ) -> mcp_types.EmptyResult:
        if not is_review_queue_uri(params.uri):
            raise MCPError(
                code=INVALID_PARAMS,
                message="[resource_not_subscribable] URI is not on the review-queue allowlist.",
            )
        hub = getattr(server, "_brain_event_hub", None)
        if hub is None:
            raise MCPError(code=INTERNAL_ERROR, message="[events_unavailable] Hub unavailable.")
        meta = extract_request_meta(params)
        sess = getattr(ctx, "session", None)
        sink = getattr(sess, "send_notification", None) if sess is not None else None
        sub_id = resolve_subscriber_id(ctx, meta)
        cursor_arg = str(meta["cursor"]) if meta.get("cursor") is not None else None
        try:
            sub_res = hub.subscribe(
                server, subscriber_id=sub_id,
                max_tier=str(meta["max_tier"]) if meta.get("max_tier") is not None else None,
                sink=sink,
                cursor=cursor_arg,
                context=ctx, params=params,
            )
        except PermissionError as exc:
            raise MCPError(code=METHOD_NOT_FOUND, message=str(exc)) from exc
        except ReadRecordError as exc:
            raise MCPError(
                code=INTERNAL_ERROR,
                message="[audit_log_unavailable] Mandatory audit logging failed.",
            ) from exc
        except RuntimeError as exc:
            raise MCPError(code=INVALID_PARAMS, message=str(exc)) from exc
        if cursor_arg is not None:
            await hub.notify_reconnect(sink=sink, sub_res=sub_res, subscriber_id=sub_id)
        hub.ensure_watcher(server)
        return mcp_types.EmptyResult()

    async def _handle_unsubscribe(
        ctx: Any, params: mcp_types.UnsubscribeRequestParams,
    ) -> mcp_types.EmptyResult:
        if not is_review_queue_uri(params.uri):
            raise MCPError(
                code=INVALID_PARAMS,
                message="[resource_not_subscribable] URI is not on the review-queue allowlist.",
            )
        hub = getattr(server, "_brain_event_hub", None)
        if hub is not None:
            meta = extract_request_meta(params)
            hub.unsubscribe(
                server, subscriber_id=resolve_subscriber_id(ctx, meta),
                max_tier=str(meta["max_tier"]) if meta.get("max_tier") is not None else None,
            )
        return mcp_types.EmptyResult()

    lowlevel.add_request_handler(
        "resources/subscribe", mcp_types.SubscribeRequestParams, _handle_subscribe,
    )
    lowlevel.add_request_handler(
        "resources/unsubscribe", mcp_types.UnsubscribeRequestParams, _handle_unsubscribe,
    )
    _install_subscribe_capability_gate(server, lowlevel)


def register(server: Any, *, core: Any) -> None:
    """Register the housekeeping verbs and opt-in review-queue subscription handlers."""

    @server.tool()
    def alerts() -> dict:
        """The degradation digest: what needs the owner, right now.

        Same payload as ``brain alerts --json``. On the VM leg, the two
        host-home sources (auto-update state, weekly synthesis health) are
        reported under ``unreachable`` rather than skipped."""
        return dispatch("alerts", {}, core=core)

    @server.tool()
    def exceptions() -> dict:
        """The exceptions banner: a count of things that need the owner, and
        where to read them.

        Same payload as ``brain exceptions --json``. On the VM leg this reads
        a SIGNED summary and verifies it (signature, pinned workspace
        identity, schema, freshness) before trusting anything in it — an
        unverifiable summary reports ``unreachable``, never a fabricated
        zero."""
        return dispatch("exceptions", {}, core=core)

    @server.tool()
    def inbox() -> dict:
        """Alias of `exceptions`. There is no separate owner-decision-queue
        tool: ``inbox.jsonl`` stays host-only doctrine, so this serves the
        same signed summary `exceptions` does — never the raw file, and
        never real question text."""
        return dispatch("inbox", {}, core=core)

    _register_event_handlers(server)
